# -*- coding: utf-8 -*-
"""
hotkey_capture.py — קליטת מקש או צירוף מקשים (Tap-to-Bind) עבור כפתור ה-PTT.

מאפשר למשתמש ללחוץ על כל מקש שירצה (מקש בודד כמו Space / F9 / Right Ctrl / Caps Lock
או צירוף מקשים כמו Ctrl+Alt+V), מנרמל פריסת מקלדת עברית → אנגלית לפי scan code,
ומאמת שהתוצאה נתמכת ע"י ספריית keyboard.
"""

from __future__ import annotations

import ctypes
from typing import Optional

_MODIFIER_GENERIC: dict[str, str] = {
    "ctrl": "ctrl",
    "left ctrl": "ctrl",
    "right ctrl": "ctrl",
    "control": "ctrl",
    "left control": "ctrl",
    "right control": "ctrl",
    "alt": "alt",
    "left alt": "alt",
    "right alt": "alt",
    "alt gr": "alt",
    "shift": "shift",
    "left shift": "shift",
    "right shift": "shift",
    "windows": "windows",
    "left windows": "windows",
    "right windows": "windows",
    "win": "windows",
}

_MODIFIER_CANONICAL_NAME: dict[str, str] = {
    "control": "ctrl",
    "left control": "left ctrl",
    "right control": "right ctrl",
    "alt gr": "right alt",
    "win": "windows",
}

_MODIFIER_ORDER: tuple[str, ...] = ("ctrl", "alt", "shift", "windows")

_KEY_ALIASES: dict[str, str] = {
    "escape": "esc",
    "return": "enter",
    " ": "space",
    "spacebar": "space",
}

_MAPVK_VSC_TO_VK = 1


def _scan_code_to_ascii_key(scan_code: Optional[int]) -> Optional[str]:
    """ממיר scan code פיזי לאות/ספרה אנגלית (a-z / 0-9) בלי תלות בפריסת עברית."""
    if not scan_code or scan_code <= 0:
        return None
    try:
        user32 = getattr(ctypes, "windll", None)
        if user32 is None:
            return None
        vk = int(user32.user32.MapVirtualKeyW(int(scan_code), _MAPVK_VSC_TO_VK))
        if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
            return chr(vk).lower()
    except Exception:
        pass
    return None


def normalize_captured_key(
    name: str,
    *,
    scan_code: Optional[int] = None,
    is_keypad: bool = False,
) -> str:
    """מנרמל שם מקש מאירוע keyboard לשם קנוני תואם keyboard.add_hotkey."""
    raw = (name or "").strip().lower()
    if not raw:
        return ""

    if raw in _KEY_ALIASES:
        raw = _KEY_ALIASES[raw]

    if raw in _MODIFIER_CANONICAL_NAME:
        raw = _MODIFIER_CANONICAL_NAME[raw]

    if raw in _MODIFIER_GENERIC:
        return raw

    # פריסת מקלדת עברית/לא-לטינית: תרגום scan code פיזי למקש האנגלי התואם
    if not is_keypad and len(raw) == 1 and not raw.isascii():
        mapped = _scan_code_to_ascii_key(scan_code)
        if mapped:
            return mapped

    if is_keypad and len(raw) == 1 and raw.isdigit():
        return f"num {raw}"

    return raw


def validate_hotkey(hotkey: str) -> tuple[bool, str]:
    """מאמת שהמחרוזת ניתנת לרישום ב-keyboard.add_hotkey."""
    cleaned = (hotkey or "").strip()
    if not cleaned:
        return False, "מקש קיצור לא יכול להיות ריק"
    try:
        import keyboard

        keyboard.parse_hotkey(cleaned)
        return True, cleaned
    except Exception as exc:
        return False, f"מקש קיצור לא תקין ({cleaned}): {exc}"


class HotkeyCaptureSession:
    """
    מכונת מצבים נקייה לקליטת מקש PTT בלחיצה (ללא תלות ב-GUI).

    - לחיצה על מקש רגיל (עם או בלי modifiers) -> קולט מיד (למשל 'f9', 'space', 'ctrl+alt+v')
    - לחיצה ושחרור של modifier בלבד -> קולט את ה-modifier (למשל 'right ctrl', 'right alt')
    - לחיצה על Esc לבדו -> ביטול
    """

    def __init__(self) -> None:
        self._held_modifiers: dict[str, str] = {}  # generic -> specific name
        self._finished = False
        self._saw_keydown = False

    @property
    def finished(self) -> bool:
        return self._finished

    def _ordered_generic_modifiers(self) -> list[str]:
        return [m for m in _MODIFIER_ORDER if m in self._held_modifiers]

    def handle_event(
        self,
        event_type: str,
        name: str,
        *,
        scan_code: Optional[int] = None,
        is_keypad: bool = False,
    ) -> tuple[str, str]:
        """
        מעבד אירוע מקלדת ('down' / 'up').

        Returns:
            ("pending", preview)  — עדיין ממתין (modifier לחוץ)
            ("captured", hotkey)  — נקלט בהצלחה
            ("cancelled", "")     — המשתמש ביטל (Esc)
            ("ignored", "")       — אירוע לא רלוונטי
        """
        if self._finished:
            return ("ignored", "")

        key = normalize_captured_key(name, scan_code=scan_code, is_keypad=is_keypad)
        if not key:
            return ("ignored", "")

        ev = (event_type or "").lower()
        generic_mod = _MODIFIER_GENERIC.get(key)

        if ev == "down":
            self._saw_keydown = True
            if key == "esc" and not self._held_modifiers:
                self._finished = True
                return ("cancelled", "")

            if generic_mod is not None:
                self._held_modifiers.setdefault(generic_mod, key)
                mods = self._ordered_generic_modifiers()
                preview = "+".join(mods) + "+…"
                return ("pending", preview)

            # מקש רגיל נלחץ -> סיים מיד עם ה-modifiers המוחזקים
            parts = self._ordered_generic_modifiers() + [key]
            hotkey = "+".join(parts)
            self._finished = True
            return ("captured", hotkey)

        if ev == "up":
            if not self._saw_keydown:
                return ("ignored", "")
            if generic_mod is not None and generic_mod in self._held_modifiers:
                if len(self._held_modifiers) == 1:
                    # מקש modifier בודד (כמו Right Ctrl או Right Alt) -> שמור את הצד הספציפי
                    specific = self._held_modifiers[generic_mod]
                    self._finished = True
                    return ("captured", specific)
                # צירוף של כמה modifiers בלבד (למשל ctrl+alt)
                hotkey = "+".join(self._ordered_generic_modifiers())
                self._finished = True
                return ("captured", hotkey)
            return ("ignored", "")

        return ("ignored", "")
