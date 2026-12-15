"""Tests for startup text, retry feedback ('לא הובן, אמור שנית'), and WhisperMistakeLogger."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

_VOICE_DIR = Path(__file__).resolve().parent.parent.parent / "responsa_voice"
if str(_VOICE_DIR) not in sys.path:
    sys.path.insert(0, str(_VOICE_DIR))

from engine_bridge import EngineResult  # noqa: E402
from mistake_logger import WhisperMistakeLogger  # noqa: E402
from overlay import STATES  # noqa: E402
from voice_pipeline import (  # noqa: E402
    NOT_UNDERSTOOD_MSG,
    STARTUP_LOADING_MSG,
    build_transcript_handler,
)


class _DummyController:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.executed: list[tuple[str, str]] = []

    def execute_command(self, command: str, payload: str = "") -> bool:
        self.executed.append((command, payload))
        return self.ok


class TestStartupAndRetryMessages:
    def test_startup_loading_message(self):
        assert STARTUP_LOADING_MSG == "מכין את כל הדברים..."
        assert STATES["loading"][0] == "מכין את כל הדברים..."
        assert "טוען מודל" not in STATES["loading"][0]

    def test_not_understood_includes_say_again(self):
        assert NOT_UNDERSTOOD_MSG == "לא הובן, אמור שנית"


class TestWhisperMistakeLogger:
    def test_pairs_ununderstood_with_second_command(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        clock_val = [10.0]
        logger = WhisperMistakeLogger(
            log_path=doc,
            max_pair_window_s=120.0,
            clock=lambda: clock_val[0],
            now_fn=lambda: datetime(2026, 12, 15, 9, 45, 0),
        )

        logger.record_ununderstood("תפחי ברקות דף ב")
        clock_val[0] = 14.5
        paired = logger.record_followup(
            "פתח ברכות דף ב",
            command="open",
            payload="ברכות דף ב עמוד א",
            source="engine",
        )

        assert paired == 1
        text = doc.read_text(encoding="utf-8")
        assert "| 2026-12-15 09:45:00 | תפחי ברקות דף ב | פתח ברכות דף ב | open: ברכות דף ב עמוד א | engine | 4.5 |" in text

    def test_multiple_consecutive_failures_pair_with_success(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        clock_val = [100.0]
        logger = WhisperMistakeLogger(log_path=doc, clock=lambda: clock_val[0])

        logger.record_ununderstood("ראשון שגוי")
        clock_val[0] = 103.0
        logger.record_ununderstood("שני שגוי")
        clock_val[0] = 108.0
        paired = logger.record_followup(
            "פתח שבת דף ב",
            command="open",
            payload="שבת דף ב עמוד א",
            source="engine",
        )

        assert paired == 2
        content = doc.read_text(encoding="utf-8")
        assert "ראשון שגוי | פתח שבת דף ב | open: שבת דף ב עמוד א" in content
        assert "שני שגוי | פתח שבת דף ב | open: שבת דף ב עמוד א" in content

    def test_expired_mistake_is_not_paired_with_later_command(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        clock_val = [10.0]
        logger = WhisperMistakeLogger(
            log_path=doc, max_pair_window_s=60.0, clock=lambda: clock_val[0]
        )

        logger.record_ununderstood("פקודה ישנה שלא הובנה")
        clock_val[0] = 200.0
        paired = logger.record_followup("סגור", command="close", source="engine")

        assert paired == 0
        content = doc.read_text(encoding="utf-8")
        assert "פקודה ישנה שלא הובנה | (ללא חזרה)" in content
        assert "סגור" not in content

    def test_sanitizes_markdown_cells_and_flushes_pending(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        logger = WhisperMistakeLogger(log_path=doc)

        logger.record_ununderstood("  ")
        assert logger.flush_pending() == 0
        assert not doc.exists()

        logger.record_ununderstood("שורה ראשונה\nעם | קו")
        assert logger.flush_pending() == 1
        content = doc.read_text(encoding="utf-8")
        assert "שורה ראשונה עם \\| קו | (ללא חזרה)" in content


class TestTranscriptHandlerMistakeIntegration:
    def test_ununderstood_then_retry_logs_pair(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        clock_val = [50.0]
        logger = WhisperMistakeLogger(log_path=doc, clock=lambda: clock_val[0])
        controller = _DummyController(ok=True)
        events: list[tuple[str, dict]] = []

        def fake_engine(text: str) -> EngineResult:
            if text == "פתח ברכות דף ב":
                return EngineResult(
                    command="open",
                    payload="ברכות דף ב עמוד א",
                    source="engine",
                    corrected="ברכות דף ב עמוד א",
                    confidence=1.0,
                    book_ok=True,
                    status="OK",
                    tts_feedback="פותח ברכות דף ב עמוד א",
                )
            return EngineResult(
                command=None,
                payload="",
                source="engine",
                corrected="",
                confidence=0.0,
                book_ok=False,
                status="NEEDS_FALLBACK",
                tts_feedback="",
            )

        handler = build_transcript_handler(
            controller,
            emit_status=lambda s, d: events.append((s, d or {})),
            mistake_logger=logger,
            resolve_engine_fn=fake_engine,
            resolve_fallback_fn=lambda _text: None,
        )

        # 1st utterance: not understood
        fb1 = handler("תפחי ברקות דף ב")
        assert fb1 is None
        assert ("error", {"text": "תפחי ברקות דף ב", "corrected": "לא הובן, אמור שנית"}) in events
        assert controller.executed == []

        # 2nd utterance: understood -> executes and saves pair
        clock_val[0] = 55.2
        fb2 = handler("פתח ברכות דף ב")
        assert fb2 == "פותח ברכות דף ב עמוד א"
        assert controller.executed == [("open", "ברכות דף ב עמוד א")]

        content = doc.read_text(encoding="utf-8")
        assert "תפחי ברקות דף ב" in content
        assert "פתח ברכות דף ב" in content
        assert "open: ברכות דף ב עמוד א" in content
        assert "5.2" in content

    def test_normal_command_does_not_create_mistakes_file(self, tmp_path: Path):
        doc = tmp_path / "whisper_mistakes.md"
        logger = WhisperMistakeLogger(log_path=doc)
        controller = _DummyController(ok=True)

        handler = build_transcript_handler(
            controller,
            mistake_logger=logger,
            resolve_fallback_fn=lambda _text: None,
        )

        fb = handler("סגור")
        assert fb == "סוגר"
        assert controller.executed == [("close", "")]
        assert not doc.exists()
