# -*- coding: utf-8 -*-
"""
screen_reader.py — קריאת הטקסט/המקור המוצג כרגע בחלון פרויקט השו"ת (RESPONSA.exe).

מאתר את החלון הפעיל בתוך פרויקט השו"ת (MDI child פעיל, תיבת "חלונות..." ComboBox 1296,
פקדי כותרת פנימיים, כותרת החלון הראשי, שורת מצב, ו-UIA כגיבוי) ומחלץ ממנו
הקשר תורני מדויק (גמרא: מסכת + דף + עמוד, או תנ"ך: ספר + פרק + פסוק / פרשה).

פועל 100% אופליין תוך מילישניות בודדות, בלי OCR ובלי להזיז פוקוס.

CLI לדיאגנוסטיקה חיה:
    python screen_reader.py --inspect
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Union

# הוסף את תיקיית המנוע כדי לייבא את responsa_voice_engine (עובד גם ב-PyInstaller)
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    _ENGINE_ROOT = Path(sys._MEIPASS) / "responsa_voice_engine"  # type: ignore[attr-defined]
else:
    _ENGINE_ROOT = Path(__file__).resolve().parent.parent / "responsa_voice_engine"
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

from src.hebrew_utils import parse_hebrew_number
from src.models import MatchStatus, SchemaType

try:
    import win32con
    import win32gui
    import win32process
    _WIN32_AVAILABLE = True
except ImportError:
    win32con = None  # type: ignore[assignment]
    win32gui = None  # type: ignore[assignment]
    win32process = None  # type: ignore[assignment]
    _WIN32_AVAILABLE = False

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore[assignment]

try:
    from config import (
        RESPONSA_PROCESS_NAME,
        RESPONSA_WINDOW_CLASS,
        RESPONSA_WINDOW_TITLE_PATTERNS,
    )
except ImportError:
    RESPONSA_PROCESS_NAME = "RESPONSA"
    RESPONSA_WINDOW_CLASS = "ResponsaProject"
    RESPONSA_WINDOW_TITLE_PATTERNS = [r"השו.?ת", r"responsa"]


# Win32 constants
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_WM_MDIGETACTIVE = 0x0229
_CB_GETCURSEL = 0x0147
_CB_GETLBTEXT = 0x0148
_CB_GETLBTEXTLEN = 0x0149
_SMTO_ABORTIFHUNG = 0x0002
_WINDOWS_SELECTOR_CTRL_ID = 1296
_SEND_TIMEOUT_MS = 150


# ============================================================
# 1. טיפוסי ההקשר הפעיל
# ============================================================

@dataclass
class GemaraContext:
    """שומר הקשר גמרא (מסכת, דף, עמוד) לפתיחת מפרשים בשמם בלבד."""

    tractate_id: str
    tractate_name: str
    daf: int
    amud: str = "א"
    source: str = ""  # "mdi_title" | "windows_combo" | "child_ctrl" | "main_title" | "uia" | "voice"


@dataclass
class TanakhContext:
    """שומר הקשר תנ"ך (ספר, פרק, פסוק אופציונלי, או פרשה) לפתיחת מפרשים בשמם בלבד."""

    book_id: str = ""
    book_name: str = ""
    division: str = ""  # "תורה" | "נביאים" | "כתובים"
    perek: Optional[int] = None
    pasuk: Optional[int] = None
    parasha_id: str = ""
    parasha_name: str = ""
    source: str = ""


ScreenContext = Union[GemaraContext, TanakhContext]


# ============================================================
# 2. קריאת טקסט מחלונות Win32 (בטוח חוצה-תהליכים, ללא חסימה)
# ============================================================

def _send_message_timeout(hwnd: int, msg: int, wparam: int = 0, lparam: int = 0) -> Optional[int]:
    """SendMessageTimeoutW עם timeout קצר למניעת תקיעה אם התוכנה עסוקה."""
    try:
        user32 = ctypes.windll.user32
        result = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            wintypes.HWND(hwnd),
            ctypes.c_uint(msg),
            ctypes.c_size_t(wparam),
            ctypes.c_ssize_t(lparam),
            _SMTO_ABORTIFHUNG,
            _SEND_TIMEOUT_MS,
            ctypes.byref(result),
        )
        if not ok:
            return None
        return int(result.value)
    except Exception:
        return None


def _get_window_text_safe(hwnd: int, max_chars: int = 1024) -> str:
    """קורא טקסט מפקד או חלון (כולל חוצה-תהליכים דרך WM_GETTEXT)."""
    if not _WIN32_AVAILABLE or not hwnd:
        return ""
    try:
        if not win32gui.IsWindow(hwnd):
            return ""
    except Exception:
        return ""

    # 1. נסה WM_GETTEXT (עובד גם עבור Edit/Static/RichEdit בתהליך אחר)
    try:
        length = _send_message_timeout(hwnd, _WM_GETTEXTLENGTH)
        if length is not None and length > 0:
            buf_len = min(length, max_chars) + 1
            buf = ctypes.create_unicode_buffer(buf_len)
            user32 = ctypes.windll.user32
            res = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                wintypes.HWND(hwnd),
                ctypes.c_uint(_WM_GETTEXT),
                ctypes.c_size_t(buf_len),
                ctypes.cast(buf, ctypes.c_void_p).value,
                _SMTO_ABORTIFHUNG,
                _SEND_TIMEOUT_MS,
                ctypes.byref(res),
            )
            if ok and buf.value:
                return buf.value.strip()
    except Exception:
        pass

    # 2. fallback: GetWindowText
    try:
        return (win32gui.GetWindowText(hwnd) or "").strip()
    except Exception:
        return ""


def _get_combobox_selected_text(hwnd: int) -> str:
    """קורא את הפריט הנבחר מתוך ComboBox Win32 (כגון תיבת 'חלונות...' 1296)."""
    if not _WIN32_AVAILABLE or not hwnd:
        return ""
    try:
        sel = _send_message_timeout(hwnd, _CB_GETCURSEL)
        if sel is not None and sel >= 0 and sel != 0xFFFFFFFF:
            length = _send_message_timeout(hwnd, _CB_GETLBTEXTLEN, sel, 0)
            if length is not None and 0 < length < 1024:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32 = ctypes.windll.user32
                res = ctypes.c_size_t(0)
                ok = user32.SendMessageTimeoutW(
                    wintypes.HWND(hwnd),
                    ctypes.c_uint(_CB_GETLBTEXT),
                    ctypes.c_size_t(sel),
                    ctypes.cast(buf, ctypes.c_void_p).value,
                    _SMTO_ABORTIFHUNG,
                    _SEND_TIMEOUT_MS,
                    ctypes.byref(res),
                )
                if ok and buf.value:
                    return buf.value.strip()
    except Exception:
        pass
    return _get_window_text_safe(hwnd)


def _window_title_matches(title: str) -> bool:
    if not title:
        return False
    low = title.lower()
    if "שורת המשימות" in title or "taskbar" in low or "program manager" in low:
        return False
    return any(re.search(pat, title, re.IGNORECASE) for pat in RESPONSA_WINDOW_TITLE_PATTERNS)


def find_responsa_main_hwnd(hint_hwnd: Optional[int] = None) -> Optional[int]:
    """מאתר את החלון הראשי הפעיל של פרויקט השו"ת."""
    if not _WIN32_AVAILABLE:
        return None

    if hint_hwnd:
        try:
            if win32gui.IsWindow(hint_hwnd):
                return hint_hwnd
        except Exception:
            pass

    target_pids: set[int] = set()
    if psutil is not None:
        try:
            proc_target = (RESPONSA_PROCESS_NAME + ".exe").lower()
            for proc in psutil.process_iter(["pid", "name"]):
                if proc.info["name"] and proc.info["name"].lower() == proc_target:
                    target_pids.add(proc.info["pid"])
        except Exception:
            pass

    by_class: list[int] = []
    by_pid_title: list[int] = []
    by_title: list[int] = []

    def _cb(hwnd: int, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            cls = win32gui.GetClassName(hwnd) or ""
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if cls == RESPONSA_WINDOW_CLASS:
                by_class.append(hwnd)
                return True
            title = win32gui.GetWindowText(hwnd) or ""
            if target_pids and pid in target_pids and title:
                by_pid_title.append(hwnd)
            elif _window_title_matches(title):
                by_title.append(hwnd)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return None

    for bucket in (by_class, by_pid_title, by_title):
        if bucket:
            return bucket[0]
    return None


def _enum_children(parent_hwnd: int) -> list[int]:
    children: list[int] = []

    def _cb(hwnd: int, _):
        children.append(hwnd)
        return True

    try:
        win32gui.EnumChildWindows(parent_hwnd, _cb, None)
    except Exception:
        pass
    return children


def _find_mdi_client(main_hwnd: int) -> Optional[int]:
    for child in _enum_children(main_hwnd):
        try:
            cls = (win32gui.GetClassName(child) or "").lower()
            if cls == "mdiclient":
                return child
        except Exception:
            continue
    return None


def _get_active_mdi_child(mdi_client: int) -> Optional[int]:
    """מחזיר את ה-HWND של חלון ה-MDI הפעיל (WM_MDIGETACTIVE עם גיבוי Z-order)."""
    active = _send_message_timeout(mdi_client, _WM_MDIGETACTIVE)
    if active:
        try:
            if win32gui.IsWindow(active):
                return active
        except Exception:
            pass

    # גיבוי: הילד העליון ביותר ב-Z-order בתוך MDIClient
    try:
        child = win32gui.GetWindow(mdi_client, win32con.GW_CHILD)
        while child:
            if win32gui.IsWindowVisible(child):
                return child
            child = win32gui.GetWindow(child, win32con.GW_HWNDNEXT)
    except Exception:
        pass
    return None


def collect_responsa_screen_candidates(
    main_hwnd: Optional[int] = None,
    *,
    include_uia_fallback: bool = True,
) -> list[tuple[str, str]]:
    """
    אוסף רשימת זוגות (source_tag, text) מתוך חלון פרויקט השו"ת בסדר עדיפויות.

    סדר העדיפויות:
    1. כותרת חלון ה-MDI הפעיל (הטקסט המוצג כרגע בחלון הפעיל)
    2. תיבת בחירת החלונות ("חלונות...", ComboBox 1296)
    3. פקדי כותרת/סטטוס/טקסט בתוך חלון ה-MDI הפעיל (מלמעלה למטה)
    4. כותרת החלון הראשי (ובפרט החלק שבתוך [סוגריים מרובעים]) ושורת המצב שלו
    5. חלונות MDI גלויים אחרים ב-Z-order (אם הכותרת הראשית לא הכילה מקור)
    """
    if not _WIN32_AVAILABLE:
        return []

    hwnd = find_responsa_main_hwnd(main_hwnd)
    if not hwnd:
        return []

    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(source: str, raw_text: str) -> None:
        txt = (raw_text or "").strip()
        if not txt or len(txt) < 2:
            return
        # פצל טקסטים ארוכים (כגון תוכן RichEdit) לשורות הראשונות בלבד
        if "\n" in txt or "\r" in txt:
            lines = [ln.strip() for ln in re.split(r"[\r\n]+", txt) if ln.strip()]
            for ln in lines[:6]:
                snippet = ln[:220]
                if snippet not in seen:
                    seen.add(snippet)
                    candidates.append((source, snippet))
            return
        snippet = txt[:220]
        if snippet not in seen:
            seen.add(snippet)
            candidates.append((source, snippet))

    # 1. MDI client -> active MDI child
    mdi_client = _find_mdi_client(hwnd)
    active_mdi: Optional[int] = None
    if mdi_client:
        active_mdi = _get_active_mdi_child(mdi_client)
        if active_mdi:
            _add("mdi_title", _get_window_text_safe(active_mdi))

    # 2. Main window ComboBox 1296 ("חלונות...") & status bar
    main_children = _enum_children(hwnd)
    status_texts: list[str] = []
    for child in main_children:
        try:
            ctrl_id = win32gui.GetDlgCtrlID(child)
            cls = (win32gui.GetClassName(child) or "").lower()
            if ctrl_id == _WINDOWS_SELECTOR_CTRL_ID and "combo" in cls:
                _add("windows_combo", _get_combobox_selected_text(child))
                # גם ה-Edit הפנימי של ה-ComboBox
                for sub in _enum_children(child):
                    _add("windows_combo", _get_window_text_safe(sub))
            elif "statusbar" in cls:
                st = _get_window_text_safe(child)
                if st:
                    status_texts.append(st)
        except Exception:
            continue

    # 3. פקדים פנימיים בתוך חלון ה-MDI הפעיל (כותרות, עריכה, טקסט)
    if active_mdi:
        mdi_ctrl_items: list[tuple[int, str, str]] = []
        for child in _enum_children(active_mdi):
            try:
                if not win32gui.IsWindowVisible(child):
                    continue
                cls = (win32gui.GetClassName(child) or "").lower()
                rect = win32gui.GetWindowRect(child)
                top_y = rect[1]
                if "combo" in cls:
                    txt = _get_combobox_selected_text(child)
                else:
                    txt = _get_window_text_safe(child, max_chars=512)
                if txt:
                    mdi_ctrl_items.append((top_y, cls, txt))
            except Exception:
                continue
        mdi_ctrl_items.sort(key=lambda item: item[0])
        for _y, _cls, txt in mdi_ctrl_items:
            _add("child_ctrl", txt)

    # 4. כותרת החלון הראשי (למשל כשחלון MDI מוגדל: "פרוייקט השו\"ת - [יבמות דף יב עמוד ב]")
    main_title = _get_window_text_safe(hwnd)
    if main_title:
        for bracketed in re.findall(r"\[([^\[\]]+)\]", main_title):
            _add("main_title", bracketed)
        _add("main_title", main_title)

    for st in status_texts:
        _add("status_bar", st)

    # 5. אם אין חלון MDI פעיל שזוהה, נסה UIA רק כגיבוי (נקרא ע"י הקורא אם Win32 לא הספיק)
    if include_uia_fallback and not candidates:
        for uia_txt in _collect_uia_candidates(active_mdi or hwnd):
            _add("uia", uia_txt)

    return candidates


def _collect_uia_candidates(target_hwnd: int) -> list[str]:
    """גיבוי UIA — קורא שמות/ערכים של פקדי מסמך וכותרת בחלון היעד."""
    texts: list[str] = []
    try:
        from pywinauto import Application

        app = Application(backend="uia").connect(handle=target_hwnd, timeout=1.5)
        win = app.window(handle=target_hwnd)
        title = (win.window_text() or "").strip()
        if title:
            texts.append(title)
        for ctrl in win.descendants()[:60]:
            try:
                elem = ctrl.element_info
                ctype = (elem.control_type or "").lower()
                if ctype in ("titlebar", "tabitem", "text", "edit", "combobox", "document", "pane"):
                    name = (elem.name or "").strip()
                    if name and len(name) >= 3:
                        texts.append(name[:220])
            except Exception:
                continue
    except Exception:
        pass
    return texts


# ============================================================
# 3. פענוח כותרת/טקסט ממסך השו"ת → ScreenContext
# ============================================================

_QUOTE_RE = re.compile(r"[\"״'׳\u2019`]")
_MULTI_SPACE_RE = re.compile(r"\s+")
_PAREN_RE = re.compile(r"\(([^()]+)\)")

# ביטויי רעש נפוצים בכותרות פרויקט השו"ת שאינם חלק משם הספר/המקום
_NOISE_PHRASES: tuple[str, ...] = (
    "תורה נביאים וכתובים",
    "תורה נביאים כתובים",
    "פרוייקט השות",
    "פרויקט השות",
    "שולחן עבודה בסיסי",
    "שולחן עבודה",
    "מקראות גדולות",
    "תלמוד בבלי",
    "נביאים ראשונים",
    "נביאים אחרונים",
    "חמש מגילות",
    "תרי עשר",
    "חידושי הלכות",
    "חידושי אגדות",
    "חידושי הרמבן",
    "חידושי הרשבא",
    "חידושי הריטבא",
    "חידושי הרן",
    "בית הבחירה למאירי",
    "בית הבחירה",
    "על התלמוד",
    "על הגמרא",
    "על השס",
    "על התורה",
    "על התנך",
    "על הנביאים",
    "על הכתובים",
    "על הנך",
    "על מסכת",
    "פירוש",
    "חידושי",
    "מסכת",
    "בבלי",
    "תלמוד",
    "תנך",
    "מקרא",
    "נביאים",
    "כתובים",
    "חומש",
    "ספר",
    "תורה",
    "מגילת",
    "שס",
    "נך",
)

# מילות סינון לחיבורי הלכה/רמב"ם כדי לא לבלבל אותם עם גמרא או תנ"ך
_NON_GEMARA_TANAKH_RE = re.compile(
    r"(?:^|\s)(?:רמבם|משנה\s+תורה|הלכות|שולחן\s+ערוך|שוע|משנה\s+ברורה|ערוך\s+השולחן|אורח\s+חיים|יורה\s+דעה|אבן\s+העזר|חושן\s+משפט)(?:\s|$)"
)


def _preprocess_title(raw: str) -> str:
    """מנרמל כותרת/טקסט מחלון השו"ת לצורה נקייה שהמנוע יודע לנתח."""
    s = (raw or "").strip()
    if not s:
        return ""

    # המרת קיצורי עמוד/פרק/פסוק לפני הסרת גרשיים
    s = re.sub(r'ע["״\'׳\u2019]\s*א(?![א-ת])', " עמוד א", s)
    s = re.sub(r'ע["״\'׳\u2019]\s*ב(?![א-ת])', " עמוד ב", s)
    s = re.sub(r"(?:^|[\s,\-\u2013\u2014:|/])פר['׳]\s*([א-ת0-9])", r" פרק \1", s)
    s = re.sub(r"(?:^|[\s,\-\u2013\u2014:|/])פס['׳]\s*([א-ת0-9])", r" פסוק \1", s)
    s = re.sub(r"(?:^|[\s,\-\u2013\u2014:|/])פ['׳]\s*([א-ת0-9])", r" פרק \1", s)
    s = re.sub(r"(?:^|[\s,\-\u2013\u2014:|/])ד['׳]\s*([א-ת0-9])", r" דף \1", s)

    # טיפול בסימון עמוד מקוצר בגמרא: "יבמות יב:" -> עמוד ב, "יבמות יב." -> עמוד א
    # רק כשמדובר במילה עצמאית קצרה (1-3 אותיות) וכשאין "פרק"/"פסוק" בכותרת
    if "פרק" not in s and "פסוק" not in s:
        s = re.sub(
            r'(?:^|(?<=\s))([א-ת]["״]?[א-ת]{0,2})\s*:(?=\s|$|[,\-\)])',
            r"דף \1 עמוד ב ",
            s,
        )
        s = re.sub(
            r'(?:^|(?<=\s))([א-ת]["״]?[א-ת]{0,2})\.(?=\s|$|[,\-\)])',
            r"דף \1 עמוד א ",
            s,
        )

    # טיפול בטווחים כמו "דף יב עמוד א - דף יב עמוד ב" -> קח את ההתחלה
    s = re.sub(r"(עמוד\s+[אב])\s*[-–—]\s*(?:דף\s+\S+\s+)?(?:עמוד\s+[אב])", r"\1", s)

    # הסרת מספור חלונות מוביל כמו "1. " או "1) "
    s = re.sub(r"^\s*\d+[\.\)]\s*", "", s)
    # הסרת גירסה (למשל "גירסה 33")
    s = re.sub(r"גיר?סה\s*\d+", " ", s)

    # הסרת גרשיים וסימני פיסוק מפרידים
    s = _QUOTE_RE.sub("", s)
    s = re.sub(r"[-–—|/\\,;:\[\]]+", " ", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()

    # בדיקה מוקדמת: אל תבלבל רמב"ם / שו"ע עם תנ"ך או גמרא
    if _NON_GEMARA_TANAKH_RE.search(s):
        return ""

    # ניקוי ביטויי רעש של כותרות השו"ת
    for phrase in _NOISE_PHRASES:
        s = re.sub(rf"(?:^|\s){re.escape(phrase)}(?=\s|$)", " ", s)

    # ניקוי מילת יחס בודדת "על" שנשארה אחרי שם מפרש ("רשי על יבמות")
    s = re.sub(r"(?:^|\s)על(?=\s|$)", " ", s)
    # מניעת "דף דף" במקרה שהופיע גם "דף" וגם ":"
    s = re.sub(r"\bדף\s+דף\b", "דף", s)
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return s


def _result_to_context(res, matcher, source: str) -> Optional[ScreenContext]:
    """ממיר MatchResult תקין של CommandMatcher ל-GemaraContext או TanakhContext."""
    if res is None or res.status != MatchStatus.OK:
        return None
    pf = res.parsed_fields or {}

    if res.schema_type == SchemaType.BAVLI_DAF:
        tractate_name = str(pf.get("tractate_name") or "").strip()
        tractate_id = str(pf.get("tractate") or "").strip()
        daf = pf.get("daf")
        amud = str(pf.get("amud") or "א").strip() or "א"
        if tractate_name and isinstance(daf, int) and daf >= 2:
            return GemaraContext(
                tractate_id=tractate_id,
                tractate_name=tractate_name,
                daf=daf,
                amud=amud,
                source=source,
            )

    elif res.schema_type == SchemaType.TANAKH_PEREK_PASUK:
        book_id = str(pf.get("book") or "").strip()
        book_name = str(pf.get("book_name") or "").strip()
        perek = pf.get("perek")
        pasuk = pf.get("pasuk")
        book_obj = matcher.index.tanakh_books.get(book_id)
        division = book_obj.division if book_obj is not None else ""
        if book_obj is not None and not book_name:
            book_name = book_obj.canonical_name
        if book_id and book_name and isinstance(perek, int) and perek >= 1:
            return TanakhContext(
                book_id=book_id,
                book_name=book_name,
                division=division,
                perek=perek,
                pasuk=pasuk if isinstance(pasuk, int) and pasuk >= 1 else None,
                source=source,
            )

    elif res.schema_type == SchemaType.PARASHA:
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
            return TanakhContext(
                book_id=book_id,
                book_name=book_name,
                division=division,
                perek=perek if isinstance(perek, int) and perek >= 1 else None,
                pasuk=pasuk if isinstance(pasuk, int) and pasuk >= 1 else None,
                parasha_id=parasha_id,
                parasha_name=parasha_name,
                source=source,
            )

    return None


def _try_direct_title_patterns(cleaned: str, matcher, source: str) -> Optional[ScreenContext]:
    """
    פענוח משלים לכותרות קצרות/מפושטות של השו"ת שכוללות רעש לא מוכר לפניהן
    (כגון מפרש נדיר שלא ברשימה + שם ספר + דף/פרק).
    """
    if not cleaned:
        return None

    # נסה סיומות מתחילות מכל מילה (עד 5 מילים מובילות של שם מפרש/כותרת לא מוכר)
    tokens = cleaned.split()
    for start in range(1, min(len(tokens) - 1, 6)):
        sub = " ".join(tokens[start:])
        res = matcher.match(sub)
        ctx = _result_to_context(res, matcher, source)
        if ctx is not None:
            return ctx

    # פורמט מקוצר של גמרא עם פסיק בין דף לעמוד: "יבמות יב ב" (אחרי ניקוי פסיק)
    if len(tokens) >= 3 and tokens[-1] in ("א", "ב"):
        daf_val = parse_hebrew_number(tokens[-2])
        if daf_val is not None and daf_val >= 2:
            head = " ".join(tokens[:-2])
            res = matcher.match(f"{head} דף {tokens[-2]} עמוד {tokens[-1]}")
            ctx = _result_to_context(res, matcher, source)
            if ctx is not None:
                return ctx

    return None


def parse_screen_context(
    raw_text: str,
    matcher,
    *,
    source: str = "screen",
) -> Optional[ScreenContext]:
    """
    מפענח טקסט כותרת/מסך בודד להקשר תורני (GemaraContext או TanakhContext).

    תומך גם בכותרת של מפרש (כמו 'רש"י מסכת יבמות דף יב עמוד ב' או 'מצודת דוד יהושע פרק ד')
    ומחלץ את ספר היסוד והמקום המדויק.
    """
    if not raw_text or not raw_text.strip():
        return None

    # אם יש סוגריים כמו "בראשית פרק ו (פרשת נח)", נסה קודם בלי הסוגריים (יותר ספציפי)
    variants: list[str] = []
    if "(" in raw_text and ")" in raw_text:
        without_parens = _PAREN_RE.sub(" ", raw_text)
        variants.append(without_parens)
        for inner in _PAREN_RE.findall(raw_text):
            variants.append(inner)
    variants.append(raw_text)

    for variant in variants:
        cleaned = _preprocess_title(variant)
        if not cleaned:
            continue
        # כשכותרת כוללת גם שם חומש וגם "פרשת X" (כמו "בראשית פרשת נח"),
        # החומש ("בראשית") הוא גם שם פרשה ולכן נעדיף לפענח מ-"פרשת" והלאה כשאין פרק
        if "פרשת " in cleaned and "פרק" not in cleaned:
            parasha_sub = cleaned[cleaned.index("פרשת "):]
            res_p = matcher.match(parasha_sub)
            ctx_p = _result_to_context(res_p, matcher, source)
            if ctx_p is not None:
                return ctx_p
        res = matcher.match(cleaned)
        ctx = _result_to_context(res, matcher, source)
        if ctx is not None:
            return ctx
        ctx = _try_direct_title_patterns(cleaned, matcher, source)
        if ctx is not None:
            return ctx

    return None


def read_active_responsa_context(
    matcher,
    *,
    main_hwnd: Optional[int] = None,
    include_uia_fallback: bool = True,
) -> Optional[ScreenContext]:
    """
    קורא את המסך הפעיל של פרויקט השו"ת ומחזיר את ההקשר התורני המדויק.

    מחזיר GemaraContext, TanakhContext, או None אם התוכנה לא פתוחה / אין מקור מזוהה.
    """
    candidates = collect_responsa_screen_candidates(
        main_hwnd=main_hwnd,
        include_uia_fallback=False,
    )
    for source, text in candidates:
        ctx = parse_screen_context(text, matcher, source=source)
        if ctx is not None:
            return ctx

    # גיבוי UIA רק אם Win32 לא זיהה מקור
    if include_uia_fallback and _WIN32_AVAILABLE:
        hwnd = find_responsa_main_hwnd(main_hwnd)
        if hwnd:
            mdi_client = _find_mdi_client(hwnd)
            target = _get_active_mdi_child(mdi_client) if mdi_client else None
            for text in _collect_uia_candidates(target or hwnd):
                ctx = parse_screen_context(text, matcher, source="uia")
                if ctx is not None:
                    return ctx

    return None


# ============================================================
# CLI לדיאגנוסטיקה חיה
# ============================================================

def main() -> int:
    import argparse

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(
        description='בדיקת קריאת המסך הפעיל מתוך פרויקט השו"ת'
    )
    parser.add_argument("--inspect", action="store_true", help="מציג מועמדים וזיהוי חי מהשו\"ת")
    parser.add_argument("--parse", type=str, help="בודק פענוח של מחרוזת כותרת לדוגמה")
    args = parser.parse_args()

    from src.matcher import CommandMatcher
    from src.schema_loader import load_schema_index

    matcher = CommandMatcher(load_schema_index())

    if args.parse:
        ctx = parse_screen_context(args.parse, matcher, source="cli")
        print(f"Input  : {args.parse}")
        print(f"Cleaned: {_preprocess_title(args.parse)}")
        print(f"Context: {ctx}")
        return 0 if ctx is not None else 1

    hwnd = find_responsa_main_hwnd()
    print(f"[SCREEN] Responsa main hwnd: {hwnd}")
    if not hwnd:
        print("[SCREEN] פרויקט השו\"ת אינו פתוח כרגע.")
        return 1

    cands = collect_responsa_screen_candidates(hwnd, include_uia_fallback=True)
    print(f"[SCREEN] נמצאו {len(cands)} מועמדי טקסט:")
    for src, txt in cands:
        ctx = parse_screen_context(txt, matcher, source=src)
        marker = "✓" if ctx is not None else " "
        print(f"  [{marker}] ({src}) {txt!r}")
        if ctx is not None:
            print(f"       => {ctx}")

    detected = read_active_responsa_context(matcher, main_hwnd=hwnd)
    print(f"\n[SCREEN] תוצאה סופית: {detected}")
    return 0 if detected is not None else 1


if __name__ == "__main__":
    sys.exit(main())
