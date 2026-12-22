# -*- coding: utf-8 -*-
"""
app_main.py — נקודת הכניסה הראשית של אפליקציית Windows (ResponsaVoice.exe).

מפעילה את העוזר הקולי במצב HUD צף, טוענת הגדרות מ-%APPDATA%\\ResponsaVoice,
ומונעת הפעלה כפולה במקביל.
"""

from __future__ import annotations

import ctypes
import sys

from app_settings import (
    APP_DISPLAY_NAME,
    APP_NAME,
    APP_VERSION,
    apply_settings,
    load_settings,
    setup_app_logging,
)


def _acquire_single_instance_mutex():
    """מחזיר handle של Mutex אם זו ההרצה היחידה, אחרת None."""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, f"Global\\{APP_NAME}_SingleInstance_v1")
        if not handle:
            return None
        ERROR_ALREADY_EXISTS = 183
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return handle
    except Exception:
        return True  # fallback אם אינו על Windows


def _set_app_user_model_id() -> None:
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            f"{APP_NAME}.Desktop.{APP_VERSION}"
        )
    except Exception:
        pass


def _run_self_check() -> int:
    """בדיקה מהירה ללא GUI — מאמתת שהאריזה (PyInstaller) מכילה את כל הנתונים והמודולים."""
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    from book_catalog import BOOKS
    from engine_bridge import (
        clear_all_contexts,
        get_whisper_prompt,
        resolve_with_engine,
    )
    from hotkey_capture import HotkeyCaptureSession
    from screen_reader import parse_screen_context

    settings = load_settings()
    apply_settings(settings)

    clear_all_contexts()
    res = resolve_with_engine("פתח מסכת ברכות דף ב עמוד א", use_screen=False)
    assert res.status == "OK" and res.command == "open" and res.payload, f"Engine failed: {res}"
    for parshan_phrase, expected_payload in (
        ("רש\"י", "רשי ברכות דף ב עמוד א"),
        ("תוספות", "תוספות ברכות דף ב עמוד א"),
        ("פתח ריטב\"א", "ריטבא ברכות דף ב עמוד א"),
    ):
        pr = resolve_with_engine(parshan_phrase, use_screen=False)
        assert pr.status == "OK" and pr.command == "open" and pr.payload == expected_payload, (
            f"Contextual Gemara parshan failed for {parshan_phrase!r}: {pr}"
        )

    res_tanakh = resolve_with_engine("פתח יהושע פרק ד", use_screen=False)
    assert res_tanakh.status == "OK" and res_tanakh.payload == "יהושע פרק ד", f"Tanakh failed: {res_tanakh}"
    for parshan_phrase, expected_payload in (
        ("פתח רש\"י", "רשי יהושע פרק ד"),
        ("מצודת דוד", "מצודת דוד יהושע פרק ד"),
        ("רד\"ק", "רדק יהושע פרק ד"),
    ):
        pr = resolve_with_engine(parshan_phrase, use_screen=False)
        assert pr.status == "OK" and pr.command == "open" and pr.payload == expected_payload, (
            f"Contextual Tanakh parshan failed for {parshan_phrase!r}: {pr}"
        )
    clear_all_contexts()

    # אימות קליטת מקש PTT וקורא מסך
    cap = HotkeyCaptureSession()
    assert cap.handle_event("down", "f9") == ("captured", "f9")
    from engine_bridge import _get_matcher
    assert parse_screen_context("תלמוד בבלי מסכת יבמות דף יב עמוד ב", _get_matcher()) is not None
    assert parse_screen_context("ספר יהושע פרק ד", _get_matcher()) is not None

    for phrase, expected_cmd in (
        ("קדימה", "forward"),
        ("אחורה", "backward"),
        ("סגור הכל", "close_all"),
        ("סגור", "close"),
        ("מצא שלום", "find"),
    ):
        r = resolve_with_engine(phrase, use_screen=False)
        assert r.status == "OK" and r.command == expected_cmd, f"Failed for {phrase!r}: {r}"
    prompt = get_whisper_prompt()
    assert prompt, "Empty whisper prompt"
    assert len(BOOKS) > 100, f"Book catalog too small: {len(BOOKS)}"

    # אימות ייבוא תלויות קריטיות של קול ושמע + עדכונים
    import faster_whisper  # noqa: F401
    import hotkey_capture  # noqa: F401
    import keyboard  # noqa: F401
    import mistake_logger  # noqa: F401
    import pyperclip  # noqa: F401
    import rapidfuzz  # noqa: F401
    import screen_reader  # noqa: F401
    import sounddevice  # noqa: F401
    import updater  # noqa: F401
    import webrtcvad  # noqa: F401

    print(
        f"[SELF-CHECK OK] {APP_NAME} v{APP_VERSION} | "
        f"books={len(BOOKS)} | sample={res.payload}"
    )
    return 0


def main() -> int:
    if "--self-check" in sys.argv:
        return _run_self_check()

    setup_app_logging()
    _set_app_user_model_id()

    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        try:
            import tkinter as tk
            from tkinter import messagebox

            r = tk.Tk()
            r.withdraw()
            messagebox.showinfo(
                APP_DISPLAY_NAME,
                f"{APP_DISPLAY_NAME} כבר פועל ברקע.",
            )
            r.destroy()
        except Exception:
            pass
        return 0

    # העברת ארגומנט --execute ל-voice_pipeline.main()
    sys.argv = [sys.argv[0], "--execute"]
    from voice_pipeline import main as pipeline_main

    return pipeline_main()


if __name__ == "__main__":
    sys.exit(main())
