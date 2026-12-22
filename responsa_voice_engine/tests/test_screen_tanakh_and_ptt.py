"""Tests for PTT tap-to-bind capture, Tanakh short parshanim, and Responsa screen reader."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_VOICE_DIR = Path(__file__).resolve().parent.parent.parent / "responsa_voice"
if str(_VOICE_DIR) not in sys.path:
    sys.path.insert(0, str(_VOICE_DIR))

from engine_bridge import (  # noqa: E402
    GemaraContext,
    TanakhContext,
    _get_matcher,
    clear_all_contexts,
    resolve_with_engine,
    set_screen_context_provider,
)
from hotkey_capture import (  # noqa: E402
    HotkeyCaptureSession,
    normalize_captured_key,
    validate_hotkey,
)
from screen_reader import parse_screen_context  # noqa: E402
from voice_pipeline import VoicePipeline  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_contexts():
    clear_all_contexts()
    set_screen_context_provider(lambda: None)
    yield
    clear_all_contexts()
    set_screen_context_provider(None)


# ---------------------------------------------------------------------------
# 1. PTT Tap-to-Bind Capture
# ---------------------------------------------------------------------------


class TestHotkeyCapture:
    def test_single_key_capture(self):
        for key in ("f9", "space", "caps lock", "insert", "tab"):
            s = HotkeyCaptureSession()
            status, val = s.handle_event("down", key)
            assert (status, val) == ("captured", key)
            assert s.finished

    def test_combo_capture_with_canonical_modifier_order(self):
        s = HotkeyCaptureSession()
        assert s.handle_event("down", "left alt") == ("pending", "alt+…")
        assert s.handle_event("down", "left ctrl") == ("pending", "ctrl+alt+…")
        assert s.handle_event("down", "v") == ("captured", "ctrl+alt+v")
        # Subsequent events after capture are ignored
        assert s.handle_event("up", "v") == ("ignored", "")

    def test_modifier_only_tap_preserves_side(self):
        s = HotkeyCaptureSession()
        assert s.handle_event("down", "right ctrl") == ("pending", "ctrl+…")
        assert s.handle_event("up", "right ctrl") == ("captured", "right ctrl")

        s2 = HotkeyCaptureSession()
        assert s2.handle_event("down", "right alt") == ("pending", "alt+…")
        assert s2.handle_event("up", "right alt") == ("captured", "right alt")

    def test_esc_alone_cancels_capture(self):
        s = HotkeyCaptureSession()
        assert s.handle_event("down", "esc") == ("cancelled", "")
        assert s.finished

    def test_stray_keyup_before_keydown_is_ignored(self):
        s = HotkeyCaptureSession()
        assert s.handle_event("up", "space") == ("ignored", "")
        assert not s.finished
        assert s.handle_event("down", "f8") == ("captured", "f8")

    def test_hebrew_layout_scan_code_maps_to_english_letter(self):
        # Scan code 47 is physical 'V' key (which produces 'ה' in Hebrew layout)
        mapped = normalize_captured_key("ה", scan_code=47, is_keypad=False)
        assert mapped == "v"

        s = HotkeyCaptureSession()
        s.handle_event("down", "left ctrl")
        s.handle_event("down", "left alt")
        assert s.handle_event("down", "ה", scan_code=47) == ("captured", "ctrl+alt+v")

    def test_validate_hotkey(self):
        ok, norm = validate_hotkey("ctrl+alt+v")
        assert ok and norm == "ctrl+alt+v"
        ok2, _ = validate_hotkey("right ctrl")
        assert ok2
        ok_bad, _ = validate_hotkey("")
        assert not ok_bad

    def test_pipeline_pauses_hotkey_during_capture(self):
        pipeline = VoicePipeline(on_transcript=lambda _t: None)
        pipeline.set_hotkey_paused(True)
        pipeline._on_hotkey()
        assert not pipeline._record_event.is_set()
        pipeline.set_hotkey_paused(False)
        pipeline._on_hotkey()
        assert pipeline._record_event.is_set()


# ---------------------------------------------------------------------------
# 2. Short מפרשים on תנ"ך (Voice Memory Context)
# ---------------------------------------------------------------------------


class TestTanakhContextualParshanim:
    def test_neviim_short_parshanim_yehoshua(self):
        r0 = resolve_with_engine("פתח יהושע פרק ד")
        assert r0.status == "OK" and r0.payload == "יהושע פרק ד"

        cases = [
            ("פתח רש\"י", "רשי יהושע פרק ד"),
            ("רש\"י", "רשי יהושע פרק ד"),
            ("מצודת דוד", "מצודת דוד יהושע פרק ד"),
            ("מצודת ציון", "מצודת ציון יהושע פרק ד"),
            ("רד\"ק", "רדק יהושע פרק ד"),
            ("מלבי\"ם", "מלבים יהושע פרק ד"),
            ("רלב\"ג", "רלבג יהושע פרק ד"),
            ("אברבנאל", "אברבנאל יהושע פרק ד"),
            ("תרגום", "תרגום יונתן יהושע פרק ד"),
            ("רש\"י פסוק ג", "רשי יהושע פרק ד פסוק ג"),
            ("רד\"ק פרק ה", "רדק יהושע פרק ה"),
        ]
        for spoken, expected in cases:
            r = resolve_with_engine(spoken)
            assert r.status == "OK" and r.command == "open", f"Failed for {spoken!r}: {r}"
            assert r.payload == expected, f"Expected {expected!r} for {spoken!r}, got {r.payload!r}"

    def test_torah_short_parshanim_bereshit(self):
        r0 = resolve_with_engine("פתח בראשית פרק א פסוק א")
        assert r0.status == "OK" and r0.payload == "בראשית פרק א פסוק א"

        cases = [
            ("רש\"י", "רשי בראשית פרק א פסוק א"),
            ("רמב\"ן", "רמבן בראשית פרק א פסוק א"),
            ("אבן עזרא", "אבן עזרא בראשית פרק א פסוק א"),
            ("ספורנו", "ספורנו בראשית פרק א פסוק א"),
            ("אור החיים", "אור החיים בראשית פרק א פסוק א"),
            ("רשב\"ם", "רשבם בראשית פרק א פסוק א"),
            ("כלי יקר", "כלי יקר בראשית פרק א פסוק א"),
            ("בעל הטורים", "בעל הטורים בראשית פרק א פסוק א"),
            ("העמק דבר", "העמק דבר בראשית פרק א פסוק א"),
            ("אונקלוס", "תרגום אונקלוס בראשית פרק א פסוק א"),
            ("תרגום", "תרגום אונקלוס בראשית פרק א פסוק א"),
            ("שפתי חכמים", "שפתי חכמים בראשית פרק א פסוק א"),
            ("חומש", "בראשית פרק א פסוק א"),
        ]
        for spoken, expected in cases:
            r = resolve_with_engine(spoken)
            assert r.status == "OK" and r.command == "open", f"Failed for {spoken!r}: {r}"
            assert r.payload == expected, f"Expected {expected!r} for {spoken!r}, got {r.payload!r}"

    def test_parasha_short_parshanim(self):
        r0 = resolve_with_engine("פתח פרשת נח")
        assert r0.status == "OK" and r0.payload == "פרשת נח"

        r1 = resolve_with_engine("פתח רש\"י")
        assert r1.status == "OK" and r1.payload == "רשי פרשת נח"

        r2 = resolve_with_engine("אור החיים")
        assert r2.status == "OK" and r2.payload == "אור החיים פרשת נח"

    def test_tanakh_division_validation_blocks_invalid_commentary(self):
        resolve_with_engine("פתח יהושע פרק ד")
        r_bad = resolve_with_engine("אור החיים")
        assert r_bad.command is None
        assert r_bad.status == "INVALID_COMBINATION"
        assert "אור החיים" in r_bad.tts_feedback and "יהושע" in r_bad.tts_feedback

        resolve_with_engine("פתח בראשית פרק א")
        r_bad2 = resolve_with_engine("מצודת דוד")
        assert r_bad2.command is None
        assert r_bad2.status == "INVALID_COMBINATION"
        assert "מצודת דוד" in r_bad2.tts_feedback and "בראשית" in r_bad2.tts_feedback

    def test_base_word_does_not_falsely_trigger_without_context(self):
        r = resolve_with_engine("תורה")
        assert r.command is None
        assert r.status == "NEEDS_FALLBACK"

    def test_most_recent_context_wins_for_shared_parshan(self):
        resolve_with_engine("פתח יבמות דף יב עמוד ב")
        r1 = resolve_with_engine("פתח רש\"י")
        assert r1.payload == "רשי יבמות דף יב עמוד ב"

        resolve_with_engine("פתח יהושע פרק ד")
        r2 = resolve_with_engine("פתח רש\"י")
        assert r2.payload == "רשי יהושע פרק ד"

        resolve_with_engine("פתח ברכות דף ב עמוד א")
        r3 = resolve_with_engine("פתח רש\"י")
        assert r3.payload == "רשי ברכות דף ב עמוד א"


# ---------------------------------------------------------------------------
# 3. Screen Reader Title Parsing + Live Screen Context Integration
# ---------------------------------------------------------------------------


class TestScreenReaderParsing:
    @pytest.mark.parametrize(
        ("title", "expected_tractate", "expected_daf", "expected_amud"),
        [
            ("תלמוד בבלי מסכת יבמות דף יב עמוד ב", "יבמות", 12, "ב"),
            ('תלמוד בבלי - מסכת יבמות דף י"ב ע"ב', "יבמות", 12, "ב"),
            ('מסכת יבמות דף י"ב עמוד ב\'', "יבמות", 12, "ב"),
            ("יבמות יב:", "יבמות", 12, "ב"),
            ("יבמות יב.", "יבמות", 12, "א"),
            ('רש"י מסכת יבמות דף יב עמוד ב', "יבמות", 12, "ב"),
            ('תוספות על הש"ס - ברכות דף ב ע"א', "ברכות", 2, "א"),
            ('חידושי הריטב"א מסכת שבת דף כא עמוד ב', "שבת", 21, "ב"),
            ('תלמוד בבלי מסכת בבא מציעא דף ל"ה ע"א', "בבא מציעא", 35, "א"),
            ("תלמוד בבלי מסכת מגילה דף ד עמוד ב", "מגילה", 4, "ב"),
        ],
    )
    def test_parses_gemara_titles(self, title, expected_tractate, expected_daf, expected_amud):
        ctx = parse_screen_context(title, _get_matcher(), source="mdi_title")
        assert isinstance(ctx, GemaraContext), f"Expected GemaraContext for {title!r}, got {ctx}"
        assert ctx.tractate_name == expected_tractate
        assert ctx.daf == expected_daf
        assert ctx.amud == expected_amud

    @pytest.mark.parametrize(
        ("title", "expected_book", "expected_perek", "expected_pasuk"),
        [
            ("יהושע פרק ד", "יהושע", 4, None),
            ('תנ"ך - ספר יהושע פרק ד', "יהושע", 4, None),
            ('נביאים ראשונים - ספר יהושע פרק ד\'', "יהושע", 4, None),
            ('רש"י על הנ"ך - יהושע פרק ד', "יהושע", 4, None),
            ("מצודת דוד - יהושע פרק ד פסוק ה", "יהושע", 4, 5),
            ("תורה נביאים וכתובים - בראשית פרק א פסוק א", "בראשית", 1, 1),
            ("בראשית פרק ו (פרשת נח)", "בראשית", 6, None),
            ('רש"י על התורה - שמות פרק כ פסוק ב', "שמות", 20, 2),
            ("שמואל א פרק י", "שמואל א", 10, None),
            ('מגילת אסתר פרק ד', "אסתר", 4, None),
        ],
    )
    def test_parses_tanakh_titles(self, title, expected_book, expected_perek, expected_pasuk):
        ctx = parse_screen_context(title, _get_matcher(), source="mdi_title")
        assert isinstance(ctx, TanakhContext), f"Expected TanakhContext for {title!r}, got {ctx}"
        assert ctx.book_name == expected_book
        assert ctx.perek == expected_perek
        assert ctx.pasuk == expected_pasuk

    def test_parses_parasha_title(self):
        ctx = parse_screen_context("חומש בראשית פרשת נח", _get_matcher(), source="mdi_title")
        assert isinstance(ctx, TanakhContext)
        assert ctx.parasha_name == "נח"
        assert ctx.book_name == "בראשית"

    @pytest.mark.parametrize(
        "non_matching_title",
        [
            'פרוייקט השו"ת  :  גירסה 33  - שולחן עבודה בסיסי',
            'רמב"ם הלכות שבת פרק ד',
            'שולחן ערוך אורח חיים סימן של"א',
            "חיפוש בניסוח חופשי",
            "תוצאות חיפוש",
            "",
        ],
    )
    def test_ignores_unrelated_and_halacha_titles(self, non_matching_title):
        ctx = parse_screen_context(non_matching_title, _get_matcher(), source="mdi_title")
        assert ctx is None, f"Should not parse {non_matching_title!r}, got {ctx}"


class TestLiveScreenOverridesVoiceMemory:
    def test_user_exact_examples_switch_dynamically_by_screen(self):
        # Even with empty voice memory, screen context alone drives "פתח רשי"
        active_screen = [
            parse_screen_context("תלמוד בבלי מסכת יבמות דף יב עמוד ב", _get_matcher(), source="mdi_title")
        ]
        set_screen_context_provider(lambda: active_screen[0])

        r1 = resolve_with_engine("פתח רשי")
        assert r1.status == "OK"
        assert r1.command == "open"
        assert r1.payload == "רשי יבמות דף יב עמוד ב"
        assert r1.source == "engine_screen"

        # User clicks over to Yehoshua perek 4 on screen (without voice!)
        active_screen[0] = parse_screen_context("ספר יהושע פרק ד", _get_matcher(), source="mdi_title")

        r2 = resolve_with_engine("פתח רשי")
        assert r2.status == "OK"
        assert r2.command == "open"
        assert r2.payload == "רשי יהושע פרק ד"
        assert r2.source == "engine_screen"

        # User asks for Metzudat David on Yehoshua
        r3 = resolve_with_engine("פתח מצודת דוד")
        assert r3.status == "OK"
        assert r3.payload == "מצודת דוד יהושע פרק ד"

        # User clicks back to Yevamot 12b (even while on Rashi window!) and asks for Tosafot
        active_screen[0] = parse_screen_context('רש"י מסכת יבמות דף יב עמוד ב', _get_matcher(), source="mdi_title")

        r4 = resolve_with_engine("פתח תוספות")
        assert r4.status == "OK"
        assert r4.payload == "תוספות יבמות דף יב עמוד ב"

    def test_screen_blocks_cross_domain_commentary(self):
        set_screen_context_provider(
            lambda: parse_screen_context("ספר יהושע פרק ד", _get_matcher(), source="mdi_title")
        )
        r = resolve_with_engine("תוספות")
        assert r.command is None
        assert r.status == "INVALID_COMBINATION"
        assert "תוספות" in r.tts_feedback and "יהושע" in r.tts_feedback

        set_screen_context_provider(
            lambda: parse_screen_context("תלמוד בבלי מסכת יבמות דף יב עמוד ב", _get_matcher(), source="mdi_title")
        )
        r2 = resolve_with_engine("מצודת דוד")
        assert r2.command is None
        assert r2.status == "INVALID_COMBINATION"
        assert "מצודת דוד" in r2.tts_feedback and "יבמות" in r2.tts_feedback
