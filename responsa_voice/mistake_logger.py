# -*- coding: utf-8 -*-
"""
mistake_logger.py — תיעוד פקודות שלא הובנו ("לא הובן, אמור שנית") יחד עם הפקודה השנייה.

מטרה:
כאשר Whisper מתמלל פקודה בצורה משובשת והמערכת אומרת "לא הובן, אמור שנית",
המשתמש חוזר על הפקודה. מודול זה שומר את צמד הפקודות (הפקודה שלא הובנה +
הפקודה השנייה שנאמרה מיד אחריה, יחד עם הפקודה שזוהתה בפועל) לתוך מסמך Markdown
קריא ב-%APPDATA%\\ResponsaVoice\\whisper_mistakes.md כדי שניתן יהיה לנתח את
הטעויות ולשפר את Whisper ואת מנוע הזיהוי בעתיד.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from app_settings import get_mistakes_log_path

_DOC_HEADER = """# יומן פקודות שלא הובנו (Whisper Mistakes Log)

מסמך זה מתעד פקודות קוליות שלא הובנו ("לא הובן, אמור שנית") יחד עם הפקודה השנייה שנאמרה מיד אחריהן, כדי ללמוד ולשפר את זיהוי הדיבור (Whisper) ואת מנוע הפקודות בעתיד.

| תאריך ושעה | פקודה שלא הובנה (Whisper) | פקודה שנייה גולמית (Whisper) | פקודה שזוהתה בפועל | מקור זיהוי | הפרש (שניות) |
|---|---|---|---|---|---|
"""


def _sanitize_cell(value: str) -> str:
    """מנקה ערך לתא בטבלת Markdown (מניעת שבירת עמודות או שורות)."""
    cleaned = str(value or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    cleaned = cleaned.replace("|", "\\|").strip()
    return cleaned if cleaned else "—"


def _format_resolved(command: str, payload: str, status: str) -> str:
    cmd = (command or "").strip()
    pay = (payload or "").strip()
    st = (status or "").strip()
    if cmd:
        return f"{cmd}: {pay}" if pay else cmd
    if st and st != "OK":
        return f"שגיאה ({st}): {pay}" if pay else f"שגיאה ({st})"
    return "—"


@dataclass
class _PendingMistake:
    raw_text: str
    monotonic_ts: float
    wall_time: datetime


class WhisperMistakeLogger:
    """
    עוקב אחר פקודות שלא הובנו ומצמיד להן את הפקודה השנייה שנאמרה מיד אחריהן.

    - פקודות כושלות רצופות נאגרות (עד max_pending) ומוצמדות לפקודה המובנת הבאה
      כל עוד היא נאמרה בתוך חלון הזמן (max_pair_window_s).
    - פקודות שפג תוקפן (או בעת סגירת האפליקציה ללא חזרה) נשמרות גם הן עם ציון
      "(ללא חזרה)" כדי שלא תאבד אף טעות, ומבלי להצמיד בטעות פקודה לא קשורה מאוחר יותר.
    """

    def __init__(
        self,
        log_path: Optional[Path] = None,
        *,
        max_pair_window_s: float = 120.0,
        max_pending: int = 5,
        clock: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], datetime] = datetime.now,
    ):
        self._path = Path(log_path) if log_path is not None else get_mistakes_log_path()
        self._max_pair_window_s = float(max_pair_window_s)
        self._max_pending = max(1, int(max_pending))
        self._clock = clock
        self._now_fn = now_fn
        self._lock = threading.Lock()
        self._pending: list[_PendingMistake] = []

    @property
    def path(self) -> Path:
        return self._path

    def ensure_document(self) -> Path:
        """מוודא שקובץ ה-Markdown קיים עם כותרת וטבלה."""
        with self._lock:
            self._ensure_document_unlocked()
        return self._path

    def _ensure_document_unlocked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists() or self._path.stat().st_size == 0:
            self._path.write_text(_DOC_HEADER, encoding="utf-8")

    def _append_rows_unlocked(self, rows: list[str]) -> None:
        if not rows:
            return
        try:
            self._ensure_document_unlocked()
            with self._path.open("a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(row + "\n")
        except OSError as exc:
            print(f"[WARN] לא ניתן לכתוב ליומן שגיאות זיהוי ({self._path}): {exc}")

    @staticmethod
    def _build_row(
        item: _PendingMistake,
        *,
        second_raw: str,
        resolved: str,
        source: str,
        delta_s: Optional[float],
    ) -> str:
        ts_str = item.wall_time.strftime("%Y-%m-%d %H:%M:%S")
        delta_str = f"{delta_s:.1f}" if delta_s is not None else "—"
        return (
            f"| {_sanitize_cell(ts_str)} "
            f"| {_sanitize_cell(item.raw_text)} "
            f"| {_sanitize_cell(second_raw)} "
            f"| {_sanitize_cell(resolved)} "
            f"| {_sanitize_cell(source)} "
            f"| {_sanitize_cell(delta_str)} |"
        )

    def _pop_expired_rows_unlocked(self, now_mono: float) -> list[str]:
        rows: list[str] = []
        still_active: list[_PendingMistake] = []
        for item in self._pending:
            if (now_mono - item.monotonic_ts) > self._max_pair_window_s:
                rows.append(
                    self._build_row(
                        item,
                        second_raw="(ללא חזרה)",
                        resolved="—",
                        source="—",
                        delta_s=None,
                    )
                )
            else:
                still_active.append(item)
        self._pending = still_active
        return rows

    def record_ununderstood(self, raw_text: str) -> None:
        """רושם פקודה שלא הובנה בהמתנה לפקודה השנייה."""
        cleaned = (raw_text or "").strip()
        if not cleaned:
            return

        with self._lock:
            now_mono = self._clock()
            expired_rows = self._pop_expired_rows_unlocked(now_mono)
            self._pending.append(
                _PendingMistake(
                    raw_text=cleaned,
                    monotonic_ts=now_mono,
                    wall_time=self._now_fn(),
                )
            )
            overflow_rows: list[str] = []
            while len(self._pending) > self._max_pending:
                oldest = self._pending.pop(0)
                overflow_rows.append(
                    self._build_row(
                        oldest,
                        second_raw="(ללא חזרה)",
                        resolved="—",
                        source="—",
                        delta_s=None,
                    )
                )
            self._append_rows_unlocked(expired_rows + overflow_rows)

    def record_followup(
        self,
        raw_text: str,
        *,
        command: str = "",
        payload: str = "",
        source: str = "",
        status: str = "OK",
    ) -> int:
        """
        מצמיד פקודה שנייה שנאמרה אחרי 'לא הובן, אמור שנית' ושומר למסמך.

        Returns:
            מספר הרשומות שהוצמדו לפקודה השנייה.
        """
        with self._lock:
            if not self._pending:
                return 0

            now_mono = self._clock()
            expired_rows = self._pop_expired_rows_unlocked(now_mono)
            resolved_str = _format_resolved(command, payload, status)
            paired_rows: list[str] = []
            for item in self._pending:
                delta_s = max(0.0, now_mono - item.monotonic_ts)
                paired_rows.append(
                    self._build_row(
                        item,
                        second_raw=(raw_text or "").strip(),
                        resolved=resolved_str,
                        source=(source or "").strip() or "—",
                        delta_s=delta_s,
                    )
                )
            self._pending.clear()
            self._append_rows_unlocked(expired_rows + paired_rows)
            return len(paired_rows)

    def flush_pending(self) -> int:
        """כותב את כל הפקודות שעדיין ממתינות (למשל בעת סגירת האפליקציה)."""
        with self._lock:
            if not self._pending:
                return 0
            rows = [
                self._build_row(
                    item,
                    second_raw="(ללא חזרה)",
                    resolved="—",
                    source="—",
                    delta_s=None,
                )
                for item in self._pending
            ]
            count = len(rows)
            self._pending.clear()
            self._append_rows_unlocked(rows)
            return count


def _selftest() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        doc = Path(tmp) / "whisper_mistakes.md"
        t = [100.0]
        logger = WhisperMistakeLogger(
            log_path=doc,
            max_pair_window_s=60.0,
            clock=lambda: t[0],
        )

        # 1. Empty text should be ignored
        logger.record_ununderstood("   ")
        assert logger.record_followup("פתח ברכות דף ב", command="open", payload="ברכות דף ב עמוד א") == 0
        assert not doc.exists()

        # 2. Misunderstood -> understood pair
        logger.record_ununderstood("תפחי ברקות | דף ב\n")
        t[0] = 105.5
        paired = logger.record_followup(
            "פתח ברכות דף ב",
            command="open",
            payload="ברכות דף ב עמוד א",
            source="engine",
        )
        assert paired == 1

        # 3. Multiple consecutive failures -> eventual success
        t[0] = 200.0
        logger.record_ununderstood("חולין כף ג")
        t[0] = 204.0
        logger.record_ununderstood("חולין גף ג")
        t[0] = 209.0
        paired2 = logger.record_followup(
            "פתח חולין דף ג",
            command="open",
            payload="חולין דף ג עמוד א",
            source="engine",
        )
        assert paired2 == 2

        # 4. Expired mistake should NOT pair with much-later unrelated command
        t[0] = 300.0
        logger.record_ununderstood("ג'יבריש ישן")
        t[0] = 500.0
        paired3 = logger.record_followup("סגור", command="close", source="engine")
        assert paired3 == 0

        # 5. Shutdown flush
        t[0] = 600.0
        logger.record_ununderstood("פקודה אחרונה לפני סגירה")
        flushed = logger.flush_pending()
        assert flushed == 1

        content = doc.read_text(encoding="utf-8")
        assert "תפחי ברקות \\| דף ב" in content
        assert "פתח ברכות דף ב" in content
        assert "open: ברכות דף ב עמוד א" in content
        assert "חולין כף ג" in content
        assert "חולין גף ג" in content
        assert "ג'יבריש ישן | (ללא חזרה)" in content
        assert "פקודה אחרונה לפני סגירה | (ללא חזרה)" in content

    print("[SELFTEST OK] mistake_logger")
    return 0


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    p = WhisperMistakeLogger().ensure_document()
    print(f"Mistakes log: {p}")
