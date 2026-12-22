# -*- coding: utf-8 -*-
"""
engine_bridge.py — גשר בין מנוע הזיהוי החדש (responsa_voice_engine)
לבין צינור הקול הקיים (responsa_voice).

המנוע החדש מזהה פקודות קוליות עבריות ומייצר טקסט קנוני
בלי גרש/גרשיים — מה שתוכנת פרויקט השו\"ת יודעת לקרוא.

תומך ב:
- פתיחת מפרשים קצרים ("פתח רש\"י", "תוספות", "מצודת דוד", "רד\"ק"...) גם בגמרא וגם בתנ"ך
- קריאת המסך הפעיל של פרויקט השו"ת בזמן אמת (screen_reader.py) כדי לפתוח את המפרש
  הנכון לטקסט שמוצג כרגע על המסך, עם גיבוי להקשר האחרון שנפתח בקול
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

# הוסף את תיקיית המנוע כדי לייבא את responsa_voice_engine (עובד גם ב-PyInstaller)
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _ENGINE_ROOT = Path(sys._MEIPASS) / "responsa_voice_engine"  # type: ignore[attr-defined]
else:
    _ENGINE_ROOT = Path(__file__).resolve().parent.parent / "responsa_voice_engine"
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

from screen_reader import (
    GemaraContext,
    ScreenContext,
    TanakhContext,
    read_active_responsa_context,
)
from src.hebrew_utils import (
    clean_spoken_command,
    fix_structural_errors,
    int_to_gematria,
    normalize_key,
)
from src.matcher import CommandMatcher
from src.models import Action, MatchStatus, SchemaType
from src.schema_loader import load_schema_index
from src.whisper_config import generate_whisper_prompt

_matcher: CommandMatcher | None = None
_whisper_prompt: str | None = None

_SIMPLE_PUNCT_RE = re.compile(r"[,\.\!\?;:]+")
_QUOTE_STRIP_RE = re.compile(r"[\"״'׳\u2019]")
_SPACES_RE = re.compile(r"\s+")
_CONTEXT_FILLER_TAIL_RE = re.compile(
    r"(?:\s+(?:על\s+הדף|הדף|בדף|בגמרא|על\s+הגמרא|הגמרא|"
    r"על\s+הפרק|בפרק|הפרק|על\s+הפסוק|בפסוק|הפסוק|"
    r"על\s+התורה|בתורה|בתנך|בחומש|על\s+החומש|בפרשה|על\s+הפרשה|"
    r"כאן|פה|הזה|הזו))+$"
)
_TRAILING_GEMARA_REF_RE = re.compile(
    r"^(?P<head>.+?)\s+(?P<tail>(?:דף\s+\S+(?:\s+עמוד\s+\S+)?|עמוד\s+\S+))$"
)
_TRAILING_TANAKH_REF_RE = re.compile(
    r"^(?P<head>.+?)\s+(?P<tail>(?:פרק\s+\S+(?:\s+פסוק\s+\S+)?|פסוק\s+\S+))$"
)

# הקשר אחרון שנפתח בקול (גיבוי כשאין חלון שו"ת פתוח או מזוהה)
_last_gemara: GemaraContext | None = None
_last_tanakh: TanakhContext | None = None
_last_context_kind: str | None = None  # "gemara" | "tanakh" | None

# ספק הקשר מסך ניתן להחלפה (לדיאגנוסטיקה ולבדיקות אוטומטיות)
_screen_context_provider: Optional[Callable[[], Optional[ScreenContext]]] = None


def set_screen_context_provider(
    provider: Optional[Callable[[], Optional[ScreenContext]]],
) -> None:
    """מגדיר ספק חלופי לקריאת המסך הפעיל (None מחזיר לקריאה החיה מ-screen_reader)."""
    global _screen_context_provider
    _screen_context_provider = provider


def get_last_gemara() -> GemaraContext | None:
    """מחזיר את הגמרא האחרונה שנפתחה בסשן הנוכחי (או None)."""
    return _last_gemara


def set_last_gemara(ctx: GemaraContext | None) -> None:
    """מעדכן ידנית את הקשר הגמרא האחרונה."""
    global _last_gemara, _last_context_kind
    _last_gemara = ctx
    if ctx is not None:
        _last_context_kind = "gemara"


def clear_last_gemara() -> None:
    """מאפס את הקשר הגמרא האחרונה."""
    global _last_gemara, _last_context_kind
    _last_gemara = None
    if _last_context_kind == "gemara":
        _last_context_kind = "tanakh" if _last_tanakh is not None else None


def get_last_tanakh() -> TanakhContext | None:
    """מחזיר את הקשר התנ\"ך האחרון שנפתח בסשן הנוכחי (או None)."""
    return _last_tanakh


def set_last_tanakh(ctx: TanakhContext | None) -> None:
    """מעדכן ידנית את הקשר התנ\"ך האחרון."""
    global _last_tanakh, _last_context_kind
    _last_tanakh = ctx
    if ctx is not None:
        _last_context_kind = "tanakh"


def clear_last_tanakh() -> None:
    """מאפס את הקשר התנ\"ך האחרון."""
    global _last_tanakh, _last_context_kind
    _last_tanakh = None
    if _last_context_kind == "tanakh":
        _last_context_kind = "gemara" if _last_gemara is not None else None


def clear_all_contexts() -> None:
    """מאפס את כל ההקשרים הזכורים (גמרא ותנ\"ך)."""
    global _last_gemara, _last_tanakh, _last_context_kind
    _last_gemara = None
    _last_tanakh = None
    _last_context_kind = None


# כינויים ושיבושי Whisper נפוצים לשמות מפרשי הגמרא (בנוסף לקטלוג שב-SchemaIndex)
_EXTRA_PARSHAN_ALIASES: dict[str, tuple[str, str]] = {
    "רשי": ("רשי", "daf_amud"),
    "רשאי": ("רשי", "daf_amud"),
    "תוספות": ("תוספות", "daf_amud"),
    "תוספת": ("תוספות", "daf_amud"),
    "תוס": ("תוספות", "daf_amud"),
    "תוספות ריד": ("תוספות ריד", "daf_amud"),
    "תוס ריד": ("תוספות ריד", "daf_amud"),
    "ריד": ("תוספות ריד", "daf_amud"),
    "ריטבא": ("ריטבא", "daf_amud"),
    "ריטבה": ("ריטבא", "daf_amud"),
    "רשבא": ("רשבא", "daf_amud"),
    "רשבה": ("רשבא", "daf_amud"),
    "רשבם": ("רשבם", "daf_amud"),
    "רמבן": ("רמבן", "daf_amud"),
    "רן": ("רן", "daf_amud"),
    "הרן": ("רן", "daf_amud"),
    "מאירי": ("מאירי", "daf_amud"),
    "מהרשא": ("מהרשא", "daf_amud"),
    "מהרשה": ("מהרשא", "daf_amud"),
    "מהרשל": ("מהרשל", "daf_amud"),
    "מהרם": ("מהרם", "daf_amud"),
    "נמוקי יוסף": ("נימוקי יוסף", "daf_amud"),
    "נימוקי יוסף": ("נימוקי יוסף", "daf_amud"),
    "רבינו חננאל": ("רבנו חננאל", "daf_amud"),
    "רבנו חננאל": ("רבנו חננאל", "daf_amud"),
    "עקיבא איגר": ("רבי עקיבא איגר", "daf_amud"),
    "רעקא": ("רבי עקיבא איגר", "daf_amud"),
    "גמרא": ("", "gemara"),
    "גמרה": ("", "gemara"),
    "תלמוד": ("", "gemara"),
}

_ALL_DIVISIONS = ("תורה", "נביאים", "כתובים")

# כינויים ושיבושי Whisper נפוצים לשמות מפרשי התנ"ך (בנוסף ל-18 המפרשים שב-SchemaIndex)
# ערך: (comm_id, canonical_name, applicable_divisions)
_EXTRA_TANAKH_PARSHAN_ALIASES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "רשי": ("rashi", "רשי", _ALL_DIVISIONS),
    "רשאי": ("rashi", "רשי", _ALL_DIVISIONS),
    "רמבן": ("ramban", "רמבן", _ALL_DIVISIONS),
    "אבן עזרא": ("ibn_ezra", "אבן עזרא", _ALL_DIVISIONS),
    "אבן עזרה": ("ibn_ezra", "אבן עזרא", _ALL_DIVISIONS),
    "ראבע": ("ibn_ezra", "אבן עזרא", _ALL_DIVISIONS),
    "ספורנו": ("sfororno", "ספורנו", _ALL_DIVISIONS),
    "ספרנו": ("sfororno", "ספורנו", _ALL_DIVISIONS),
    "רשבם": ("rashbam", "רשבם", ("תורה",)),
    "אור החיים": ("or_hachaim", "אור החיים", ("תורה",)),
    "אור החיים הקדוש": ("or_hachaim", "אור החיים", ("תורה",)),
    "אוח החיים": ("or_hachaim", "אור החיים", ("תורה",)),
    "כלי יקר": ("kli_yakar", "כלי יקר", ("תורה",)),
    "בעל הטורים": ("baal_haturim", "בעל הטורים", ("תורה",)),
    "בעהט": ("baal_haturim", "בעל הטורים", ("תורה",)),
    "העמק דבר": ("hamaor_davar", "העמק דבר", ("תורה",)),
    "עמק דבר": ("hamaor_davar", "העמק דבר", ("תורה",)),
    "נציב": ("hamaor_davar", "העמק דבר", ("תורה",)),
    "תרגום אונקלוס": ("targum_onkelos", "תרגום אונקלוס", ("תורה",)),
    "אונקלוס": ("targum_onkelos", "תרגום אונקלוס", ("תורה",)),
    "תרגום יונתן": ("targum_yonatan", "תרגום יונתן", ("נביאים",)),
    "יונתן": ("targum_yonatan", "תרגום יונתן", ("נביאים",)),
    "יונתן בן עוזיאל": ("targum_yonatan", "תרגום יונתן", ("נביאים",)),
    "תרגום": ("_targum_auto", "תרגום", ("תורה", "נביאים")),
    "רדק": ("radak", "רדק", ("נביאים", "כתובים")),
    "רלבג": ("ralbag", "רלבג", _ALL_DIVISIONS),
    "מלבים": ("malbim", "מלבים", _ALL_DIVISIONS),
    "מצודת דוד": ("metzudat_david", "מצודת דוד", ("נביאים", "כתובים")),
    "מצודד": ("metzudat_david", "מצודת דוד", ("נביאים", "כתובים")),
    "מצודות": ("metzudat_david", "מצודת דוד", ("נביאים", "כתובים")),
    "מצד": ("metzudat_david", "מצודת דוד", ("נביאים", "כתובים")),
    "מצודת ציון": ("metzudat_zion", "מצודת ציון", ("נביאים", "כתובים")),
    "מצודצ": ("metzudat_zion", "מצודת ציון", ("נביאים", "כתובים")),
    "מצצ": ("metzudat_zion", "מצודת ציון", ("נביאים", "כתובים")),
    "אברבנאל": ("abarabanel", "אברבנאל", _ALL_DIVISIONS),
    "אברבנל": ("abarabanel", "אברבנאל", _ALL_DIVISIONS),
    "חזקוני": ("chizkuni", "חזקוני", ("תורה",)),
    "שפתי חכמים": ("siftei_chachamim", "שפתי חכמים", ("תורה",)),
    "אלשיך": ("alshich", "אלשיך", _ALL_DIVISIONS),
}

# מילות חזרה לטקסט הבסיסי של התנ"ך (מופעלות רק כשיש הקשר תנ"ך פעיל)
_TANAKH_BASE_WORDS: frozenset[str] = frozenset({
    "פסוק",
    "חומש",
    "מקרא",
    "תנך",
    "תורה",
    "פרשה",
    "הפסוק",
    "החומש",
    "המקרא",
    "התנך",
    "התורה",
    "הפרשה",
})


def _lookup_bavli_parshan(
    candidate: str, matcher: CommandMatcher
) -> tuple[str, str] | None:
    """
    מזהה שם מפרש גמרא בודד (רש"י, תוספות, ריטב"א, רשב"א, רמב"ן, מאירי וכו').

    מחזיר (canonical_name, ref_type) או None אם הטקסט אינו שם מפרש.
    """
    norm = normalize_key(candidate)
    if not norm:
        return None

    # נסה גם ללא ה' הידיעה בתחילת השם (למשל "הריטבא" -> "ריטבא", "המאירי" -> "מאירי")
    variants = [norm]
    if norm.startswith("ה") and len(norm) >= 3:
        variants.append(norm[1:])

    # 1. התאמה מדויקת מול הטבלה המורחבת
    for v in variants:
        if v in _EXTRA_PARSHAN_ALIASES:
            return _EXTRA_PARSHAN_ALIASES[v]

    # 2. התאמה מדויקת מול כל מפרשי הבבלי שב-SchemaIndex
    exact_map: dict[str, tuple[str, str]] = {}
    for comm in matcher.index.bavli_commentaries.values():
        k_main = normalize_key(comm.canonical_name)
        if k_main:
            exact_map[k_main] = (comm.canonical_name, comm.ref_type)
        for alias in comm.aliases:
            k_alias = normalize_key(alias)
            if k_alias:
                exact_map.setdefault(k_alias, (comm.canonical_name, comm.ref_type))

    for v in variants:
        if v in exact_map:
            return exact_map[v]

    # 3. התאמת fuzzy זהירה (רק למחרוזות באורך ≥ 4 כדי למנוע התאמות שווא)
    try:
        from rapidfuzz import fuzz
    except Exception:
        return None

    best_score = 0.0
    best_val: tuple[str, str] | None = None
    all_keys = {**exact_map, **_EXTRA_PARSHAN_ALIASES}
    for v in variants:
        if len(v) < 4:
            continue
        for k, val in all_keys.items():
            if len(k) < 4:
                continue
            score = fuzz.ratio(v, k)
            if score > best_score:
                best_score = score
                best_val = val

    if best_score >= 84.0 and best_val is not None:
        return best_val
    return None


def _lookup_tanakh_parshan(
    candidate: str, matcher: CommandMatcher
) -> tuple[str, str, tuple[str, ...]] | None:
    """
    מזהה שם מפרש תנ"ך בודד (רש"י, רמב"ן, אבן עזרא, אור החיים, מצודת דוד, רד"ק, מלבי"ם וכו').

    מחזיר (comm_id, canonical_name, divisions) או None אם הטקסט אינו שם מפרש תנ"ך.
    """
    norm = normalize_key(candidate)
    if not norm:
        return None

    if norm in _TANAKH_BASE_WORDS:
        return ("_tanakh_base", "", _ALL_DIVISIONS)

    variants = [norm]
    if norm.startswith("ה") and len(norm) >= 3:
        variants.append(norm[1:])

    # 1. התאמה מדויקת מול הטבלה המורחבת
    for v in variants:
        if v in _EXTRA_TANAKH_PARSHAN_ALIASES:
            return _EXTRA_TANAKH_PARSHAN_ALIASES[v]

    # 2. התאמה מדויקת מול כל מפרשי התנ"ך שב-SchemaIndex
    exact_map: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for comm in matcher.index.tanakh_commentaries.values():
        val = (comm.id, comm.canonical_name, tuple(comm.divisions))
        k_main = normalize_key(comm.canonical_name)
        if k_main:
            exact_map[k_main] = val
        for alias in comm.aliases:
            k_alias = normalize_key(alias)
            if k_alias:
                exact_map.setdefault(k_alias, val)

    for v in variants:
        if v in exact_map:
            return exact_map[v]

    # 3. התאמת fuzzy זהירה (רק למחרוזות באורך ≥ 4)
    try:
        from rapidfuzz import fuzz
    except Exception:
        return None

    best_score = 0.0
    best_val: tuple[str, str, tuple[str, ...]] | None = None
    all_keys = {**exact_map, **_EXTRA_TANAKH_PARSHAN_ALIASES}
    for v in variants:
        if len(v) < 4:
            continue
        for k, val in all_keys.items():
            if len(k) < 4:
                continue
            score = fuzz.ratio(v, k)
            if score > best_score:
                best_score = score
                best_val = val

    if best_score >= 84.0 and best_val is not None:
        return best_val
    return None


def _build_gemara_parshan_result(
    ctx: GemaraContext,
    bavli_hit: tuple[str, str],
    tail_ref: str,
    matcher: CommandMatcher,
    source_tag: str,
) -> EngineResult:
    comm_name, ref_type = bavli_hit
    daf_gem = int_to_gematria(ctx.daf)

    # אם צוין דף/עמוד חדש יחד עם המפרש — הרץ דרך המנוע המלא עם המסכת הפעילה
    if tail_ref and ref_type in ("daf_amud", "gemara"):
        if tail_ref.startswith("עמוד "):
            synthetic = f"פתח {comm_name} {ctx.tractate_name} דף {daf_gem} {tail_ref}".strip()
        else:
            synthetic = f"פתח {comm_name} {ctx.tractate_name} {tail_ref}".strip()
        res = matcher.match(synthetic)
        if res.status == MatchStatus.OK and res.canonical_command:
            _remember_context_from_result(res, matcher)
            return EngineResult(
                command="open",
                payload=res.canonical_command,
                source=source_tag,
                corrected=res.canonical_command,
                confidence=1.0,
                book_ok=True,
                status="OK",
                tts_feedback=res.tts_feedback or f"פותח {res.canonical_command}",
            )
        return EngineResult(
            command=None,
            payload="",
            source=source_tag,
            corrected="",
            confidence=0.0,
            book_ok=False,
            status=res.status.value,
            tts_feedback=res.tts_feedback,
        )

    if ref_type == "gemara":
        payload = f"{ctx.tractate_name} דף {daf_gem} עמוד {ctx.amud}"
    elif ref_type == "daf_amud":
        payload = f"{comm_name} {ctx.tractate_name} דף {daf_gem} עמוד {ctx.amud}"
    elif ref_type == "daf_rif":
        tractate = matcher.index.tractates.get(ctx.tractate_id)
        if tractate is not None and tractate.rif_max_daf is None:
            return EngineResult(
                command=None,
                payload="",
                source=source_tag,
                corrected="",
                confidence=0.0,
                book_ok=False,
                status="INVALID_COMBINATION",
                tts_feedback=f"אין ריף על מסכת {ctx.tractate_name}",
            )
        payload = f"ריף {ctx.tractate_name}"
    else:
        payload = f"{comm_name} {ctx.tractate_name}"

    return EngineResult(
        command="open",
        payload=payload,
        source=source_tag,
        corrected=payload,
        confidence=1.0,
        book_ok=True,
        status="OK",
        tts_feedback=f"פותח {payload}",
    )


def _build_tanakh_parshan_result(
    ctx: TanakhContext,
    tanakh_hit: tuple[str, str, tuple[str, ...]],
    tail_ref: str,
    matcher: CommandMatcher,
    source_tag: str,
) -> EngineResult:
    comm_id, comm_name, divisions = tanakh_hit

    # "תרגום" אוטומטי: אונקלוס בתורה, יונתן בנביאים
    if comm_id == "_targum_auto":
        if ctx.division == "נביאים":
            comm_id, comm_name, divisions = ("targum_yonatan", "תרגום יונתן", ("נביאים",))
        else:
            comm_id, comm_name, divisions = ("targum_onkelos", "תרגום אונקלוס", ("תורה",))

    # בדיקת התאמת המפרש לחלק התנ"ך (תורה / נביאים / כתובים)
    target_label = ctx.book_name or (f"פרשת {ctx.parasha_name}" if ctx.parasha_name else "התנך")
    if comm_id != "_tanakh_base" and ctx.division and ctx.division not in divisions:
        return EngineResult(
            command=None,
            payload="",
            source=source_tag,
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"{comm_name} לא מפרש על {target_label}",
        )

    # אם צוין פרק/פסוק חדש יחד עם המפרש — אמת והרץ דרך המנוע המלא עם הספר הפעיל
    if tail_ref and ctx.book_name:
        if tail_ref.startswith("פסוק "):
            if ctx.perek is not None:
                perek_gem = int_to_gematria(ctx.perek)
                base_ref = f"{ctx.book_name} פרק {perek_gem} {tail_ref}"
            elif ctx.parasha_name:
                base_ref = f"פרשת {ctx.parasha_name} {tail_ref}"
            else:
                base_ref = f"{ctx.book_name} {tail_ref}"
        else:
            base_ref = f"{ctx.book_name} {tail_ref}"

        # עבור מפרשים שמחוץ ל-18 (כמו שפתי חכמים / אלשיך), אמת את טווח הפרק/פסוק על הספר
        if comm_id in matcher.index.tanakh_commentaries or comm_id == "_tanakh_base":
            synthetic = f"פתח {comm_name} {base_ref}".strip() if comm_name else f"פתח {base_ref}"
            res = matcher.match(synthetic)
            if res.status == MatchStatus.OK and res.canonical_command:
                _remember_context_from_result(res, matcher)
                return EngineResult(
                    command="open",
                    payload=res.canonical_command,
                    source=source_tag,
                    corrected=res.canonical_command,
                    confidence=1.0,
                    book_ok=True,
                    status="OK",
                    tts_feedback=res.tts_feedback or f"פותח {res.canonical_command}",
                )
            return EngineResult(
                command=None,
                payload="",
                source=source_tag,
                corrected="",
                confidence=0.0,
                book_ok=False,
                status=res.status.value,
                tts_feedback=res.tts_feedback,
            )
        else:
            res_base = matcher.match(f"פתח {base_ref}")
            if res_base.status == MatchStatus.OK and res_base.canonical_command:
                _remember_context_from_result(res_base, matcher)
                payload = f"{comm_name} {res_base.canonical_command}".strip()
                return EngineResult(
                    command="open",
                    payload=payload,
                    source=source_tag,
                    corrected=payload,
                    confidence=1.0,
                    book_ok=True,
                    status="OK",
                    tts_feedback=f"פותח {payload}",
                )
            return EngineResult(
                command=None,
                payload="",
                source=source_tag,
                corrected="",
                confidence=0.0,
                book_ok=False,
                status=res_base.status.value,
                tts_feedback=res_base.tts_feedback,
            )

    # הרכבת הפקודה הקנונית מתוך ההקשר הפעיל
    if ctx.book_name and ctx.perek is not None:
        perek_gem = int_to_gematria(ctx.perek)
        if ctx.pasuk is not None:
            pasuk_gem = int_to_gematria(ctx.pasuk)
            base = f"{ctx.book_name} פרק {perek_gem} פסוק {pasuk_gem}"
        else:
            base = f"{ctx.book_name} פרק {perek_gem}"
    elif ctx.parasha_name:
        base = f"פרשת {ctx.parasha_name}"
    else:
        return EngineResult(
            command=None,
            payload="",
            source=source_tag,
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"לא נמצא פרק או פרשה עבור {comm_name or 'התנך'}",
        )

    payload = f"{comm_name} {base}".strip() if comm_name else base
    return EngineResult(
        command="open",
        payload=payload,
        source=source_tag,
        corrected=payload,
        confidence=1.0,
        book_ok=True,
        status="OK",
        tts_feedback=f"פותח {payload}",
    )


def _get_live_screen_context(
    matcher: CommandMatcher,
    *,
    main_hwnd: Optional[int] = None,
) -> Optional[ScreenContext]:
    """קורא את ההקשר הפעיל ישירות מהמסך של פרויקט השו"ת (או מהספק שהוזרק)."""
    try:
        if _screen_context_provider is not None:
            return _screen_context_provider()
        return read_active_responsa_context(matcher, main_hwnd=main_hwnd)
    except Exception as exc:
        print(f"[SCREEN] אזהרה בקריאת המסך: {exc}")
        return None


def _try_contextual_parshan(
    text: str,
    matcher: CommandMatcher,
    *,
    use_screen: bool = True,
    main_hwnd: Optional[int] = None,
) -> EngineResult | None:
    """
    אם המשתמש ביקש רק שם מפרש (כמו 'רש"י', 'תוספות', 'ריטב"א', 'מצודת דוד', 'רד"ק',
    'אבן עזרא', 'אור החיים', או 'רש"י עמוד ב' / 'רש"י פסוק ג'):
    1. קורא קודם מהמסך החי של פרויקט השו"ת מה הטקסט המוצג כרגע (גמרא או תנ"ך)
    2. אם המסך לא זמין — חוזר להקשר האחרון שנפתח בקול בסשן הנוכחי
    """
    cleaned = clean_spoken_command(text)
    body = _QUOTE_STRIP_RE.sub("", cleaned.text)
    body = _SIMPLE_PUNCT_RE.sub(" ", body)
    body = _SPACES_RE.sub(" ", body).strip()
    body = _CONTEXT_FILLER_TAIL_RE.sub("", body).strip()
    if not body:
        return None

    fixed_body = fix_structural_errors(body)
    tail_ref = ""
    tail_domain: str | None = None
    head = fixed_body

    m_gem = _TRAILING_GEMARA_REF_RE.match(fixed_body)
    m_tan = _TRAILING_TANAKH_REF_RE.match(fixed_body)
    if m_gem:
        head = m_gem.group("head").strip()
        tail_ref = m_gem.group("tail").strip()
        tail_domain = "gemara"
    elif m_tan:
        head = m_tan.group("head").strip()
        tail_ref = m_tan.group("tail").strip()
        tail_domain = "tanakh"

    bavli_hit = _lookup_bavli_parshan(head, matcher) if tail_domain != "tanakh" else None
    tanakh_hit = _lookup_tanakh_parshan(head, matcher) if tail_domain != "gemara" else None

    if bavli_hit is None and tanakh_hit is None:
        return None

    # מילות חזרה בסיסיות לתנ"ך ("תורה", "פסוק"...) מופעלות רק כשיש הקשר תנ"ך ממשי
    is_tanakh_base_only = (
        bavli_hit is None
        and tanakh_hit is not None
        and tanakh_hit[0] == "_tanakh_base"
    )

    # 1. נסה לקרוא את הטקסט המוצג כרגע על המסך בפרויקט השו"ת
    live_ctx: Optional[ScreenContext] = None
    if use_screen:
        live_ctx = _get_live_screen_context(matcher, main_hwnd=main_hwnd)
        if live_ctx is not None:
            print(f"[SCREEN] זוהה הקשר מהמסך: {live_ctx}")

    if isinstance(live_ctx, GemaraContext):
        if is_tanakh_base_only:
            return None
        if bavli_hit is not None:
            return _build_gemara_parshan_result(
                live_ctx, bavli_hit, tail_ref, matcher, source_tag="engine_screen"
            )
        # המשתמש ביקש מפרש תנ"ך בלבד בזמן שעל המסך מוצגת גמרא
        assert tanakh_hit is not None
        return EngineResult(
            command=None,
            payload="",
            source="engine_screen",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"{tanakh_hit[1]} לא מפרש על מסכת {live_ctx.tractate_name}",
        )

    if isinstance(live_ctx, TanakhContext):
        if tanakh_hit is not None:
            return _build_tanakh_parshan_result(
                live_ctx, tanakh_hit, tail_ref, matcher, source_tag="engine_screen"
            )
        # המשתמש ביקש מפרש גמרא בלבד בזמן שעל המסך מוצג תנ"ך
        assert bavli_hit is not None
        label = bavli_hit[0] or "הגמרא"
        target_label = live_ctx.book_name or (f"פרשת {live_ctx.parasha_name}" if live_ctx.parasha_name else "התנך")
        return EngineResult(
            command=None,
            payload="",
            source="engine_screen",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"{label} לא מפרש על {target_label}",
        )

    # 2. גיבוי: הקשר אחרון שנפתח בקול בסשן הנוכחי
    if is_tanakh_base_only:
        if _last_tanakh is None:
            return None
        return _build_tanakh_parshan_result(
            _last_tanakh, tanakh_hit, tail_ref, matcher, source_tag="engine_context"
        )

    if tail_domain == "gemara":
        if _last_gemara is not None and bavli_hit is not None:
            return _build_gemara_parshan_result(
                _last_gemara, bavli_hit, tail_ref, matcher, source_tag="engine_context"
            )
        label = (bavli_hit[0] if bavli_hit else "") or "הגמרא"
        return EngineResult(
            command=None,
            payload="",
            source="engine_context",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"לא נפתחה עדיין גמרא עבור {label}",
        )

    if tail_domain == "tanakh":
        if _last_tanakh is not None and tanakh_hit is not None:
            return _build_tanakh_parshan_result(
                _last_tanakh, tanakh_hit, tail_ref, matcher, source_tag="engine_context"
            )
        label = (tanakh_hit[1] if tanakh_hit else "") or "התנך"
        return EngineResult(
            command=None,
            payload="",
            source="engine_context",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"לא נפתח עדיין תנך עבור {label}",
        )

    # מפרש משותף לגמרא ולתנ"ך (כגון רש"י, רמב"ן, רשב"ם): בחר לפי ההקשר האחרון שנפתח
    if bavli_hit is not None and tanakh_hit is not None:
        if _last_context_kind == "tanakh" and _last_tanakh is not None:
            return _build_tanakh_parshan_result(
                _last_tanakh, tanakh_hit, tail_ref, matcher, source_tag="engine_context"
            )
        if _last_context_kind == "gemara" and _last_gemara is not None:
            return _build_gemara_parshan_result(
                _last_gemara, bavli_hit, tail_ref, matcher, source_tag="engine_context"
            )
        if _last_gemara is not None:
            return _build_gemara_parshan_result(
                _last_gemara, bavli_hit, tail_ref, matcher, source_tag="engine_context"
            )
        if _last_tanakh is not None:
            return _build_tanakh_parshan_result(
                _last_tanakh, tanakh_hit, tail_ref, matcher, source_tag="engine_context"
            )
        label = bavli_hit[0] or tanakh_hit[1] or "המפרש"
        return EngineResult(
            command=None,
            payload="",
            source="engine_context",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"לא נפתחה עדיין גמרא או תנך עבור {label}",
        )

    if bavli_hit is not None:
        if _last_gemara is not None:
            return _build_gemara_parshan_result(
                _last_gemara, bavli_hit, tail_ref, matcher, source_tag="engine_context"
            )
        label = bavli_hit[0] or "הגמרא"
        return EngineResult(
            command=None,
            payload="",
            source="engine_context",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="INVALID_COMBINATION",
            tts_feedback=f"לא נפתחה עדיין גמרא עבור {label}",
        )

    assert tanakh_hit is not None
    if _last_tanakh is not None:
        return _build_tanakh_parshan_result(
            _last_tanakh, tanakh_hit, tail_ref, matcher, source_tag="engine_context"
        )
    label = tanakh_hit[1] or "התנך"
    return EngineResult(
        command=None,
        payload="",
        source="engine_context",
        corrected="",
        confidence=0.0,
        book_ok=False,
        status="INVALID_COMBINATION",
        tts_feedback=f"לא נפתח עדיין תנך עבור {label}",
    )


def _remember_context_from_result(result, matcher: CommandMatcher) -> None:
    """שומר את ההקשר האחרון (גמרא או תנ"ך/פרשה) מכל פתיחה תקינה."""
    global _last_gemara, _last_tanakh, _last_context_kind
    if result.status != MatchStatus.OK:
        return
    pf = result.parsed_fields or {}

    if result.schema_type == SchemaType.BAVLI_DAF:
        tractate_name = str(pf.get("tractate_name") or "").strip()
        tractate_id = str(pf.get("tractate") or "").strip()
        daf = pf.get("daf")
        amud = str(pf.get("amud") or "א").strip() or "א"
        if tractate_name and isinstance(daf, int) and daf >= 2:
            _last_gemara = GemaraContext(
                tractate_id=tractate_id,
                tractate_name=tractate_name,
                daf=daf,
                amud=amud,
                source="voice",
            )
            _last_context_kind = "gemara"

    elif result.schema_type == SchemaType.TANAKH_PEREK_PASUK:
        book_id = str(pf.get("book") or "").strip()
        book_name = str(pf.get("book_name") or "").strip()
        perek = pf.get("perek")
        pasuk = pf.get("pasuk")
        book_obj = matcher.index.tanakh_books.get(book_id)
        division = book_obj.division if book_obj is not None else ""
        if book_obj is not None and not book_name:
            book_name = book_obj.canonical_name
        if book_id and book_name and isinstance(perek, int) and perek >= 1:
            _last_tanakh = TanakhContext(
                book_id=book_id,
                book_name=book_name,
                division=division,
                perek=perek,
                pasuk=pasuk if isinstance(pasuk, int) and pasuk >= 1 else None,
                source="voice",
            )
            _last_context_kind = "tanakh"

    elif result.schema_type == SchemaType.PARASHA:
        parasha_id = str(pf.get("parasha") or "").strip()
        parasha_name = str(pf.get("parasha_name") or "").strip()
        book_name = str(pf.get("book") or "").strip()
        perek = pf.get("perek")
        pasuk = pf.get("pasuk")
        book_id = ""
        division = "תורה"
        for b in matcher.index.tanakh_books.values():
            if b.canonical_name == book_name:
                book_id = b.id
                division = b.division
                break
        if parasha_id and parasha_name:
            _last_tanakh = TanakhContext(
                book_id=book_id,
                book_name=book_name,
                division=division,
                perek=perek if isinstance(perek, int) and perek >= 1 else None,
                pasuk=pasuk if isinstance(pasuk, int) and pasuk >= 1 else None,
                parasha_id=parasha_id,
                parasha_name=parasha_name,
                source="voice",
            )
            _last_context_kind = "tanakh"


def _remember_gemara_from_result(result) -> None:
    """תאימות לאחור — מפנה אל _remember_context_from_result."""
    _remember_context_from_result(result, _get_matcher())


def _get_matcher() -> CommandMatcher:
    global _matcher
    if _matcher is None:
        _matcher = CommandMatcher(load_schema_index())
    return _matcher


def warm_up() -> None:
    """Pre-warm the matcher index at startup so first utterance has <10ms latency."""
    _get_matcher()


def get_whisper_prompt() -> str:
    """Return the compact (<=220 char / <=224 token) Whisper initial_prompt."""
    global _whisper_prompt
    if _whisper_prompt is None:
        _whisper_prompt = generate_whisper_prompt(_get_matcher().index)
    return _whisper_prompt


@dataclass
class EngineResult:
    """תוצאה ממנוע הזיהוי החדש — תואמת ל-Resolution מבחינת שדות שימושיים."""

    command: str | None
    payload: str
    source: str
    corrected: str
    confidence: float
    book_ok: bool = True
    status: str = ""
    tts_feedback: str = ""


# מיפוי פעולות המנוע החדש → שמות פקודות של ResponsaController
_ACTION_TO_COMMAND = {
    Action.OPEN: "open",
    Action.SEARCH: "find",
    Action.NAVIGATE: "open",
}

# פקודות פעולה פשוטות (בלי reference) — עוברות ל-controller ישירות
_SIMPLE_COMMANDS = {
    "סגור את כל החלונות": "close_all", "תסגור את כל החלונות": "close_all",
    "סגור כל החלונות": "close_all", "תסגור כל החלונות": "close_all",
    "סגור את הכל": "close_all", "סגור את הכול": "close_all",
    "תסגור את הכל": "close_all", "תסגור את הכול": "close_all",
    "סגור הכל": "close_all", "סגור הכול": "close_all",
    "תסגור הכל": "close_all", "תסגור הכול": "close_all",
    "לסגור הכל": "close_all", "לסגור הכול": "close_all",
    "סוגר הכל": "close_all", "סוגר הכול": "close_all",
    "סגירת הכל": "close_all", "סגירת הכול": "close_all",
    "סגור": "close", "סגורי": "close", "סגירה": "close", "סוגר": "close",
    "תסגור": "close",
    "צא": "close", "תצא": "close", "יציאה": "close",
    "קדימה": "forward", "קדימא": "forward",
    "לך קדימה": "forward", "עבור קדימה": "forward", "תמשיך קדימה": "forward",
    "אחורה": "backward", "אחורנית": "backward",
    "חזור אחורה": "backward", "לך אחורה": "backward", "עבור אחורה": "backward",
    "הבא": "next", "הבאה": "next", "הבא בבקשה": "next",
    "אישור": "enter", "אשר": "enter", "אוקיי": "enter", "אוקי": "enter",
    "למעלה": "up", "מעלה": "up",
    "למטה": "down", "מטה": "down",
}

_SORTED_SIMPLE_COMMANDS = sorted(_SIMPLE_COMMANDS.items(), key=lambda x: -len(x[0]))


def _normalize_simple_text(text: str) -> str:
    cleaned = _SIMPLE_PUNCT_RE.sub(" ", text)
    return _SPACES_RE.sub(" ", cleaned).strip()


def resolve_with_engine(
    text: str,
    *,
    use_screen: bool = True,
    main_hwnd: Optional[int] = None,
) -> EngineResult:
    """מנתח טקסט קולי עם המנוע החדש ומחזיר תוצאה נקייה (בלי גרש/גרשיים)."""
    # 1. פקודות פעולה פשוטות (סגור, הבא, למעלה...) — כולל סימני פיסוק כמו "הבא, בבקשה."
    cleaned_simple = _normalize_simple_text(text)
    for phrase, cmd in _SORTED_SIMPLE_COMMANDS:
        if cleaned_simple == phrase or cleaned_simple.startswith(phrase + " "):
            return EngineResult(
                command=cmd,
                payload="",
                source="engine",
                corrected=phrase,
                confidence=1.0,
                book_ok=True,
                status="OK",
                tts_feedback="",
            )

    # 2. זיהוי reference (מסכת דף, פרשה, רמב"ם, שולחן ערוך...)
    m = _get_matcher()
    result = m.match(text)

    # 3. חיפוש חופשי בתוך הטקסט (Ctrl+F): "חפש/מצא/נמצא <query>" עובר ישירות לחיפוש
    #    בלי להיחסם ע"י בדיקות טווח/חלק של מקורות ובלי למחוק מילים כמו "על" מהביטוי
    if result.action == Action.SEARCH:
        raw_query = clean_spoken_command(text).text
        query = _QUOTE_STRIP_RE.sub("", raw_query)
        query = _SIMPLE_PUNCT_RE.sub(" ", query)
        query = _SPACES_RE.sub(" ", query).strip()
        if query:
            return EngineResult(
                command="find",
                payload=query,
                source="engine",
                corrected=query,
                confidence=1.0,
                book_ok=True,
                status="OK",
                tts_feedback=f"מחפש {query}",
            )
        return EngineResult(
            command=None,
            payload="",
            source="engine",
            corrected="",
            confidence=0.0,
            book_ok=False,
            status="NEEDS_FALLBACK",
            tts_feedback="מה לחפש?",
        )

    command = _ACTION_TO_COMMAND.get(result.action, "open")
    payload = result.canonical_command or ""

    if result.status == MatchStatus.OK and payload:
        _remember_context_from_result(result, m)
        return EngineResult(
            command=command,
            payload=payload,
            source="engine",
            corrected=payload,
            confidence=result.confidence / 100.0,
            book_ok=True,
            status="OK",
            tts_feedback=result.tts_feedback,
        )

    # 3b. בקשת מפרש בלבד (כמו "רש"י", "תוספות", "ריטב"א", "מצודת דוד", "רד"ק")
    #     קורא תחילה מהמסך החי של פרויקט השו"ת, ובגיבוי משתמש בהקשר האחרון שנפתח
    if result.status == MatchStatus.NEEDS_FALLBACK:
        ctx_res = _try_contextual_parshan(
            text, m, use_screen=use_screen, main_hwnd=main_hwnd
        )
        if ctx_res is not None:
            return ctx_res

    # 4. שגיאה דטרמיניסטית (INVALID_RANGE / INVALID_COMBINATION / AMBIGUOUS_SECTION) או NEEDS_FALLBACK
    # לעולם לא מבצעים פקודה לא תקינה!
    return EngineResult(
        command=None,
        payload="",
        source="engine",
        corrected="",
        confidence=0.0,
        book_ok=False,
        status=result.status.value,
        tts_feedback=result.tts_feedback,
    )
