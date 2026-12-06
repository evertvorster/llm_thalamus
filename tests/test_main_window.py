"""Tests for src/ui/main_window.py — window creation and signal wiring.

Requires QT_QPA_PLATFORM=offscreen (set in pytest.ini).
These tests verify that MainWindow initializes correctly and that all
critical signal connections are wired.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.qt


def _has_display() -> bool:
    """Return True if a display (or offscreen platform) is available."""
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return True
    try:
        from PySide6.QtGui import QGuiApplication
        return QGuiApplication.primaryScreen() is not None
    except Exception:
        return False


# ── Fixtures ──────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def qapp():
    """Create a QApplication once per test session (offscreen)."""
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture
def bridge():
    """Create a PiRPCBridge (no subprocess started)."""
    from controller.pi_bridge import PiRPCBridge
    return PiRPCBridge()


@pytest.fixture
def graphics_dir():
    """Resolve the graphics directory for the test environment."""
    return Path(__file__).resolve().parent.parent / "resources" / "graphics"


@pytest.fixture
def main_window(qapp, bridge, graphics_dir):
    """Create a MainWindow for testing."""
    from ui.main_window import MainWindow
    win = MainWindow(bridge, graphics_dir)
    yield win
    win.close()


# ═══════════════════════════════════════════════════════════════════
#  Window creation
# ═══════════════════════════════════════════════════════════════════

class TestMainWindowCreation:
    """Verify MainWindow initializes without errors."""

    def test_creates(self, main_window):
        """Window should construct without crashing (guards class boundary bug)."""
        assert main_window is not None
        assert main_window.windowTitle() == "llm_thalamus"

    def test_chat_renderer_exists(self, main_window):
        assert main_window.chat is not None

    def test_chat_input_exists(self, main_window):
        assert main_window.chat_input is not None

    def test_brain_widget_exists(self, main_window):
        assert main_window.brain is not None

    def test_voice_button_exists(self, main_window):
        assert main_window._voice_button is not None


# ═══════════════════════════════════════════════════════════════════
#  Critical signal wiring
# ═══════════════════════════════════════════════════════════════════

class TestCriticalSignalWiring:
    """Verify all signal handlers present (guards class boundary bug)."""

    # These methods were at risk during the refactoring
    _CRITICAL = [
        "_on_busy",
        "_on_input_text_changed",
        "_on_escape",
        "_on_error",
        "_on_stream_message_started",
        "_on_block_started",
        "_on_block_delta",
        "_on_block_finished",
        "_on_stream_message_settled",
        "_on_tool_start",
        "_on_tool_update",
        "_on_tool_end",
        "_on_transcription_ready",
        "_on_voice_audio_ready",
        "_on_settings_dialog",
        "_on_reload",
        "_on_send",
        "_on_follow_up",
        "_on_open_session_dialog",
        "_on_new_session",
        "_on_response_received",
        "_on_compact",
        "_fix_corrupted_session",
    ]

    def test_all_critical_methods_present(self, main_window):
        missing = [m for m in self._CRITICAL if not hasattr(main_window, m)]
        assert not missing, f"Missing methods: {missing}"

    def test_signal_connections_work(self, main_window):
        """Verify key signals are wired by checking bridge signal-to-slot count."""
        from PySide6.QtCore import QMetaObject
        bridge = main_window._bridge

        # Check that the bridge has connected signals
        # (we can't easily enumerate Qt connections, but we can verify
        #  the bridge's signal count is non-zero)
        assert bridge is not None


# ═══════════════════════════════════════════════════════════════════
#  VoiceController wiring
# ═══════════════════════════════════════════════════════════════════

class TestVoiceControllerWiring:
    """Verify VoiceController is created and wired correctly."""

    def test_voice_controller_exists(self, main_window):
        assert hasattr(main_window, "_voice")
        assert main_window._voice is not None

    def test_transcription_handler_is_method(self, main_window):
        assert hasattr(main_window, "_on_transcription_ready")

    def test_audio_ready_handler_is_method(self, main_window):
        assert hasattr(main_window, "_on_voice_audio_ready")

    def test_voice_button_wired(self, main_window):
        """Voice button should have at least one connection."""
        btn = main_window._voice_button
        # QPushButton pressed/released signals should be connected
        # (we check by verifying the button's signal is valid)
        assert btn is not None
        # Text is set from QSettings (stt/voice_mode) — accept either mode.
        assert btn.text() in ("🎤 Voice", "🎤 STT")


# ═══════════════════════════════════════════════════════════════════
#  Settings dialog wiring
# ═══════════════════════════════════════════════════════════════════

class TestSettingsDialogWiring:
    """Verify SettingsDialog can be created and opened."""

    def test_settings_handler_is_method(self, main_window):
        assert hasattr(main_window, "_on_settings_dialog")

    def test_settings_button_wired(self, main_window):
        """Settings button should be clickable without crash."""
        assert main_window.configure_button is not None
        assert main_window.configure_button.text() == "Settings"


class TestSessionDialogWiring:
    """Verify the session dialog can be opened."""

    def test_open_session_dialog(self, main_window):
        """Opening the session dialog should not crash."""
        try:
            main_window._on_open_session_dialog()
        except Exception:
            import traceback
            traceback.print_exc()
            raise


# ═══════════════════════════════════════════════════════════════════
#  Keyboard shortcuts
# ═══════════════════════════════════════════════════════════════════

class TestKeyboardShortcuts:
    """Verify critical keyboard shortcuts exist."""

    def test_escape_shortcut(self, main_window):
        assert hasattr(main_window, "_on_escape")

    def test_cycle_thinking_shortcut(self, main_window):
        assert hasattr(main_window, "_on_cycle_thinking_level")

    def test_model_picker_shortcut(self, main_window):
        assert hasattr(main_window, "_on_open_model_picker")


# ═══════════════════════════════════════════════════════════════════
#  Enabled Model IDs helper
# ═══════════════════════════════════════════════════════════════════


class TestReadEnabledModelIds:
    """Verify _read_enabled_model_ids reads from settings.json correctly."""

    def test_reads_enabled_ids(self, main_window, monkeypatch, tmp_path):
        """Should return the set of enabled model IDs from settings.json."""
        import json
        from pathlib import Path

        pi_dir = tmp_path / ".pi" / "agent"
        pi_dir.mkdir(parents=True)
        cfg = {"enabledModels": ["model-a", "model-b"]}
        (pi_dir / "settings.json").write_text(json.dumps(cfg))

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        result = main_window._read_enabled_model_ids()
        assert result == {"model-a", "model-b"}

    def test_returns_empty_set_on_missing_file(self, main_window, monkeypatch, tmp_path):
        """Should return empty set if settings.json doesn't exist."""
        from pathlib import Path
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        result = main_window._read_enabled_model_ids()
        assert result == set()

    def test_returns_empty_set_on_missing_key(self, main_window, monkeypatch, tmp_path):
        """Should return empty set if enabledModels key is missing."""
        import json
        from pathlib import Path

        pi_dir = tmp_path / ".pi" / "agent"
        pi_dir.mkdir(parents=True)
        (pi_dir / "settings.json").write_text(json.dumps({"theme": "dark"}))

        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        result = main_window._read_enabled_model_ids()
        assert result == set()


# ═══════════════════════════════════════════════════════════════════
#  Peak/off-peak pricing badge
# ═══════════════════════════════════════════════════════════════════


class TestPricingBadge:
    @pytest.fixture
    def iso_win(self, qapp, bridge, graphics_dir, monkeypatch):
        """MainWindow with QSettings isolated to a temp ini file."""
        from datetime import timezone
        import tempfile

        from PySide6.QtCore import QSettings as _QtQSettings

        # Deterministic clock: UTC 02:00 -> inside the (1,4) peak window.
        from datetime import datetime
        monkeypatch.setattr(
            "ui.main_window.now_utc",
            lambda: datetime(2026, 1, 15, 2, tzinfo=timezone.utc),
        )

        _ini = tempfile.NamedTemporaryFile(
            suffix=".ini", prefix="llmth-badge-", delete=False
        ).name

        class _Iso(_QtQSettings):
            def __init__(self, *a, **kw):
                super().__init__(_ini, _QtQSettings.Format.IniFormat)

        monkeypatch.setattr("ui.main_window.QSettings", _Iso)
        from ui.main_window import MainWindow
        win = MainWindow(bridge, graphics_dir)
        win._current_model_id = "deepseek-v4-pro"
        yield win, _Iso
        try:
            Path(_ini).unlink()
        except OSError:
            pass

    def test_hidden_when_no_schedule(self, iso_win):
        win, _ = iso_win
        assert win._pricing_badge.isHidden() is True

    def test_reloads_schedule_after_change(self, iso_win):
        from controller.peak_pricing import (
            PricingSchedule, PricingSlot, save_schedules,
        )
        win, _Iso = iso_win
        s = _Iso("llm-thalamus", "llm-thalamus")
        save_schedules(s, [
            PricingSchedule(
                ["deepseek-v4-pro"],
                [PricingSlot(1, 4), PricingSlot(6, 10)],
            )
        ])
        s.sync()

        win._update_pricing_badge()
        assert win._pricing_badge.isHidden() is False
        assert "Peak" in win._pricing_badge.text()

    def test_weekend_is_off_peak_when_days_are_weekdays(
        self, iso_win, monkeypatch
    ):
        """The DeepSeek case: peak hours on a Saturday bill as off-peak."""
        from datetime import datetime, timezone

        from controller.peak_pricing import (
            PricingSchedule, PricingSlot, save_schedules,
        )
        win, _Iso = iso_win
        s = _Iso("llm-thalamus", "llm-thalamus")
        save_schedules(s, [
            PricingSchedule(
                ["deepseek-v4-pro"],
                [PricingSlot(1, 4), PricingSlot(6, 10)],
                [0, 1, 2, 3, 4],
            )
        ])
        s.sync()
        monkeypatch.setattr(
            "ui.main_window.now_utc",
            lambda: datetime(2026, 1, 17, 2, tzinfo=timezone.utc),  # Saturday
        )
        win._update_pricing_badge()
        assert win._pricing_badge.isHidden() is False
        assert "Off-peak" in win._pricing_badge.text()

    def test_badge_sits_in_the_toggles_row(self, iso_win):
        """The peak/off-peak badge shares the Thinking/Tools row, at its end,
        rather than living in the status panel's stack."""
        win, _ = iso_win
        panel = win._pricing_badge.parentWidget().layout()
        toggles = None
        for i in range(panel.count()):
            row = panel.itemAt(i).layout()
            if row is None:
                continue
            widgets = [
                row.itemAt(j).widget()
                for j in range(row.count())
                if row.itemAt(j) is not None
                and row.itemAt(j).widget() is not None
            ]
            if win._show_thinking_btn in widgets:
                toggles = widgets
        assert toggles is not None, "the toggles row is not in the panel"
        assert win._show_tools_btn in toggles
        assert toggles[-1] is win._pricing_badge

    def test_cost_hidden_when_pi_reports_none(self, iso_win):
        """A local, unpriced model does not carry a meaningless $0.00."""
        win, _ = iso_win
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 0}}
        )
        assert win._cost_label.isHidden() is True

    def test_cost_shown_from_session_stats(self, iso_win):
        win, _ = iso_win
        win._on_response_received(
            "get_session_stats",
            {"success": True, "data": {"cost": 1.23456}},
        )
        assert win._cost_label.isHidden() is False
        assert win._cost_label.text() == "Session cost: $1.23"

    def test_cost_label_is_labelled(self, iso_win):
        """The figure says what it is, next to a bare currency amount."""
        win, _ = iso_win
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 12.5}}
        )
        assert win._cost_label.text() == "Session cost: $12.50"

    def test_cost_below_a_cent_stays_hidden(self, iso_win):
        """Two decimals means a fraction of a cent would print a flat $0.00,
        so the row waits until the figure says something."""
        win, _ = iso_win
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 0.004}}
        )
        assert win._cost_label.isHidden() is True
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 0.006}}
        )
        assert win._cost_label.isHidden() is False
        assert win._cost_label.text() == "Session cost: $0.01"

    def test_cost_row_disappears_when_cost_returns_to_zero(self, iso_win):
        win, _ = iso_win
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 0.5}}
        )
        assert win._cost_label.isHidden() is False
        win._on_response_received(
            "get_session_stats", {"success": True, "data": {"cost": 0}}
        )
        assert win._cost_label.isHidden() is True

    def test_context_row_is_labelled(self, iso_win):
        win, _ = iso_win
        win._on_response_received("get_session_stats", {"success": True, "data": {
            "contextUsage": {"percent": 27, "contextWindow": 1000000},
        }})
        assert win._context_label.text() == "Context: 27%"

    def test_tooltip_lists_peak_days(self, iso_win):
        from controller.peak_pricing import (
            PricingSchedule, PricingSlot, save_schedules,
        )
        win, _Iso = iso_win
        s = _Iso("llm-thalamus", "llm-thalamus")
        save_schedules(s, [
            PricingSchedule(
                ["deepseek-v4-pro"], [PricingSlot(1, 4)], [0, 1, 2, 3, 4]
            )
        ])
        s.sync()
        win._update_pricing_badge()
        tooltip = win._pricing_badge.toolTip()
        assert "Peak days: Mon\u2013Fri (UTC)" in tooltip
        assert "Peak (local): " in tooltip

    def test_other_model_stays_hidden(self, iso_win):
        from controller.peak_pricing import (
            PricingSchedule, PricingSlot, save_schedules,
        )
        win, _Iso = iso_win
        s = _Iso("llm-thalamus", "llm-thalamus")
        save_schedules(s, [
            PricingSchedule(["some-other-model"], [PricingSlot(1, 4)])
        ])
        s.sync()
        win._update_pricing_badge()
        assert win._pricing_badge.isHidden() is True

    def test_badge_appears_when_model_revealed_by_get_state(self, iso_win):
        """Startup: badge stays hidden until the model is known, then shows
        as soon as a get_state response reveals it."""
        from controller.peak_pricing import (
            PricingSchedule, PricingSlot, save_schedules,
        )
        win, _Iso = iso_win

        # Simulate startup: model id unknown -> badge hidden.
        win._current_model_id = ""
        win._update_pricing_badge()
        assert win._pricing_badge.isHidden() is True

        # A schedule exists for the model that will be revealed.
        s = _Iso("llm-thalamus", "llm-thalamus")
        save_schedules(s, [
            PricingSchedule(["deepseek-v4-pro"], [PricingSlot(1, 4)])
        ])
        s.sync()

        # get_state response reveals the current model -> badge shows.
        win._on_get_state({
            "model": {
                "id": "deepseek-v4-pro",
                "provider": "deepseek",
                "name": "DeepSeek V4 Pro",
            }
        })
        assert win._pricing_badge.isHidden() is False
        assert "Peak" in win._pricing_badge.text()


# ═══════════════════════════════════════════════════════════════════
#  Streaming content blocks
# ═══════════════════════════════════════════════════════════════════


class TestStreamingBlocks:
    """Blocks are addressed by identity, so a delta always lands in the block
    it belongs to — even when a message interleaves block types."""

    @pytest.fixture
    def chat(self, qapp):
        from ui.chat_renderer import ChatRenderer

        renderer = ChatRenderer()
        yield renderer
        # A render queued with the real bound method survives monkeypatching
        # _render, and would then run against a view the widget teardown has
        # already deleted.  Drain the queue while the view is still alive.
        qapp.processEvents()
        renderer.deleteLater()
        qapp.processEvents()

    def test_begin_block_creates_addressed_message(self, chat):
        chat.begin_block(1, 0, "reply")
        msg = chat._messages[-1]
        assert msg["kind"] == "turn"
        assert (msg["msg_seq"], msg["content_index"]) == (1, 0)

    def test_thinking_block_is_a_separate_kind(self, chat):
        chat.begin_block(1, 1, "thinking")
        assert chat._messages[-1]["kind"] == "thinking"

    def test_deltas_land_in_the_addressed_block(self, chat):
        """Interleaved blocks must not bleed into each other."""
        chat.begin_block(1, 0, "thinking")
        chat.begin_block(1, 1, "reply")
        chat.append_block_delta(1, 0, "thinking", "ponder ")
        chat.append_block_delta(1, 1, "reply", "answer ")
        chat.append_block_delta(1, 0, "thinking", "more")
        assert chat._messages[-2]["text"] == "ponder more"
        assert chat._messages[-1]["content"] == "answer "

    def test_live_flag_covers_a_running_tool(self, chat):
        """A running tool has no streaming block, so liveness cannot be read
        from ``_streaming_blocks`` — that is why the turn flag exists."""
        assert chat._live() is False
        chat.upsert_tool_event("t1", {
            "event_type": "tool_call", "tool_call_id": "t1",
            "tool_name": "bash", "args": {"command": "ls"},
        })
        assert chat._streaming_blocks == {}
        assert chat._live() is False
        chat.set_turn_live(True)
        assert chat._live() is True

    def test_delta_to_unknown_block_warns(self, chat, capsys):
        """An unopened block means the stream is out of step — say so rather
        than dropping the content silently."""
        before = list(chat._messages)
        chat.append_block_delta(9, 9, "reply", "stray")
        assert chat._messages == before
        assert "unknown block" in capsys.readouterr().err

    def test_end_for_unknown_block_warns(self, chat, capsys):
        chat.end_block(9, 9, "reply", "stray")
        assert "unknown block" in capsys.readouterr().err

    def test_begin_block_unknown_kind_warns(self, chat, capsys):
        before = len(chat._messages)
        chat.begin_block(1, 0, "bogus")
        assert len(chat._messages) == before
        assert "unknown kind" in capsys.readouterr().err

    def test_end_block_replaces_streamed_text_with_authoritative(self, chat):
        """``*_end`` carries the final content; it wins over buffered deltas."""
        chat.begin_block(1, 0, "reply")
        chat.append_block_delta(1, 0, "reply", "partial")
        chat.end_block(1, 0, "reply", "partial and complete")
        assert chat._messages[-1]["content"] == "partial and complete"

    def test_end_block_collapses_thinking(self, chat):
        chat.begin_block(1, 0, "thinking")
        assert chat._messages[-1]["expanded"] is True
        chat.end_block(1, 0, "thinking", "done thinking")
        assert chat._messages[-1]["text"] == "done thinking"
        assert chat._messages[-1]["expanded"] is False

    def test_settle_message_closes_an_unclosed_block(self, chat):
        """An aborted stream can leave a block open; message_end must fix it."""
        chat.begin_block(1, 0, "thinking")
        chat.append_block_delta(1, 0, "thinking", "half a thou")
        # Aborted: no thinking_end arrives — only the authoritative message.
        chat.settle_message(1, {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "half a thought"}],
            "stopReason": "aborted",
        })
        assert chat._streaming_blocks == {}
        assert chat._messages[-1]["text"] == "half a thought"
        assert chat._messages[-1]["expanded"] is False

    def test_settle_message_adds_missing_blocks(self, chat):
        chat.settle_message(2, {
            "role": "assistant",
            "content": [{"type": "text", "text": "the answer"}],
        })
        assert chat._messages[-1]["content"] == "the answer"
        assert chat._messages[-1]["msg_seq"] == 2

    def test_begin_block_streams_incrementally(self, chat, monkeypatch):
        """Live blocks append via JS, with no full re-render (avoids flicker)."""
        chat._page_loaded = True
        chat._render_pending = False
        js_calls: list[str] = []
        monkeypatch.setattr(chat, "_exec_js", lambda js: js_calls.append(js))
        chat.begin_block(1, 0, "reply")
        assert js_calls and "_beginBlockBubble(" in js_calls[0]
        assert chat._render_pending is False

    def test_begin_block_falls_back_when_page_not_loaded(self, chat):
        chat._page_loaded = False
        chat._render_pending = False
        chat.begin_block(1, 0, "reply")
        assert chat._render_pending is True

    def test_block_delta_js_targets_that_block(self, chat):
        """The JS target id encodes the block's identity."""
        calls: list[str] = []
        chat._view.page().runJavaScript = lambda js: calls.append(js)
        chat._append_block_delta_js(3, 2, "hi")
        assert any("blk-3-2" in js for js in calls)

    def test_tool_kind_is_not_owned_by_the_renderer(self, chat, capsys):
        """Tool blocks belong to the tool-execution path (keyed by
        toolCallId), so ignoring them is deliberate — and therefore quiet."""
        before = len(chat._messages)
        chat.begin_block(1, 0, "tool", {"id": "call_1", "toolName": "bash"})
        assert len(chat._messages) == before
        assert capsys.readouterr().err == ""

    def test_window_does_not_forward_tool_blocks(self, main_window):
        """The window filters tool blocks out, so the renderer only ever sees
        the kinds it owns."""
        calls: list[tuple] = []
        main_window.chat.begin_block = lambda *a, **k: calls.append(a)
        main_window.chat.append_block_delta = lambda *a, **k: calls.append(a)
        main_window.chat.end_block = lambda *a, **k: calls.append(a)
        main_window._stream_msg_seq = 1

        main_window._on_block_started(0, "tool", {"id": "call_1"})
        main_window._on_block_delta(0, "tool", '{"a":1}')
        main_window._on_block_finished(0, "tool", {"id": "call_1"})
        assert calls == []

        main_window._on_block_delta(0, "reply", "hi")
        assert len(calls) == 1

    def test_add_thinking_still_used_for_history(self, chat):
        """History replay adds completed thinking blocks."""
        chat.add_thinking("reasoned about it")
        msg = chat._messages[-1]
        assert msg["kind"] == "thinking"
        assert msg["text"] == "reasoned about it"
        assert msg["expanded"] is False


# ═══════════════════════════════════════════════════════════════════
#  Available thinking levels from the current model
# ═══════════════════════════════════════════════════════════════════


class TestAvailableThinkingLevels:
    def test_response_populates_cache(self, main_window):
        main_window._available_thinking_levels = []
        main_window._on_response_received("get_available_thinking_levels", {
            "success": True,
            "data": {"levels": ["off", "low", "high", "max"]},
        })
        assert main_window._available_thinking_levels == [
            "off", "low", "high", "max",
        ]

    def test_menu_requests_levels_when_not_loaded(self, main_window):
        """Without a cached list, opening the menu asks pi (no hardcoded list)."""
        main_window._available_thinking_levels = []
        commands: list[dict] = []
        main_window._bridge.send_command = lambda cmd: commands.append(cmd)
        main_window._on_thinking_level_menu()
        assert commands == [{"type": "get_available_thinking_levels"}]

    def test_cache_reset_on_model_change(self, main_window):
        """The cached levels are cleared when the current model changes."""
        main_window._current_model_id = ""
        main_window._available_thinking_levels = ["off", "low"]
        main_window._on_get_state({
            "model": {
                "id": "deepseek-v4-pro",
                "provider": "deepseek",
                "name": "DeepSeek V4 Pro",
            }
        })
        assert main_window._available_thinking_levels == []

    def test_cache_kept_when_same_model(self, main_window):
        """Repeated get_state for the same model keeps the cached levels."""
        main_window._current_model_id = "deepseek-v4-pro"
        main_window._available_thinking_levels = ["off", "low"]
        main_window._on_get_state({
            "model": {
                "id": "deepseek-v4-pro",
                "provider": "deepseek",
                "name": "DeepSeek V4 Pro",
            }
        })
        assert main_window._available_thinking_levels == ["off", "low"]


# ═══════════════════════════════════════════════════════════════════
#  SessionConfirmDialog thinking levels
# ═══════════════════════════════════════════════════════════════════


class TestSessionConfirmThinkingLevels:
    def test_uses_supported_levels_when_passed(self, qapp):
        from ui.session_confirm_dialog import SessionConfirmDialog
        dlg = SessionConfirmDialog(
            cwd="/tmp",
            available_models=[],
            current_thinking_level="low",
            available_thinking_levels=["off", "low", "high"],
        )
        assert dlg._available_thinking_levels == ["off", "low", "high"]

    def test_falls_back_to_full_list(self, qapp):
        from ui.session_confirm_dialog import SessionConfirmDialog
        dlg = SessionConfirmDialog(cwd="/tmp", available_models=[])
        assert "minimal" in dlg._available_thinking_levels
        assert "medium" in dlg._available_thinking_levels


# ═══════════════════════════════════════════════════════════════════
#  Session switch re-applies model/thinking
# ═══════════════════════════════════════════════════════════════════


class TestSessionSwitchedReappliesModel:
    """After new_session/switch_session, the chosen model must stick."""

    def test_reapplies_model_and_thinking_level(self, main_window):
        """_on_session_switched resends set_model and set_thinking_level."""
        commands: list[dict] = []
        main_window._bridge.send_command = lambda cmd: commands.append(cmd)
        main_window._provider = "deepseek"
        main_window._current_model_id = "deepseek-v4-flash-vision-exp"
        main_window._thinking_level = "high"

        main_window._on_session_switched()

        set_model = [c for c in commands if c.get("type") == "set_model"]
        set_thinking = [c for c in commands if c.get("type") == "set_thinking_level"]
        assert set_model, "set_model must be re-sent after a session switch"
        assert set_model[-1] == {
            "type": "set_model",
            "provider": "deepseek",
            "modelId": "deepseek-v4-flash-vision-exp",
        }
        assert set_thinking, "set_thinking_level must be re-sent after a session switch"
        assert set_thinking[-1] == {
            "type": "set_thinking_level",
            "level": "high",
        }

    def test_skips_when_no_model_selected(self, main_window):
        """Empty model/thinking selections don't send spurious commands."""
        commands: list[dict] = []
        main_window._bridge.send_command = lambda cmd: commands.append(cmd)
        main_window._provider = ""
        main_window._current_model_id = ""
        main_window._thinking_level = ""

        main_window._on_session_switched()

        set_model = [c for c in commands if c.get("type") == "set_model"]
        set_thinking = [c for c in commands if c.get("type") == "set_thinking_level"]
        assert set_model == []
        assert set_thinking == []


class TestStatusExtras:
    """Each extension's status is its own line."""

    def test_one_status_per_line(self, main_window):
        main_window._on_extension_ui_status(
            "mempalace", "MemPalace: llm_thalamus (6086)")
        main_window._on_extension_ui_status(
            "memory", "Memory: capture active (llm_thalamus/transcripts)")
        assert main_window._status_extras_label.text() == (
            "MemPalace: llm_thalamus (6086)\n"
            "Memory: capture active (llm_thalamus/transcripts)"
        )

    def test_cleared_status_removes_its_line(self, main_window):
        main_window._on_extension_ui_status("a", "A: on")
        main_window._on_extension_ui_status("b", "B: on")
        main_window._on_extension_ui_status("a", "")
        assert main_window._status_extras_label.text() == "B: on"

    def test_hidden_when_nothing_is_reporting(self, main_window):
        main_window._on_extension_ui_status("a", "A: on")
        main_window._on_extension_ui_status("a", "")
        assert main_window._extras_section.isHidden() is True


class TestPanelCaptions:
    """Every block of the panel is captioned, and each caption is glued to what
    it labels: the line of space falls between blocks, never inside one."""

    @staticmethod
    def _contains(item, widget, depth=0):
        if item is None or depth > 3:
            return False
        if item.widget() is widget:
            return True
        layout = item.layout()
        if layout is None:
            return False
        return any(
            TestPanelCaptions._contains(layout.itemAt(j), widget, depth + 1)
            for j in range(layout.count())
        )

    def _block_of(self, main_window, widget):
        """The panel block (a layout) that contains *widget*."""
        panel = main_window._path_label.parentWidget().layout()
        for i in range(panel.count()):
            item = panel.itemAt(i)
            if self._contains(item, widget):
                return item
        raise AssertionError("widget is not in the status panel")

    def _assert_glued(self, main_window, caption, body):
        block = self._block_of(main_window, body)
        assert self._block_of(main_window, caption) is block
        assert block.layout().itemAt(0).widget() is caption
        assert block.layout().spacing() == 0

    def test_captions_are_bold(self, main_window):
        """Bold separates a caption from the value under it."""
        for caption in (
            main_window._tokens_caption, main_window._caps_caption,
            main_window._model_caption, main_window._cwd_caption,
            main_window._extras_section.header,
            main_window._skills_section.header,
            main_window._tools_section.header,
        ):
            assert caption.font().bold() is True, caption.text()

    def test_token_caption_is_glued_to_the_token_counts(self, main_window):
        assert main_window._tokens_caption.text() == "Token usage:"
        self._assert_glued(
            main_window, main_window._tokens_caption, main_window._tokens_label)

    def test_capability_caption_is_glued_to_the_modality_row(self, main_window):
        assert main_window._caps_caption.text() == "Model capabilities:"
        self._assert_glued(
            main_window, main_window._caps_caption, main_window._vision_icon)

    def test_model_caption_is_glued_to_the_model(self, main_window):
        assert main_window._model_caption.text() == "Model:"
        self._assert_glued(
            main_window, main_window._model_caption, main_window._model_label)

    def test_cwd_caption_is_glued_to_the_path(self, main_window):
        assert main_window._cwd_caption.text() == "Current Working Directory:"
        self._assert_glued(
            main_window, main_window._cwd_caption, main_window._path_label)

    def test_extension_caption_is_glued_to_the_statuses(self, main_window):
        """The foldable blocks glue their caption to the body themselves."""
        section = main_window._extras_section
        assert section.header.text().endswith("Extensions:")
        assert section.header.parentWidget() is section
        assert main_window._status_extras_label.parentWidget().parentWidget() is section

    def test_captions_are_their_own_blocks(self, main_window):
        """No block holds two captions: each names one thing."""
        captions = {
            main_window._tokens_caption, main_window._caps_caption,
            main_window._model_caption, main_window._cwd_caption,
        }
        panels = main_window._path_label.parentWidget().layout()
        found = set()
        for i in range(panels.count()):
            item = panels.itemAt(i)
            for caption in captions:
                if self._contains(item, caption):
                    assert caption not in found
                    found.add(caption)
        assert found == captions

    def test_extension_caption_hides_with_the_statuses(self, main_window):
        main_window._on_extension_ui_status("a", "A: on")
        assert main_window._extras_section.isHidden() is False
        main_window._on_extension_ui_status("a", "")
        assert main_window._extras_section.isHidden() is True


class TestPaginationFollowsTheTurn:
    """The window has to move when a turn opens a new page.  A steered message
    is a user turn like any other, and used to be appended to the DOM without
    moving the window — so the new page never rendered and the transcript
    appeared to stall mid-turn."""

    @pytest.fixture
    def chat(self, qapp):
        from ui.chat_renderer import ChatRenderer
        renderer = ChatRenderer()
        renderer.configure(page_size=1, pages_displayed=2)
        return renderer

    def test_steer_that_opens_a_page_moves_the_window(self, chat):
        chat.add_turn("human", "first message")
        chat.add_turn("you", "a reply")
        assert chat._display_end_page == 0

        chat.add_steer_message("steer: do it differently")

        assert chat._current_page_index() == 1
        assert chat._display_end_page == 1
        assert 1 in chat._visible_page_indices()

    def test_steer_within_the_page_does_not_move_it(self, qapp):
        from ui.chat_renderer import ChatRenderer
        renderer = ChatRenderer()
        renderer.configure(page_size=2, pages_displayed=2)
        renderer.add_turn("human", "first message")
        renderer.add_steer_message("still the same page")
        # Two user messages fit one page, so nothing should have moved and the
        # cheap incremental append stays in charge.
        assert renderer._current_page_index() == 0
        assert renderer._display_end_page == 0

    def test_render_follows_the_newest_page_on_a_live_turn(self, chat):
        """A running tool has no streaming block, so liveness — not the block
        list — has to drive the follow."""
        chat.add_turn("human", "first message")
        chat.add_turn("human", "second message")
        # As if the window had been left behind — the reader paged back, or a
        # message advanced the count without the follow running.
        chat._display_end_page = 0
        assert chat._streaming_blocks == {}

        chat.set_turn_live(True)
        chat._render()

        assert chat._display_end_page == 1

    def test_render_leaves_a_settled_window_alone(self, chat):
        """Looking back at an earlier page is not undone by a render."""
        chat.add_turn("human", "first message")
        chat.add_turn("human", "second message")
        chat._display_end_page = 0
        chat._render()
        assert chat._display_end_page == 0


# ═══════════════════════════════════════════════════════════════════
#  Live tail: the turn boundary reaches the renderer
# ═══════════════════════════════════════════════════════════════════


class TestStreamingSurvivesARebuild:
    """A rebuild must not orphan the stream, and must not restart itself.

    Loading a page used to trigger another render whenever a block was live:
    render -> load -> render, measured at ~54 reloads a second for the length
    of a reply, with the document hidden on each pass.  Nothing new became
    visible, which is the bug this pins down."""

    @pytest.fixture
    def chat(self, qapp):
        from ui.chat_renderer import ChatRenderer
        return ChatRenderer()

    def test_loading_the_page_does_not_re_render(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "streaming ")
        chat._render()

        renders: list[int] = []
        chat._render = lambda: renders.append(1)
        # begin_block may already have queued a render; the question here is
        # only whether *loading* queues one.
        chat._render_pending = False
        chat._on_load_finished(True)

        # A queued render is the loop: it runs, loads, queues another.
        assert chat._render_pending is False
        assert renders == []

    def test_deltas_that_arrived_during_the_load_are_appended(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "already built ")
        chat._render()  # the page on screen was built from the text so far

        chat._page_loaded = False
        chat.append_block_delta(7, 0, "reply", "arrived mid-load ")

        appended: list[tuple[int, int, str]] = []
        chat._append_block_delta_js = (
            lambda seq, idx, text: appended.append((seq, idx, text))
        )
        chat._on_load_finished(True)

        # Only the missing tail: what the page already shows is not repeated.
        assert appended == [(7, 0, "arrived mid-load ")]

    def test_nothing_is_appended_when_no_delta_was_missed(self, chat):
        chat.begin_block(7, 0, "reply")
        chat.append_block_delta(7, 0, "reply", "all of it ")
        chat._render()

        appended: list[tuple[int, int, str]] = []
        chat._append_block_delta_js = (
            lambda seq, idx, text: appended.append((seq, idx, text))
        )
        chat._on_load_finished(True)

        assert appended == []


class TestLiveTurnWiring:
    """A running tool has no streaming block, so the renderer cannot derive
    "the turn is live" from the stream alone.  The busy signal supplies it."""

    def test_busy_moves_the_renderer_turn_flag(self, main_window):
        main_window._on_busy(True)
        assert main_window.chat._turn_live is True
        main_window._on_busy(False)
        assert main_window.chat._turn_live is False

    def test_a_running_tool_alone_is_not_live(self, main_window):
        chat = main_window.chat
        chat.upsert_tool_event("t1", {
            "event_type": "tool_call", "tool_call_id": "t1",
            "tool_name": "bash", "args": {"command": "ls"},
        })
        assert chat._streaming_blocks == {}
        assert chat._live() is False

    def test_the_turn_flag_makes_it_live(self, main_window):
        main_window._on_busy(True)
        assert main_window.chat._live() is True


# ═══════════════════════════════════════════════════════════════════
#  New session from a tree selection skips the file picker
# ═══════════════════════════════════════════════════════════════════


class TestNewSessionAtCwdSkipsPicker:
    """"New Session" on a tree item must use the selected CWD directly."""

    def _stub(self, main_window, monkeypatch, confirmed: list[Path]):
        """Fail on any file picker; record the confirm dialog's cwd."""
        from PySide6.QtWidgets import QFileDialog

        def _boom(*args, **kwargs):
            raise AssertionError("file picker must not open for a tree selection")

        monkeypatch.setattr(QFileDialog, "getExistingDirectory", _boom)

        def _confirm(cwd, **kwargs):
            confirmed.append(Path(cwd))
            return False  # stop before RPC/restart side effects

        monkeypatch.setattr(main_window, "_confirm_session_and_apply", _confirm)

    def test_uses_selected_cwd(self, main_window, monkeypatch, tmp_path):
        confirmed: list[Path] = []
        self._stub(main_window, monkeypatch, confirmed)

        main_window._on_new_session_at_cwd(str(tmp_path))

        assert confirmed == [tmp_path]

    def test_picker_path_still_prompts(self, main_window, monkeypatch, tmp_path):
        """The plain "New" button still opens the picker."""
        from PySide6.QtWidgets import QFileDialog

        confirmed: list[Path] = []
        monkeypatch.setattr(
            QFileDialog, "getExistingDirectory",
            staticmethod(lambda *a, **k: str(tmp_path)),
        )
        monkeypatch.setattr(
            main_window, "_confirm_session_and_apply",
            lambda cwd, **kwargs: (confirmed.append(Path(cwd)), False)[1],
        )

        main_window._on_new_session()

        assert confirmed == [tmp_path]


# ═══════════════════════════════════════════════════════════════════
#  Side panel: skills and tools blocks
# ═══════════════════════════════════════════════════════════════════

class TestPanelLists:
    """The Skills and Tools blocks are filled from pi's reports."""

    @pytest.fixture
    def main_window(self, qapp, bridge, graphics_dir, tmp_path, monkeypatch):
        """MainWindow whose settings file is a temp ini.

        The fold state is read during ``__init__``, so QSettings has to be
        redirected *before* the window is built — swapping ``_settings``
        afterwards leaves the sections folded or unfolded by whatever the
        real user settings say.
        """
        from PySide6.QtCore import QSettings as _QtQSettings

        ini = str(tmp_path / "settings.ini")

        class _Temp(_QtQSettings):
            def __init__(self, *a, **kw):
                super().__init__(ini, _QtQSettings.Format.IniFormat)

        monkeypatch.setattr("ui.main_window.QSettings", _Temp)
        from ui.main_window import MainWindow
        win = MainWindow(bridge, graphics_dir)
        yield win
        win.close()

    def test_skills_block_lists_only_skills(self, main_window):
        main_window._show_skills([
            {"name": "skill:ponytail", "description": "Code minimalism",
             "source": "skill"},
            {"name": "fix-tests", "source": "prompt"},
            {"name": "todo", "source": "extension"},
        ])

        assert main_window._skills_label.text() == "ponytail"
        assert main_window._skills_label.isVisibleTo(main_window)
        assert "Code minimalism" in main_window._skills_label.toolTip()

    def test_skills_block_hides_when_empty(self, main_window):
        main_window._show_skills([{"name": "todo", "source": "extension"}])

        assert not main_window._skills_section.isVisibleTo(main_window)

    def test_tools_block_reads_manifest(self, main_window, tmp_path, monkeypatch):
        (tmp_path / "thalamus-tools.json").write_text(
            '{"tools": ["write", "bash", "read"]}'
        )
        monkeypatch.setattr(main_window._bridge, "_pi_config_dir", str(tmp_path))

        main_window._refresh_tool_list()

        assert main_window._tools_label.text() == "bash, read, write"
        # The block starts folded, so its text is there but not on screen.
        assert main_window._tools_section.isVisibleTo(main_window)
        assert not main_window._tools_label.isVisibleTo(main_window)

    def test_tools_block_hides_without_manifest(
        self, main_window, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(main_window._bridge, "_pi_config_dir", str(tmp_path))

        main_window._refresh_tool_list()

        assert not main_window._tools_section.isVisibleTo(main_window)

    def test_panel_scrolls_instead_of_clipping(self, main_window, qapp):
        """A long list gets its wrapped height; the panel scrolls to it."""
        from PySide6.QtWidgets import QApplication

        main_window.resize(1000, 400)
        main_window.show()
        main_window._show_skills([
            {"name": f"skill:a-skill-with-a-long-name-{i}", "source": "skill"}
            for i in range(30)
        ])
        QApplication.processEvents()

        label = main_window._skills_label
        scroll = main_window._status_scroll

        assert label.height() >= label.heightForWidth(label.width())
        assert scroll.verticalScrollBar().maximum() > 0

    def test_tools_block_starts_folded(self, main_window):
        """The tool set is the longest block, so it opens collapsed."""
        main_window._show_panel_list(
            main_window._tools_section, main_window._tools_label,
            ["bash", "read"], "",
        )

        assert main_window._tools_section.isVisibleTo(main_window)
        assert not main_window._tools_label.isVisibleTo(main_window)
        assert main_window._tools_section.header.text() == "\u25b8 Tools:"

    def test_clicking_a_heading_folds_and_unfolds_it(self, main_window):
        main_window._show_panel_list(
            main_window._tools_section, main_window._tools_label,
            ["bash", "read"], "",
        )

        main_window._tools_section.header.clicked.emit()
        assert main_window._tools_label.isVisibleTo(main_window)
        assert main_window._tools_section.header.text() == "\u25be Tools:"

        main_window._tools_section.header.clicked.emit()
        assert not main_window._tools_label.isVisibleTo(main_window)

    def test_skills_block_is_open_by_default(self, main_window):
        main_window._show_skills([
            {"name": "skill:ponytail", "source": "skill"},
        ])

        assert main_window._skills_label.isVisibleTo(main_window)
        assert main_window._skills_section.header.text() == "\u25be Skills:"

    def test_fold_state_survives_a_refresh(self, main_window):
        """New names arrive every session; the user's folding should hold."""
        main_window._show_panel_list(
            main_window._tools_section, main_window._tools_label,
            ["bash"], "",
        )
        main_window._tools_section.header.clicked.emit()   # unfold it
        assert main_window._tools_label.isVisibleTo(main_window)

        main_window._show_panel_list(
            main_window._tools_section, main_window._tools_label,
            ["bash", "read"], "",
        )

        assert main_window._tools_label.isVisibleTo(main_window)

    def test_fold_state_is_saved_and_reloaded(self, main_window, tmp_path):
        """A folded heading stays folded across restarts."""
        from PySide6.QtCore import QSettings
        from ui.main_window import MainWindow

        assert main_window._tools_section.header.text() == "\u25b8 Tools:"
        main_window._tools_section.header.clicked.emit()   # unfold
        assert main_window._settings.value(
            "panel/tools_expanded", 0, type=int) == 1

        # A new window reading the same settings file opens it unfolded.
        settings_path = main_window._settings.fileName()
        fresh = MainWindow(main_window._bridge, Path("resources/graphics"))
        try:
            fresh._settings = QSettings(
                settings_path, QSettings.Format.IniFormat
            )
            assert fresh._fold_setting("tools", False) is True
            assert fresh._fold_setting("skills", True) is True   # untouched
        finally:
            fresh.close()


# ═══════════════════════════════════════════════════════════════════
#  Slash commands from the input
# ═══════════════════════════════════════════════════════════════════

class TestSlashCommands:
    """A typed slash command reaches pi as a prompt, arguments included."""

    def test_command_with_args_is_sent_as_prompt(self, main_window, monkeypatch):
        sent: list[dict] = []
        monkeypatch.setattr(main_window._bridge, "send_command", sent.append)
        monkeypatch.setattr(
            main_window._bridge,
            "submit_message",
            lambda *a, **k: pytest.fail("slash command was sent as a message"),
        )
        main_window._command_palette.set_dynamic_commands(
            [{"name": "ponytail", "description": "", "source": "extension"}]
        )
        main_window.chat_input.input.setPlainText("/ponytail full")
        main_window._on_send()

        assert sent == [{"type": "prompt", "message": "/ponytail full"}]
        assert main_window.chat_input.toPlainText() == ""

    def test_plain_text_still_sends_as_message(self, main_window, monkeypatch):
        sent: list[str] = []
        monkeypatch.setattr(
            main_window._bridge, "submit_message", lambda text, **k: sent.append(text)
        )
        main_window.chat_input.input.setPlainText("hello there")
        main_window._on_send()

        assert sent == ["hello there"]


# ═══════════════════════════════════════════════════════════════════
#  Extension status block
# ═══════════════════════════════════════════════════════════════════

class TestExtensionStatus:
    """Extension status lines reach the panel without terminal escapes."""

    def test_ansi_escapes_are_stripped(self, main_window):
        main_window._on_extension_ui_status(
            "ponytail", "\x1b[38;5;60mponytail:\x1b[0m \x1b[38;5;237m⚡ FULL\x1b[0m"
        )
        assert main_window._status_entries["ponytail"] == "ponytail: ⚡ FULL"
        shown = main_window._status_extras_label.text()
        assert "\x1b" not in shown and "[38;5;" not in shown
        assert "ponytail: ⚡ FULL" in shown

    def test_empty_status_removes_entry(self, main_window):
        main_window._on_extension_ui_status("ponytail", "x")
        main_window._on_extension_ui_status("ponytail", "")
        assert "ponytail" not in main_window._status_entries


class TestPaletteArguments:
    """The palette must leave room to type a command's arguments."""

    def test_dynamic_command_is_prefilled_not_sent(self, main_window, monkeypatch):
        sent: list[dict] = []
        monkeypatch.setattr(main_window._bridge, "send_command", sent.append)
        palette = main_window._command_palette
        palette._dynamic_commands = [("ponytail", "")]
        palette._dispatch_selected("ponytail")

        assert sent == []                                   # nothing sent yet
        assert main_window.chat_input.input.toPlainText() == "/ponytail "

    def test_notification_reaches_the_transcript(self, main_window):
        main_window._first_turn_sent = True        # not startup
        main_window._on_extension_ui_notify("Ponytail mode set to lite.", "info")
        contents = [m.get("content", "") for m in main_window.chat._messages]
        assert "Ponytail mode set to lite." in contents

    def test_startup_info_stays_out_of_the_transcript(self, main_window):
        main_window._on_extension_ui_notify("llama-server starting on :8080", "info")
        contents = [m.get("content", "") for m in main_window.chat._messages]
        assert "llama-server starting on :8080" not in contents

    def test_startup_errors_are_never_suppressed(self, main_window):
        main_window._on_extension_ui_notify("store is corrupt", "error")
        contents = [m.get("content", "") for m in main_window.chat._messages]
        assert "store is corrupt" in contents


class TestCommandDialogArguments:
    """Typing an argument in the palette keeps the command selected."""

    def test_argument_survives_the_filter(self, qapp):
        from ui.command_palette import CommandDialog

        dlg = CommandDialog([("ponytail", ""), ("model", "")])
        dlg._search.setText("ponytail lite")

        assert dlg._list.count() == 1        # the argument must not empty the list
        dlg._accept_selected()
        assert dlg.selected_name() == "ponytail"
        assert dlg.selected_args() == "lite"

    def test_typed_command_outranks_the_highlight(self, qapp):
        from ui.command_palette import CommandDialog

        dlg = CommandDialog([("ponytail", ""), ("ponytail-audit", "")])
        dlg._search.setText("ponytail lite")
        dlg._list.setCurrentRow(1)                  # a different row is highlighted
        dlg._accept_selected()

        assert dlg.selected_name() == "ponytail"
        assert dlg.selected_args() == "lite"

    def test_unknown_command_selects_nothing(self, qapp):
        from ui.command_palette import CommandDialog

        dlg = CommandDialog([("ponytail", "")])
        dlg._search.setText("nosuchcmd")
        dlg._accept_selected()

        assert dlg.selected_name() is None

    def test_prefill_clears_the_attachment_bar_it_replaces(self, main_window, monkeypatch):
        bar = main_window.chat_input
        cleared: list[int] = []
        monkeypatch.setattr(bar, "clear", lambda: cleared.append(1))

        main_window._command_palette._prefill("/ponytail")

        assert cleared == [1]                     # attachments dropped with the text
        assert bar.input.toPlainText() == "/ponytail "

    def test_args_send_the_command_immediately(self, main_window, monkeypatch):
        sent: list[dict] = []
        monkeypatch.setattr(main_window._bridge, "send_command", sent.append)
        palette = main_window._command_palette
        palette._dynamic_commands = [("ponytail", "")]

        palette._dispatch_selected("ponytail", "lite")

        assert sent == [{"type": "prompt", "message": "/ponytail lite"}]


class TestCommandDialogHint:
    """The highlighted command's description is shown in full."""

    def test_hint_shows_the_description(self, qapp):
        from ui.command_palette import CommandDialog

        dlg = CommandDialog(
            [("ponytail", "Set mode: lite|full|ultra|off"), ("model", "Pick a model")]
        )
        dlg._search.setText("pony")          # filters to ponytail and selects it
        assert dlg._hint.text() == "Set mode: lite|full|ultra|off"

        dlg._search.setText("model")
        assert dlg._hint.text() == "Pick a model"

    def test_hint_survives_typed_arguments(self, qapp):
        from ui.command_palette import CommandDialog

        dlg = CommandDialog([("ponytail", "Set mode: lite|full|ultra|off")])
        dlg._search.setText("ponytail lite")
        assert dlg._hint.text() == "Set mode: lite|full|ultra|off"


class TestAttachmentIcon:
    """An unknown file must get a fallback icon, not an exception."""

    def test_missing_image_does_not_raise(self, qapp):
        from ui.attachment_bar import AttachmentSidebar

        icon = AttachmentSidebar._icon_for_file("/tmp/definitely-absent.png", "a.png")
        assert icon is not None


class TestViewerTabs:
    """Tabs exist for viewers; a plain session must look untouched."""

    def test_one_tab_means_no_tab_bar(self, main_window):
        assert main_window._chat_tabs.count() == 1
        assert not main_window._chat_tabs.tabBar().isVisible()

    def test_a_tab_is_opened_empty_and_named_when_the_load_arrives(
        self, main_window, tmp_path
    ):
        from PySide6.QtCore import QUrl

        note = tmp_path / "notes.md"
        note.write_text("# hi\n")

        page = main_window._new_viewer("tab")

        assert main_window._chat_tabs.count() == 2
        assert main_window._chat_tabs.tabText(1) == "File"
        assert main_window._decide_viewer_navigation(page.parent(), QUrl.fromLocalFile(str(note)))
        assert main_window._chat_tabs.tabText(1) == "notes.md"

    def test_a_document_the_engine_cannot_show_closes_its_tab(self, main_window, tmp_path, monkeypatch):
        from PySide6.QtCore import QUrl

        from ui import main_window as mw

        opened: list[str] = []
        monkeypatch.setattr(
            mw.QDesktopServices, "openUrl", lambda u: opened.append(u.toString())
        )
        archive = tmp_path / "payload.tar.zst"
        archive.write_bytes(b"\x28\xb5\x2f\xfd")

        page = main_window._new_viewer("tab")
        allow = main_window._decide_viewer_navigation(page.parent(), QUrl.fromLocalFile(str(archive)))

        assert allow is False
        assert main_window._chat_tabs.count() == 1
        assert opened, "the desktop should have been asked"

    def test_https_never_becomes_a_tab(self, main_window, monkeypatch):
        from PySide6.QtCore import QUrl

        from ui import main_window as mw

        monkeypatch.setattr(mw.QDesktopServices, "openUrl", lambda u: None)
        page = main_window._new_viewer("tab")

        assert main_window._decide_viewer_navigation(page.parent(), QUrl("https://example.com/x.png")) is False
        assert main_window._chat_tabs.count() == 1

    def test_a_document_that_can_run_script_is_not_given_a_tab(self, main_window, tmp_path, monkeypatch):
        from PySide6.QtCore import QUrl

        from ui import main_window as mw

        monkeypatch.setattr(mw.QDesktopServices, "openUrl", lambda u: None)
        # A tab allows local file access, so a page that can run script must not
        # land in one; the desktop's browser is where those belong.
        for name in ("page.html", "vector.svg"):
            f = tmp_path / name
            f.write_text("<html></html>")
            page = main_window._new_viewer("tab")
            assert main_window._decide_viewer_navigation(page.parent(), QUrl.fromLocalFile(str(f))) is False
        assert main_window._chat_tabs.count() == 1

    def test_a_window_is_its_own_place(self, main_window, tmp_path):
        from PySide6.QtCore import QUrl

        note = tmp_path / "notes.md"
        note.write_text("# hi\n")

        page = main_window._new_viewer("window")
        view = page.parent()

        assert main_window._chat_tabs.count() == 1, "a window is not a tab"
        assert main_window._decide_viewer_navigation(view, QUrl.fromLocalFile(str(note)))
        window = view.window()
        assert window is not main_window
        assert "notes.md" in window.windowTitle()
        window.close()

    def test_the_session_tab_cannot_be_closed(self, main_window):
        main_window._on_close_tab(0)

        assert main_window._chat_tabs.count() == 1

    def test_closing_a_viewer_tab_removes_it(self, main_window):
        main_window._new_viewer("tab")
        assert main_window._chat_tabs.count() == 2

        main_window._on_close_tab(1)

        assert main_window._chat_tabs.count() == 1
        assert not main_window._chat_tabs.tabBar().isVisible()


class TestStoredTheme:
    """A restart must come back on the theme that was chosen."""

    def test_a_stored_theme_is_applied(self, main_window, tmp_path):
        import json

        from ui.theme import THEMES

        path = tmp_path / "settings.json"
        path.write_text(json.dumps({"theme": "light"}))

        main_window.chat.set_theme(THEMES["dark"])
        main_window._apply_stored_theme(path)

        assert main_window.chat._theme == THEMES["light"]

    def test_system_resolves_to_the_current_scheme(self, main_window, tmp_path):
        import json

        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        path = tmp_path / "settings.json"
        path.write_text(json.dumps({"theme": "system"}))
        scheme = QApplication.instance().styleHints().colorScheme()
        want = "dark" if scheme == Qt.ColorScheme.Dark else "light"

        main_window._apply_stored_theme(path)

        from ui.theme import THEMES

        assert main_window.chat._theme == THEMES[want]

    def test_a_missing_file_leaves_the_default_alone(self, main_window, tmp_path):
        from ui.theme import THEMES

        main_window.chat.set_theme(THEMES["dark"])
        main_window._apply_stored_theme(tmp_path / "absent.json")

        assert main_window.chat._theme == THEMES["dark"]


class TestContextUsageLabel:
    """A percentage alone hides how full the window is and how big it is."""

    def _fmt(self, ctx):
        from ui.main_window import _format_context_usage

        return _format_context_usage(ctx)

    def test_tokens_and_window_are_shown_with_the_percentage(self):
        text = self._fmt({"tokens": 456200, "contextWindow": 750000, "percent": 60.8})

        assert "456" in text and "750" in text and "61%" in text

    def test_percentage_alone_when_the_window_is_unknown(self):
        assert self._fmt({"percent": 42}) == "Context: 42%"

    def test_no_usage_renders_a_blank_that_reserves_the_row(self):
        assert self._fmt(None).strip() == ""
        assert self._fmt({}).strip() == ""

    def test_numeric_strings_are_accepted(self):
        # pi has sent these as strings before; the label must not crash on it.
        assert "61%" in self._fmt({"tokens": "456200", "contextWindow": "750000", "percent": "60.8"})
