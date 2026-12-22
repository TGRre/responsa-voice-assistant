# -*- coding: utf-8 -*-
"""
overlay.py — HUD צף (always-on-top) לעוזר הקולי של פרויקט השו"ת.

פס קומפקטי מעל המסך שמראה:
1. מצב המערכת (idle / listening / transcribing / understanding / executing / error)
2. המילים שזוהו (טקסט גולמי מ-Whisper)
3. הפקודה המתוקנת + הספר (אחרי AI/snap)

ה-UI רץ על mainloop של tkinter ב-thread הראשי; ה-pipeline שולח עדכונים
דרך queue (thread-safe). גרירה עם העכבר, Esc או כפתור ✕ לסגירה.

תומך ב-Python 3.11+
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import webbrowser
from typing import Callable, Optional

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    _TK_AVAILABLE = True
except Exception:  # pragma: no cover - סביבה בלי tkinter
    tk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]
    _TK_AVAILABLE = False

# מצב → (תווית בעברית, צבע)
STATES: dict[str, tuple[str, str]] = {
    "loading": ("מכין את כל הדברים...", "#89dceb"),
    "idle": ("ממתין", "#6c7086"),
    "listening": ("מקליט…", "#a6e3a1"),
    "transcribing": ("מתמלל…", "#f9e2af"),
    "understanding": ("מפרש פקודה…", "#cba6f7"),
    "executing": ("מבצע…", "#89b4fa"),
    "error": ("שגיאה", "#f38ba8"),
}

_COMMAND_HE: dict[str, str] = {
    "open": "פתח",
    "find": "מצא",
    "next": "הבא",
    "enter": "אישור",
    "up": "למעלה",
    "down": "למטה",
    "forward": "קדימה",
    "backward": "אחורה",
    "close": "סגור",
    "close_all": "סגור הכל",
}

_BG = "#1e1e2e"
_SURFACE = "#313244"
_RAW_COLOR = "#a6adc8"
_CORRECTED_COLOR = "#cdd6f4"
_ACCENT = "#89b4fa"
_FONT = "Segoe UI"
_WIDTH = 360
_PAD = 12

_CORNER_LABELS: dict[str, str] = {
    "top-right": "ימין למעלה",
    "top-left": "שמאל למעלה",
    "bottom-right": "ימין למטה",
    "bottom-left": "שמאל למטה",
}
_CORNER_BY_LABEL: dict[str, str] = {v: k for k, v in _CORNER_LABELS.items()}

_PROVIDER_LABELS: dict[str, str] = {
    "groq": "Groq (חינמי / מהיר)",
    "openai": "OpenAI",
    "custom": "שרת תואם OpenAI (מותאם אישית)",
    "disabled": "מושבת (אופליין בלבד)",
}
_PROVIDER_BY_LABEL: dict[str, str] = {v: k for k, v in _PROVIDER_LABELS.items()}


class OverlayHUD:
    """
    חלון צף עליון. queue מקבל (state, data) — ראה STATES וערכי data:
    text (raw), command, payload, corrected (מחרוזת מוכנה לשורה 3).
    """

    def __init__(
        self,
        q: "queue.Queue[tuple[str, dict]]",
        *,
        corner: str = "top-right",
        on_close: Optional[Callable[[], None]] = None,
        on_settings_saved: Optional[Callable[[object], None]] = None,
        on_capture_state: Optional[Callable[[bool], None]] = None,
        hotkey_hint: str = "",
    ):
        if not _TK_AVAILABLE:
            raise RuntimeError("tkinter לא זמין")
        self._q = q
        self._corner = corner
        self._on_close = on_close
        self._on_settings_saved = on_settings_saved
        self._on_capture_state = on_capture_state
        self._hotkey_hint = hotkey_hint
        self._root: Optional["tk.Tk"] = None
        self._status_label: Optional["tk.Label"] = None
        self._hint_label: Optional["tk.Label"] = None
        self._raw_label: Optional["tk.Label"] = None
        self._fixed_label: Optional["tk.Label"] = None
        self._header: Optional["tk.Frame"] = None
        self._update_btn: Optional["tk.Label"] = None
        self._available_update = None
        self._settings_win: Optional["tk.Toplevel"] = None
        self._update_win: Optional["tk.Toplevel"] = None

    # --- בנייה ---

    def _build(self) -> None:
        root = tk.Tk()
        self._root = root
        root.title('עוזר קולי לפרויקט השו"ת')
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.93)
        except Exception:
            pass
        root.configure(bg=_BG)

        frame = tk.Frame(root, bg=_BG, padx=_PAD, pady=8)
        frame.pack(fill="both", expand=True)

        # שורת כותרת: סטטוס + כפתורי הגדרות וסגירה
        header = tk.Frame(frame, bg=_BG)
        header.pack(fill="x")
        self._header = header
        self._status_label = tk.Label(
            header, text="ממתין", fg=STATES["idle"][1], bg=_BG,
            font=(_FONT, 10, "bold"), anchor="e",
        )
        self._status_label.pack(side="right")

        close_btn = tk.Label(
            header, text="✕", fg="#6c7086", bg=_BG,
            font=(_FONT, 9), cursor="hand2", padx=6,
        )
        close_btn.pack(side="left")
        close_btn.bind("<Button-1>", lambda e: self._close())

        settings_btn = tk.Label(
            header, text="⚙", fg="#a6adc8", bg=_BG,
            font=(_FONT, 10), cursor="hand2", padx=4,
        )
        settings_btn.pack(side="left")
        settings_btn.bind("<Button-1>", lambda e: self._open_settings())

        self._update_btn = tk.Label(
            header, text="⬆ עדכון", fg="#a6e3a1", bg=_SURFACE,
            font=(_FONT, 8, "bold"), cursor="hand2", padx=6, pady=1,
        )
        self._update_btn.bind("<Button-1>", lambda e: self._open_update_from_badge())

        hint_text = f"PTT: {self._hotkey_hint.upper()}" if self._hotkey_hint else ""
        self._hint_label = tk.Label(
            header, text=hint_text, fg="#6c7086", bg=_BG,
            font=(_FONT, 8), padx=6,
        )
        self._hint_label.pack(side="left")

        self._raw_label = tk.Label(
            frame, text="", fg=_RAW_COLOR, bg=_BG, font=(_FONT, 10),
            anchor="e", justify="right", wraplength=_WIDTH - 2 * _PAD,
        )
        self._raw_label.pack(fill="x", pady=(6, 2))

        self._fixed_label = tk.Label(
            frame, text="", fg=_CORRECTED_COLOR, bg=_BG,
            font=(_FONT, 11, "bold"), anchor="e", justify="right",
            wraplength=_WIDTH - 2 * _PAD,
        )
        self._fixed_label.pack(fill="x", pady=(0, 4))

        # גרירה מכל מקום על החלון (חוץ מכפתורי הפעולה)
        for widget in (root, frame, header, self._status_label, self._hint_label,
                       self._raw_label, self._fixed_label):
            widget.bind("<Button-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
        root.bind("<Escape>", lambda e: self._close())

        self._place()
        root.after(100, self._tick)
        root.after(4000, self._check_updates_silently)

    def _place(self) -> None:
        assert self._root is not None
        self._root.update_idletasks()
        h = self._root.winfo_reqheight()
        margin = 20
        sw = self._root.winfo_screenwidth()
        sh = self._root.winfo_screenheight()
        x = sw - _WIDTH - margin if "right" in self._corner else margin
        y = margin if "top" in self._corner else sh - h - margin
        # רוחב קבוע — החלון לא "צומח" עם הטקסט ונופל מהצד
        self._root.geometry(f"{_WIDTH}x{h}")
        self._root.update_idletasks()
        x, y = self._clamp(x, y)
        self._root.geometry(f"+{x}+{y}")

    # --- שמירה על המסך ---

    def _screen_bounds(self) -> tuple[int, int, int, int]:
        """(x, y, w, h) של שטח התצוגה הווירטואלי — כל המסכים במערכת."""
        assert self._root is not None
        vx = self._root.winfo_vrootx()
        vy = self._root.winfo_vrooty()
        vw = self._root.winfo_vrootwidth()
        vh = self._root.winfo_vrootheight()
        if vw <= 0 or vh <= 0:
            vx, vy = 0, 0
            vw = self._root.winfo_screenwidth()
            vh = self._root.winfo_screenheight()
        return vx, vy, vw, vh

    def _clamp(self, x: int, y: int) -> tuple[int, int]:
        """מגביל את המיקום כך שהחלון כולו יישאר בתוך המסך (לא נופל מהצדדים)."""
        assert self._root is not None
        w = self._root.winfo_width()
        h = self._root.winfo_height()
        if w <= 1:
            w = _WIDTH
        if h <= 1:
            h = self._root.winfo_reqheight()
        vx, vy, vw, vh = self._screen_bounds()
        margin = 2
        lo_x, hi_x = vx + margin, vx + vw - w - margin
        lo_y, hi_y = vy + margin, vy + vh - h - margin
        x = lo_x if hi_x < lo_x else min(max(x, lo_x), hi_x)
        y = lo_y if hi_y < lo_y else min(max(y, lo_y), hi_y)
        return int(x), int(y)

    def _keep_visible(self) -> None:
        """מחזיר את החלון למסך אם יצא ממנו (שינוי רזולוציה/גרירה)."""
        assert self._root is not None
        x, y = self._clamp(self._root.winfo_x(), self._root.winfo_y())
        if (x, y) != (self._root.winfo_x(), self._root.winfo_y()):
            self._root.geometry(f"+{x}+{y}")

    # --- גרירה ---

    def _drag_start(self, event) -> None:
        assert self._root is not None
        self._root._drag_x = event.x  # type: ignore[attr-defined]
        self._root._drag_y = event.y  # type: ignore[attr-defined]

    def _drag_move(self, event) -> None:
        assert self._root is not None
        x = self._root.winfo_x() + event.x - self._root._drag_x  # type: ignore[attr-defined]
        y = self._root.winfo_y() + event.y - self._root._drag_y  # type: ignore[attr-defined]
        x, y = self._clamp(x, y)
        self._root.geometry(f"+{x}+{y}")

    # --- עדכונים ---

    def _tick(self) -> None:
        if self._root is None:
            return
        self._keep_visible()
        while True:
            try:
                state, data = self._q.get_nowait()
            except queue.Empty:
                break
            self._apply(state, data)
        self._root.after(100, self._tick)

    def _apply(self, state: str, data: dict) -> None:
        label, color = STATES.get(state, ("…", "#6c7086"))
        if self._status_label is not None:
            self._status_label.config(text=label, fg=color)

        if self._raw_label is not None and "text" in data:
            self._raw_label.config(text=data.get("text") or "")

        if self._fixed_label is not None:
            corrected = data.get("corrected")
            if not corrected and data.get("command"):
                cmd_he = _COMMAND_HE.get(data["command"], data["command"])
                payload = data.get("payload") or ""
                corrected = f"{cmd_he} | {payload}" if payload else cmd_he
            if corrected is not None:
                self._fixed_label.config(text=corrected)

        # התאמת גובה החלון לתוכן תוך שמירה על רוחב קבוע
        if self._root is not None:
            self._root.update_idletasks()
            req_h = max(84, self._root.winfo_reqheight())
            x = self._root.winfo_x()
            y = self._root.winfo_y()
            self._root.geometry(f"{_WIDTH}x{req_h}")
            x, y = self._clamp(x, y)
            self._root.geometry(f"+{x}+{y}")

    # --- חלון הגדרות ---

    def _open_settings(self) -> None:
        if self._root is None:
            return
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.lift()
            self._settings_win.focus_force()
            return

        from app_settings import (
            APP_DISPLAY_NAME,
            APP_VERSION,
            PROVIDER_PRESETS,
            UserSettings,
            apply_settings,
            detect_responsa_exe,
            load_settings,
            save_settings,
        )

        cur = load_settings()
        win = tk.Toplevel(self._root)
        self._settings_win = win
        win.title(f"הגדרות — {APP_DISPLAY_NAME} v{APP_VERSION}")
        win.configure(bg=_BG)
        win.resizable(False, False)
        win.attributes("-topmost", True)

        container = tk.Frame(win, bg=_BG, padx=16, pady=14)
        container.pack(fill="both", expand=True)

        def _lbl(parent, text: str, *, bold: bool = False, fg: str = _CORRECTED_COLOR) -> "tk.Label":
            return tk.Label(
                parent, text=text, bg=_BG, fg=fg,
                font=(_FONT, 10, "bold" if bold else "normal"),
                anchor="e", justify="right",
            )

        _lbl(container, "הגדרות כלליות", bold=True, fg=_ACCENT).pack(fill="x", pady=(0, 6))

        # מקש PTT (בחירה מרשימה או קליטה בלחיצה על המקש הרצוי)
        from hotkey_capture import HotkeyCaptureSession, validate_hotkey

        row_ptt = tk.Frame(container, bg=_BG)
        row_ptt.pack(fill="x", pady=4)
        _lbl(row_ptt, ":מקש דיבור (PTT)").pack(side="right", padx=(8, 0))
        ptt_presets = ["space", "ctrl+alt+v", "f9", "alt+v", "right ctrl", "caps lock"]
        if cur.ptt_hotkey and cur.ptt_hotkey not in ptt_presets:
            ptt_presets.insert(0, cur.ptt_hotkey)
        ptt_var = tk.StringVar(value=cur.ptt_hotkey)
        ptt_combo = ttk.Combobox(
            row_ptt, textvariable=ptt_var, width=18,
            values=tuple(ptt_presets),
        )
        ptt_combo.pack(side="left")

        capture_state: dict[str, object] = {
            "active": False,
            "hook": None,
            "session": None,
            "timer_id": None,
        }
        ptt_hint_var = tk.StringVar(value="")
        ptt_hint_lbl = tk.Label(
            container, textvariable=ptt_hint_var, bg=_BG, fg=_RAW_COLOR,
            font=(_FONT, 8), anchor="e", justify="right",
        )

        def _notify_capture(active: bool) -> None:
            if self._on_capture_state is not None:
                try:
                    self._on_capture_state(active)
                except Exception:
                    pass

        def _stop_capture(*, status_text: Optional[str] = None, status_color: str = _RAW_COLOR) -> None:
            timer_id = capture_state.get("timer_id")
            if timer_id is not None and win.winfo_exists():
                try:
                    win.after_cancel(timer_id)  # type: ignore[arg-type]
                except Exception:
                    pass
            capture_state["timer_id"] = None

            hook = capture_state.get("hook")
            if hook is not None:
                try:
                    import keyboard
                    keyboard.unhook(hook)
                except Exception:
                    pass
            capture_state["hook"] = None
            capture_state["session"] = None

            was_active = bool(capture_state.get("active"))
            capture_state["active"] = False
            if was_active:
                _notify_capture(False)

            if win.winfo_exists():
                tap_btn.config(text="הקש מקש…", bg=_SURFACE, fg=_ACCENT)
                if status_text is not None:
                    ptt_hint_var.set(status_text)
                    ptt_hint_lbl.config(fg=status_color)
                    if status_text and not ptt_hint_lbl.winfo_ismapped():
                        ptt_hint_lbl.pack(fill="x", after=row_ptt, pady=(0, 2))
                    elif not status_text and ptt_hint_lbl.winfo_ismapped():
                        ptt_hint_lbl.pack_forget()

        def _start_capture() -> None:
            if capture_state.get("active"):
                _stop_capture(status_text="קליטת מקש בוטלה.", status_color=_RAW_COLOR)
                return

            try:
                import keyboard
            except Exception as exc:
                messagebox.showerror(
                    "שגיאה", f"לא ניתן להפעיל קליטת מקש:\n{exc}", parent=win
                )
                return

            session = HotkeyCaptureSession()
            capture_state["active"] = True
            capture_state["session"] = session
            _notify_capture(True)

            tap_btn.config(text="מקשיב…", bg="#a6e3a1", fg="#11111b")
            ptt_hint_var.set("הקש על המקש או צירוף המקשים הרצוי (Esc לביטול)…")
            ptt_hint_lbl.config(fg="#a6e3a1")
            if not ptt_hint_lbl.winfo_ismapped():
                ptt_hint_lbl.pack(fill="x", after=row_ptt, pady=(0, 2))

            def _on_key_event(ev) -> bool:
                if not capture_state.get("active"):
                    return True
                status, value = session.handle_event(
                    getattr(ev, "event_type", ""),
                    getattr(ev, "name", "") or "",
                    scan_code=getattr(ev, "scan_code", None),
                    is_keypad=bool(getattr(ev, "is_keypad", False)),
                )
                if status == "pending":
                    if win.winfo_exists():
                        win.after(0, lambda v=value: ptt_hint_var.set(f"מקליט מקש: {v.upper()} (Esc לביטול)"))
                elif status == "captured":
                    def _apply_captured(hk: str = value) -> None:
                        ok, norm_or_err = validate_hotkey(hk)
                        if not ok:
                            _stop_capture(status_text=norm_or_err, status_color="#f38ba8")
                            return
                        ptt_var.set(norm_or_err)
                        vals = list(ptt_combo["values"])
                        if norm_or_err not in vals:
                            vals.insert(0, norm_or_err)
                            ptt_combo["values"] = tuple(vals)
                        _stop_capture(
                            status_text=f"נקלט מקש: {norm_or_err.upper()} — לחץ 'שמור' להחלה",
                            status_color="#a6e3a1",
                        )

                    if win.winfo_exists():
                        win.after(0, _apply_captured)
                    else:
                        _stop_capture()
                elif status == "cancelled":
                    if win.winfo_exists():
                        win.after(0, lambda: _stop_capture(status_text="קליטת מקש בוטלה.", status_color=_RAW_COLOR))
                    else:
                        _stop_capture()
                return False  # אל תעביר את הלחיצה לחלונות אחרים בזמן הקליטה

            try:
                hook = keyboard.hook(_on_key_event, suppress=True)
                capture_state["hook"] = hook
            except Exception as exc:
                _stop_capture(status_text=f"שגיאה בקליטת מקש: {exc}", status_color="#f38ba8")
                return

            # מנגנון בטיחות: ביטול אוטומטי אחרי 15 שניות אם לא נלחץ כלום
            capture_state["timer_id"] = win.after(
                15000,
                lambda: _stop_capture(
                    status_text="פג זמן ההמתנה לקליטת מקש.", status_color=_RAW_COLOR
                ) if capture_state.get("active") else None,
            )

        tap_btn = tk.Button(
            row_ptt, text="הקש מקש…", command=_start_capture,
            bg=_SURFACE, fg=_ACCENT, relief="flat", padx=8, pady=2,
            font=(_FONT, 9, "bold"), cursor="hand2",
        )
        tap_btn.pack(side="left", padx=(6, 0))

        def _close_settings() -> None:
            _stop_capture()
            if win.winfo_exists():
                win.destroy()

        win.protocol("WM_DELETE_WINDOW", _close_settings)

        # מיקום HUD
        row_corner = tk.Frame(container, bg=_BG)
        row_corner.pack(fill="x", pady=4)
        _lbl(row_corner, ":מיקום חלון צף").pack(side="right", padx=(8, 0))
        corner_var = tk.StringVar(value=_CORNER_LABELS.get(cur.hud_corner, _CORNER_LABELS["top-right"]))
        corner_combo = ttk.Combobox(
            row_corner, textvariable=corner_var, width=22, state="readonly",
            values=tuple(_CORNER_LABELS.values()),
        )
        corner_combo.pack(side="left")

        # משוב קולי TTS
        tts_var = tk.BooleanVar(value=cur.tts_enabled)
        tts_chk = tk.Checkbutton(
            container, text="הפעל משוב קולי בעברית (TTS)", variable=tts_var,
            bg=_BG, fg=_CORRECTED_COLOR, selectcolor=_SURFACE,
            activebackground=_BG, activeforeground=_CORRECTED_COLOR,
            font=(_FONT, 10), anchor="e",
        )
        tts_chk.pack(fill="x", pady=(6, 4))

        # נתיב פרויקט השו"ת
        _lbl(container, ':נתיב לתוכנת פרויקט השו"ת (RESPONSA.exe)').pack(fill="x", pady=(6, 2))
        row_exe = tk.Frame(container, bg=_BG)
        row_exe.pack(fill="x", pady=2)
        exe_var = tk.StringVar(value=cur.responsa_exe_path)
        exe_entry = tk.Entry(
            row_exe, textvariable=exe_var, width=38, bg=_SURFACE, fg=_CORRECTED_COLOR,
            insertbackground=_CORRECTED_COLOR, relief="flat", font=(_FONT, 9),
        )
        exe_entry.pack(side="left", fill="x", expand=True, ipady=4)

        def _browse_exe() -> None:
            chosen = filedialog.askopenfilename(
                parent=win,
                title="בחר RESPONSA.exe",
                filetypes=[("Executable", "*.exe"), ("All files", "*.*")],
            )
            if chosen:
                exe_var.set(chosen)

        def _auto_exe() -> None:
            exe_var.set(detect_responsa_exe())

        tk.Button(
            row_exe, text="עיון…", command=_browse_exe,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=8, font=(_FONT, 9),
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            row_exe, text="זיהוי", command=_auto_exe,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=8, font=(_FONT, 9),
        ).pack(side="right", padx=(6, 0))

        # מפריד
        tk.Frame(container, bg=_SURFACE, height=1).pack(fill="x", pady=12)

        _lbl(container, "סוכן AI חלופי (אופציונלי)", bold=True, fg=_ACCENT).pack(fill="x")
        _lbl(
            container,
            "המנוע הראשי פועל 100% אופליין ללא מפתח API. מפתח נדרש רק לתיקון פקודות משובשות במיוחד.",
            fg=_RAW_COLOR,
        ).pack(fill="x", pady=(2, 8))

        # ספק AI
        row_prov = tk.Frame(container, bg=_BG)
        row_prov.pack(fill="x", pady=4)
        _lbl(row_prov, ":ספק AI").pack(side="right", padx=(8, 0))
        prov_var = tk.StringVar(value=_PROVIDER_LABELS.get(cur.ai_provider, _PROVIDER_LABELS["groq"]))
        prov_combo = ttk.Combobox(
            row_prov, textvariable=prov_var, width=28, state="readonly",
            values=tuple(_PROVIDER_LABELS.values()),
        )
        prov_combo.pack(side="left")

        # API Key
        _lbl(container, ":מפתח API (נשמר מקומית בלבד ב-%APPDATA%)").pack(fill="x", pady=(6, 2))
        row_key = tk.Frame(container, bg=_BG)
        row_key.pack(fill="x", pady=2)
        key_var = tk.StringVar(value=cur.openai_api_key)
        key_entry = tk.Entry(
            row_key, textvariable=key_var, show="•", width=40,
            bg=_SURFACE, fg=_CORRECTED_COLOR, insertbackground=_CORRECTED_COLOR,
            relief="flat", font=(_FONT, 9),
        )
        key_entry.pack(side="left", fill="x", expand=True, ipady=4)
        showing = {"v": False}

        def _toggle_key() -> None:
            showing["v"] = not showing["v"]
            key_entry.config(show="" if showing["v"] else "•")
            show_btn.config(text="הסתר" if showing["v"] else "הצג")

        show_btn = tk.Button(
            row_key, text="הצג", command=_toggle_key,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=8, font=(_FONT, 9),
        )
        show_btn.pack(side="right", padx=(6, 0))

        # Base URL + Model
        row_url = tk.Frame(container, bg=_BG)
        row_url.pack(fill="x", pady=4)
        _lbl(row_url, ":Base URL").pack(side="right", padx=(8, 0))
        url_var = tk.StringVar(value=cur.openai_base_url)
        url_entry = tk.Entry(
            row_url, textvariable=url_var, width=36, bg=_SURFACE, fg=_CORRECTED_COLOR,
            insertbackground=_CORRECTED_COLOR, relief="flat", font=(_FONT, 9),
        )
        url_entry.pack(side="left", ipady=3)

        row_model = tk.Frame(container, bg=_BG)
        row_model.pack(fill="x", pady=4)
        _lbl(row_model, ":מודל").pack(side="right", padx=(8, 0))
        model_var = tk.StringVar(value=cur.openai_model)
        model_entry = tk.Entry(
            row_model, textvariable=model_var, width=36, bg=_SURFACE, fg=_CORRECTED_COLOR,
            insertbackground=_CORRECTED_COLOR, relief="flat", font=(_FONT, 9),
        )
        model_entry.pack(side="left", ipady=3)

        def _on_provider_change(_event=None) -> None:
            code = _PROVIDER_BY_LABEL.get(prov_var.get(), "groq")
            preset_url, preset_model = PROVIDER_PRESETS.get(code, ("", ""))
            if code in ("groq", "openai", "disabled"):
                url_var.set(preset_url)
                model_var.set(preset_model)

        prov_combo.bind("<<ComboboxSelected>>", _on_provider_change)

        # מפריד — עדכונים
        tk.Frame(container, bg=_SURFACE, height=1).pack(fill="x", pady=12)
        row_upd = tk.Frame(container, bg=_BG)
        row_upd.pack(fill="x", pady=2)
        _lbl(row_upd, f"גרסה מותקנת: v{APP_VERSION}", fg=_RAW_COLOR).pack(side="right")

        upd_status_var = tk.StringVar(value="")
        upd_status_lbl = _lbl(container, "", fg=_RAW_COLOR)
        upd_status_lbl.config(textvariable=upd_status_var)

        def _manual_check_update() -> None:
            upd_btn.config(state="disabled", text="בודק…")
            upd_status_var.set("בודק עדכונים מול GitHub…")
            upd_status_lbl.pack(fill="x", pady=(4, 0))

            def _worker() -> None:
                from updater import UpdateError, check_for_update
                try:
                    info = check_for_update()
                except UpdateError as exc:
                    err_msg = str(exc)
                    if win.winfo_exists():
                        win.after(0, lambda: (
                            upd_btn.config(state="normal", text="בדוק עדכונים"),
                            upd_status_var.set(err_msg),
                        ))
                    return

                def _done() -> None:
                    if win.winfo_exists():
                        upd_btn.config(state="normal", text="בדוק עדכונים")
                    if info is None:
                        if win.winfo_exists():
                            upd_status_var.set(f"האפליקציה מעודכנת (v{APP_VERSION}).")
                    else:
                        if win.winfo_exists():
                            upd_status_var.set(f"נמצאה גרסה חדשה: v{info.version}")
                        self._show_update_badge(info)
                        self._show_update_dialog(info)

                if self._root is not None:
                    self._root.after(0, _done)

            threading.Thread(target=_worker, daemon=True).start()

        upd_btn = tk.Button(
            row_upd, text="בדוק עדכונים", command=_manual_check_update,
            bg=_SURFACE, fg=_ACCENT, relief="flat", padx=10, pady=3,
            font=(_FONT, 9, "bold"), cursor="hand2",
        )
        upd_btn.pack(side="left")

        def _open_mistakes_log() -> None:
            from mistake_logger import WhisperMistakeLogger

            try:
                doc_path = WhisperMistakeLogger().ensure_document()
                if hasattr(os, "startfile"):
                    os.startfile(str(doc_path))
                else:
                    webbrowser.open(doc_path.as_uri())
            except Exception as exc:
                messagebox.showerror(
                    "שגיאה",
                    f"לא ניתן לפתוח את יומן שגיאות הזיהוי:\n{exc}",
                    parent=win,
                )

        tk.Button(
            row_upd, text="יומן שגיאות זיהוי", command=_open_mistakes_log,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=10, pady=3,
            font=(_FONT, 9), cursor="hand2",
        ).pack(side="left", padx=(6, 0))

        # כפתורי שמירה / ביטול
        btns = tk.Frame(container, bg=_BG)
        btns.pack(fill="x", pady=(14, 0))

        def _save() -> None:
            _stop_capture()
            new_hotkey = ptt_var.get().strip() or "space"
            ok_hk, hk_result = validate_hotkey(new_hotkey)
            if not ok_hk:
                messagebox.showerror("מקש קיצור לא תקין", hk_result, parent=win)
                return
            new_hotkey = hk_result
            new_corner = _CORNER_BY_LABEL.get(corner_var.get(), "top-right")
            new_prov = _PROVIDER_BY_LABEL.get(prov_var.get(), "groq")
            updated = UserSettings(
                responsa_exe_path=exe_var.get().strip() or detect_responsa_exe(),
                ptt_hotkey=new_hotkey,
                hud_corner=new_corner,
                tts_enabled=bool(tts_var.get()),
                ai_provider=new_prov,
                openai_api_key=key_var.get().strip(),
                openai_base_url=url_var.get().strip(),
                openai_model=model_var.get().strip(),
            )
            try:
                save_settings(updated)
                apply_settings(updated, explicit_save=True)
            except Exception as e:
                messagebox.showerror("שגיאה", f"לא ניתן לשמור הגדרות:\n{e}", parent=win)
                return

            self._corner = updated.hud_corner
            self._hotkey_hint = updated.ptt_hotkey
            if self._hint_label is not None:
                self._hint_label.config(text=f"PTT: {updated.ptt_hotkey.upper()}")
            self._place()

            if self._on_settings_saved is not None:
                try:
                    self._on_settings_saved(updated)
                except Exception as e:
                    messagebox.showwarning("אזהרה", f"ההגדרות נשמרו, אך עדכון חי נכשל:\n{e}", parent=win)

            _close_settings()

        tk.Button(
            btns, text="שמור", command=_save,
            bg=_ACCENT, fg="#11111b", relief="flat", padx=18, pady=5,
            font=(_FONT, 10, "bold"), cursor="hand2",
        ).pack(side="right")
        tk.Button(
            btns, text="ביטול", command=_close_settings,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=14, pady=5,
            font=(_FONT, 10), cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        ww = win.winfo_reqwidth()
        wh = win.winfo_reqheight()
        win.geometry(f"+{(sw - ww) // 2}+{(sh - wh) // 2}")
        win.focus_force()

    # --- עדכונים אוטומטיים (GitHub Releases) ---

    def _check_updates_silently(self) -> None:
        """בדיקת עדכונים שקטה ברקע בהפעלה — לא מציגה שגיאה אם אין אינטרנט."""
        def _worker() -> None:
            try:
                from updater import check_for_update
                info = check_for_update()
                if info is not None and self._root is not None:
                    self._root.after(0, lambda: self._show_update_badge(info))
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _show_update_badge(self, info) -> None:
        self._available_update = info
        if self._update_btn is not None and not self._update_btn.winfo_ismapped():
            self._update_btn.config(text=f"⬆ v{info.version}")
            self._update_btn.pack(side="left", padx=(4, 2))

    def _open_update_from_badge(self) -> None:
        if self._available_update is not None:
            self._show_update_dialog(self._available_update)

    def _show_update_dialog(self, info) -> None:
        if self._root is None:
            return
        if self._update_win is not None and self._update_win.winfo_exists():
            self._update_win.lift()
            self._update_win.focus_force()
            return

        from app_settings import APP_DISPLAY_NAME, APP_VERSION
        from updater import UpdateError, download_installer, launch_installer

        win = tk.Toplevel(self._root)
        self._update_win = win
        win.title(f"עדכון זמין — {APP_DISPLAY_NAME}")
        win.configure(bg=_BG)
        win.resizable(False, False)
        win.attributes("-topmost", True)

        container = tk.Frame(win, bg=_BG, padx=18, pady=14)
        container.pack(fill="both", expand=True)

        tk.Label(
            container,
            text=f"גרסה חדשה זמינה: v{info.version}",
            bg=_BG, fg="#a6e3a1", font=(_FONT, 12, "bold"),
            anchor="e", justify="right",
        ).pack(fill="x")
        tk.Label(
            container,
            text=f"הגרסה המותקנת כעת: v{APP_VERSION}  •  ההגדרות ומודל השפה יישמרו.",
            bg=_BG, fg=_RAW_COLOR, font=(_FONT, 9),
            anchor="e", justify="right",
        ).pack(fill="x", pady=(2, 10))

        notes_text = info.notes or "שיפורים ותיקוני באגים."
        notes_box = tk.Text(
            container, height=7, width=48, bg=_SURFACE, fg=_CORRECTED_COLOR,
            relief="flat", font=(_FONT, 9), wrap="word", padx=8, pady=6,
        )
        notes_box.insert("1.0", notes_text)
        notes_box.config(state="disabled")
        notes_box.pack(fill="x", pady=(0, 10))

        progress_var = tk.DoubleVar(value=0.0)
        progress_bar = ttk.Progressbar(
            container, variable=progress_var, maximum=100.0, length=340, mode="determinate"
        )
        status_var = tk.StringVar(value="")
        status_lbl = tk.Label(
            container, textvariable=status_var, bg=_BG, fg=_RAW_COLOR,
            font=(_FONT, 9), anchor="e", justify="right",
        )

        cancel_dl = threading.Event()

        def _on_cancel() -> None:
            cancel_dl.set()
            if win.winfo_exists():
                win.destroy()

        win.protocol("WM_DELETE_WINDOW", _on_cancel)

        btns = tk.Frame(container, bg=_BG)
        btns.pack(fill="x", pady=(8, 0))

        def _start_update() -> None:
            if not info.installer_url:
                webbrowser.open(info.release_url)
                win.destroy()
                return

            update_btn.config(state="disabled", text="מוריד…")
            progress_bar.pack(fill="x", pady=(0, 4))
            status_lbl.pack(fill="x", pady=(0, 6))
            status_var.set("מתחיל הורדה…")

            def _on_progress(done: int, total: int) -> None:
                if not win.winfo_exists():
                    return
                if total > 0:
                    pct = min(100.0, done * 100.0 / total)
                    mb_done = done / (1024 * 1024)
                    mb_total = total / (1024 * 1024)
                    win.after(0, lambda p=pct, d=mb_done, t=mb_total: (
                        progress_var.set(p),
                        status_var.set(f"מוריד עדכון… {p:.0f}% ({d:.1f} / {t:.1f} MB)"),
                    ))
                else:
                    mb_done = done / (1024 * 1024)
                    win.after(0, lambda d=mb_done: status_var.set(f"מוריד עדכון… {d:.1f} MB"))

            def _worker() -> None:
                try:
                    inst_path = download_installer(
                        info, on_progress=_on_progress, cancel_event=cancel_dl
                    )
                except UpdateError as exc:
                    msg = str(exc)
                    if win.winfo_exists():
                        win.after(0, lambda: (
                            update_btn.config(state="normal", text="נסה שוב"),
                            status_var.set(msg),
                        ))
                    return

                def _install() -> None:
                    if win.winfo_exists():
                        status_var.set("מפעיל מתקין — האפליקציה תופעל מחדש אוטומטית…")
                    try:
                        launch_installer(inst_path, silent=True)
                    except Exception as exc:
                        if win.winfo_exists():
                            messagebox.showerror("שגיאה", f"לא ניתן להפעיל את המתקין:\n{exc}", parent=win)
                            update_btn.config(state="normal", text="הורד ועדכן עכשיו")
                        return
                    self._close()

                if self._root is not None:
                    self._root.after(0, _install)

            threading.Thread(target=_worker, daemon=True).start()

        btn_label = "הורד ועדכן עכשיו" if info.installer_url else "פתח דף הורדה"
        update_btn = tk.Button(
            btns, text=btn_label, command=_start_update,
            bg="#a6e3a1", fg="#11111b", relief="flat", padx=16, pady=5,
            font=(_FONT, 10, "bold"), cursor="hand2",
        )
        update_btn.pack(side="right")

        tk.Button(
            btns, text="אחר כך", command=_on_cancel,
            bg=_SURFACE, fg=_CORRECTED_COLOR, relief="flat", padx=14, pady=5,
            font=(_FONT, 10), cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        win.update_idletasks()
        sw = win.winfo_screenwidth()
        sh = win.winfo_screenheight()
        ww = win.winfo_reqwidth()
        wh = win.winfo_reqheight()
        win.geometry(f"+{(sw - ww) // 2}+{(sh - wh) // 2}")
        win.focus_force()

    # --- חיים ---

    def run(self) -> None:
        """בונה את החלון ומריץ mainloop (חוסם עד סגירה)."""
        self._build()
        assert self._root is not None
        try:
            self._root.mainloop()
        finally:
            self._root = None

    def stop(self) -> None:
        if self._root is not None:
            try:
                self._root.quit()
                self._root.destroy()
            except Exception:
                pass
            self._root = None

    def _close(self) -> None:
        self.stop()
        if self._on_close is not None:
            self._on_close()


# ============================================================
# CLI — הדגמה עצמאית
# ============================================================

def _demo() -> int:
    import threading
    import time

    q: "queue.Queue[tuple[str, dict]]" = queue.Queue()
    hud = OverlayHUD(q)

    samples = [
        ("listening", {}),
        ("transcribing", {"text": "תפחי ברכות אלף"}),
        ("understanding", {"text": "תפחי ברכות אלף"}),
        ("executing", {"text": "תפחי ברכות אלף",
                       "command": "open", "payload": "ברכות א"}),
        ("idle", {"text": "תפחי ברכות אלף",
                  "command": "open", "payload": "ברכות א"}),
        ("error", {"text": "…", "corrected": "הפעולה נכשלה"}),
    ]

    def feed() -> None:
        for state, data in samples:
            q.put((state, dict(data)))
            time.sleep(1.5)

    threading.Thread(target=feed, daemon=True).start()
    hud.run()
    return 0


def main() -> int:
    import argparse

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="HUD צף של העוזר הקולי")
    parser.add_argument("--demo", action="store_true", help="הדגמת מצבים")
    args = parser.parse_args()

    if args.demo:
        if not _TK_AVAILABLE:
            print("[HUD] tkinter לא זמין")
            return 1
        return _demo()

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
