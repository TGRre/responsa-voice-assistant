# -*- coding: utf-8 -*-
"""
engine_bridge.py — גשר בין מנוע הזיהוי החדש (responsa_voice_engine)
לבין צינור הקול הקיים (responsa_voice).

המנוע החדש מזהה פקודות קוליות עבריות ומייצר טקסט קנוני
בלי גרש/גרשיים — מה שתוכנת פרויקט השו\"ת יודעת לקרוא.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

# הוסף את תיקיית המנוע כדי לייבא את responsa_voice_engine (עובד גם ב-PyInstaller)
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _ENGINE_ROOT = Path(sys._MEIPASS) / "responsa_voice_engine"  # type: ignore[attr-defined]
else:
    _ENGINE_ROOT = Path(__file__).resolve().parent.parent / "responsa_voice_engine"
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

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
    r"(?:\s+(?:על\s+הדף|הדף|בדף|בגמרא|על\s+הגמרא|הגמרא|כאן|פה|הזה|הזו))+$"
)
_TRAILING_REF_RE = re.compile(
    r"^(?P<head>.+?)\s+(?P<tail>(?:דף\s+\S+(?:\s+עמוד\s+\S+)?|עמוד\s+\S+))$"
)


@dataclass
class GemaraContext:
    """שומר את הגמרא האחרונה שנפתחה כדי לפתוח עליה מפרשים בשמם בלבד."""

    tractate_id: str
    tractate_name: str
    daf: int
    amud: str = "א"


_last_gemara: GemaraContext | None = None


def get_last_gemara() -> GemaraContext | None:
    """מחזיר את הגמרא האחרונה שנפתחה בסשן הנוכחי (או None)."""
    return _last_gemara


def set_last_gemara(ctx: GemaraContext | None) -> None:
    """מעדכן ידנית את הקשר הגמרא האחרונה."""
    global _last_gemara
    _last_gemara = ctx


def clear_last_gemara() -> None:
    """מאפס את הקשר הגמרא האחרונה."""
    global _last_gemara
    _last_gemara = None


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


def _try_contextual_parshan(
    text: str, matcher: CommandMatcher
) -> EngineResult | None:
    """
    אם המשתמש ביקש רק שם מפרש (כמו 'רש"י', 'תוספות', 'ריטב"א', או 'רש"י עמוד ב'),
    פותח את המפרש על הגמרא האחרונה שנפתחה.
    """
    cleaned = clean_spoken_command(text)
    body = _QUOTE_STRIP_RE.sub("", cleaned.text)
    body = _SIMPLE_PUNCT_RE.sub(" ", body)
    body = _SPACES_RE.sub(" ", body).strip()
    body = _CONTEXT_FILLER_TAIL_RE.sub("", body).strip()
    if not body:
        return None

    # בדוק אם צוין גם דף/עמוד בסוף (למשל "רשי עמוד ב" או "תוספות דף ג")
    fixed_body = fix_structural_errors(body)
    tail_ref = ""
    head = fixed_body
    m_tail = _TRAILING_REF_RE.match(fixed_body)
    if m_tail:
        head = m_tail.group("head").strip()
        tail_ref = m_tail.group("tail").strip()

    hit = _lookup_bavli_parshan(head, matcher)
    if hit is None:
        return None

    comm_name, ref_type = hit
    ctx = _last_gemara
    if ctx is None:
        label = comm_name or "הגמרא"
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

    daf_gem = int_to_gematria(ctx.daf)

    # אם צוין דף/עמוד חדש יחד עם המפרש — הרץ דרך המנוע המלא עם המסכת האחרונה
    if tail_ref and ref_type in ("daf_amud", "gemara"):
        if tail_ref.startswith("עמוד "):
            synthetic = f"פתח {comm_name} {ctx.tractate_name} דף {daf_gem} {tail_ref}".strip()
        else:
            synthetic = f"פתח {comm_name} {ctx.tractate_name} {tail_ref}".strip()
        res = matcher.match(synthetic)
        if res.status == MatchStatus.OK and res.canonical_command:
            _remember_gemara_from_result(res)
            return EngineResult(
                command="open",
                payload=res.canonical_command,
                source="engine_context",
                corrected=res.canonical_command,
                confidence=1.0,
                book_ok=True,
                status="OK",
                tts_feedback=res.tts_feedback or f"פותח {res.canonical_command}",
            )
        return EngineResult(
            command=None,
            payload="",
            source="engine_context",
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
                source="engine_context",
                corrected="",
                confidence=0.0,
                book_ok=False,
                status="INVALID_COMBINATION",
                tts_feedback=f"אין ריף על מסכת {ctx.tractate_name}",
            )
        payload = f"ריף {ctx.tractate_name}"
    else:
        # ראש (perek_siman) — פותח ראש על המסכת האחרונה
        payload = f"{comm_name} {ctx.tractate_name}"

    return EngineResult(
        command="open",
        payload=payload,
        source="engine_context",
        corrected=payload,
        confidence=1.0,
        book_ok=True,
        status="OK",
        tts_feedback=f"פותח {payload}",
    )


def _remember_gemara_from_result(result) -> None:
    """שומר את המסכת/דף/עמוד מכל פתיחה תקינה של גמרא או מפרש גמרא."""
    global _last_gemara
    if result.status != MatchStatus.OK or result.schema_type != SchemaType.BAVLI_DAF:
        return
    pf = result.parsed_fields or {}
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
        )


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


def resolve_with_engine(text: str) -> EngineResult:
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
        _remember_gemara_from_result(result)
        return EngineResult(
            command=command,
            payload=payload,
            source="engine",
            corrected=payload,
            confidence=result.confidence / 100.0,
            book_ok=True,
            status=result.status.value,
            tts_feedback=result.tts_feedback,
        )

    # 3b. בקשת מפרש בלבד (כמו "רש"י", "תוספות", "ריטב"א") — נפתח על הגמרא האחרונה שנפתחה
    if result.status == MatchStatus.NEEDS_FALLBACK:
        ctx_res = _try_contextual_parshan(text, m)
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
