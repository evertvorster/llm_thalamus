"""Tests for src/ui/settings_dialog.py — SettingsDialog + Tool Extensions tab.

Requires QT_QPA_PLATFORM=offscreen (set in pytest.ini).
Tests verify dialog construction, widget defaults, and config persistence.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from PySide6.QtCore import Qt as _Qt

import pytest

pytestmark = pytest.mark.qt


@pytest.fixture(scope="session")
def qapp():
    """Create a QApplication once per test session (offscreen)."""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture
def chat_renderer(qapp):
    """Create a ChatRenderer instance for SettingsDialog construction."""
    from ui.chat_renderer import ChatRenderer
    return ChatRenderer()


@pytest.fixture
def pi_settings(monkeypatch):
    """Create a temp home dir with settings.json, monkeypatch Path.home()."""
    tmp = Path(tempfile.mkdtemp())
    pi_dir = tmp / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    SAMPLE_MODELS = [
        {"id": "deepseek-v4-flash", "provider": "deepseek",
         "name": "DeepSeek V4 Flash", "contextWindow": 1048576},
        {"id": "deepseek-v4-pro", "provider": "deepseek",
         "name": "DeepSeek V4 Pro", "contextWindow": 1048576},
        {"id": "qwythos-abliterated", "provider": "llama-cpp",
         "name": "Huihui Qwythos 9B Abliterated Q6_K", "contextWindow": 316672},
        {"id": "test-model", "provider": "test",
         "name": "Test Model", "contextWindow": 4096},
    ]

    cfg = {
        "theme": "light",
        "defaultProvider": "llama-cpp",
        "defaultModel": "bartowski/google_gemma-4-E2B-it-GGUF:BF16",
        "enabledModels": ["deepseek-v4-flash", "qwythos-abliterated"],
    }
    cfg_path = pi_dir / "settings.json"
    cfg_path.write_text(json.dumps(cfg))

    monkeypatch.setattr(Path, "home", lambda: tmp)
    return cfg_path, cfg, SAMPLE_MODELS


@pytest.fixture
def dialog(monkeypatch, chat_renderer, pi_settings):
    """Create a SettingsDialog that reads from temp pi settings.

    QSettings is isolated to a throwaway ini file so per-test
    persistence (e.g. pricing/models) doesn't leak into other tests.
    """
    from PySide6.QtCore import QSettings as _QtQSettings
    from ui.settings_dialog import SettingsDialog

    from PySide6.QtWidgets import QFileDialog

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **kw: "/tmp")
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", lambda *a, **kw: ("/tmp/test.wav", "")
    )

    # Force the module's QSettings to a fresh temp ini per test.
    _ini = tempfile.NamedTemporaryFile(
        suffix=".ini", prefix="llmth-", delete=False
    ).name

    class _IsolatedSettings(_QtQSettings):
        def __init__(self, *a, **kw):
            super().__init__(_ini, _QtQSettings.Format.IniFormat)

    monkeypatch.setattr("ui.settings_dialog.QSettings", _IsolatedSettings)

    _cfg_path, _cfg, sample_models = pi_settings
    dlg = SettingsDialog(
        chat=chat_renderer,
        available_models=sample_models,
        bridge_config_dir="",
        stt_backend=None,
    )
    yield dlg
    dlg.close()
    try:
        Path(_ini).unlink()
    except OSError:
        pass


# ═══════════════════════════════════════════════════════════════════
#  Dialog creation
# ═══════════════════════════════════════════════════════════════════


class TestDialogCreation:
    """Verify SettingsDialog initializes without errors."""

    def test_creates(self, dialog):
        """Dialog should construct without crashing."""
        assert dialog is not None
        assert dialog.windowTitle() == "Settings"

    def test_has_five_tabs(self, dialog):
        """Should have exactly 5 tabs: Display, pi Backend, STT, Tool Extensions, Pricing."""
        assert dialog._tabs.count() == 5
        labels = [
            dialog._tabs.tabText(i) for i in range(dialog._tabs.count())
        ]
        assert labels == [
            "Display", "pi Backend", "Speech-to-Text",
            "Tool Extensions", "Pricing",
        ]
        assert dialog._tabs.tabText(0) == "Display"
        assert dialog._tabs.tabText(1) == "pi Backend"
        assert dialog._tabs.tabText(2) == "Speech-to-Text"
        assert dialog._tabs.tabText(3) == "Tool Extensions"


# ═══════════════════════════════════════════════════════════════════
#  Tool Extensions tab — widget defaults
# ═══════════════════════════════════════════════════════════════════


class TestToolExtensionsDefaults:
    """Verify Tool Extensions tab widgets are created with correct defaults."""

    def test_path_widgets_exist(self, dialog):
        """All path widgets should exist with correct defaults."""
        assert dialog._sdxl_model.text() == "/home/evert/models/sdxl-base"
        assert dialog._sd15_model.text() == "/home/evert/models/sd15"
        assert "Pictures/Stable Diffusion" in dialog._img_out.text()
        assert "Voice_Sample2.wav" in dialog._voice_sample.text()
        assert dialog._tts_out.text() == "/tmp"

    def test_tts_model_combo_populated(self, dialog):
        """TTS model dropdown should be populated with model URIs."""
        assert dialog._tts_direct_model.count() > 0
        assert dialog._tts_direct_model.currentText() == \
            "tts_models/en/ljspeech/tacotron2-DDC"
        items = [dialog._tts_direct_model.itemText(i)
                 for i in range(dialog._tts_direct_model.count())]
        assert "tts_models/multilingual/multi-dataset/xtts_v2" in items
        assert "tts_models/en/jenny/jenny" in items
        assert "tts_models/de/thorsten/tacotron2-DDC" in items

    def test_tts_models_list_length(self, dialog):
        """TTS model list should have 21 entries."""
        assert dialog._tts_direct_model.count() == 21


# ═══════════════════════════════════════════════════════════════════
#  Tool Extensions tab — config persistence
# ═══════════════════════════════════════════════════════════════════


class TestToolExtensionsPersistence:
    """Verify _apply() writes extension config keys to settings.json."""

    def test_apply_saves_extension_keys(self, dialog, pi_settings):
        """All extension config keys should be written on _apply()."""
        pi_path, _, _ = pi_settings

        dialog._sdxl_model.setText("/custom/sdxl")
        dialog._sd15_model.setText("/custom/sd15")
        dialog._img_out.setText("/custom/images")
        dialog._voice_sample.setText("/custom/sample.wav")
        dialog._tts_out.setText("/custom/tts")
        dialog._tts_direct_model.setCurrentText(
            "tts_models/en/ljspeech/glow-tts"
        )

        dialog._apply()

        saved = json.loads(pi_path.read_text())
        assert saved["sdxl_model_path"] == "/custom/sdxl"
        assert saved["sd15_model_path"] == "/custom/sd15"
        assert saved["image_output_dir"] == "/custom/images"
        assert saved["voice_sample_path"] == "/custom/sample.wav"
        assert saved["tts_output_dir"] == "/custom/tts"
        assert saved["tts_direct_model"] == "tts_models/en/ljspeech/glow-tts"

    def test_apply_saves_both_old_and_new_keys(self, dialog, pi_settings):
        """Extension keys are added alongside existing settings keys."""
        pi_path, _, _ = pi_settings
        dialog._apply()
        saved = json.loads(pi_path.read_text())
        # Original keys still present
        assert "defaultProvider" in saved
        assert "defaultModel" in saved
        # Extension keys added
        assert saved.get("sdxl_model_path") == "/home/evert/models/sdxl-base"
        assert saved.get("tts_output_dir") == "/tmp"

    def test_apply_overwrites_changed(self, dialog, pi_settings):
        """Changing a value and applying should overwrite old value."""
        pi_path, _, _ = pi_settings
        old = json.loads(pi_path.read_text())
        assert "tts_output_dir" not in old

        dialog._tts_out.setText("/custom/tts-dir")
        dialog._apply()
        saved = json.loads(pi_path.read_text())
        assert saved["tts_output_dir"] == "/custom/tts-dir"


# ═══════════════════════════════════════════════════════════════════
#  STT tab — early return path (no backend)
# ═══════════════════════════════════════════════════════════════════


class TestSttTabWithoutBackend:
    """STT tab should handle absent backend gracefully."""

    def test_stt_tab_exists(self, dialog):
        """STT tab widget exists when backend is None."""
        tab = dialog._tabs.widget(2)
        assert tab is not None
        # Tab exists — _build_stt_tab took the early-return path
        # and added its stretch + tab normally
        assert dialog._tabs.tabText(2) == "Speech-to-Text"


# ═══════════════════════════════════════════════════════════════════
#  Enabled Models — tree widget on pi Backend tab
# ═══════════════════════════════════════════════════════════════════


class TestEnabledModels:
    """Verify the Enabled Models group box on the pi Backend tab."""

    def test_enabled_models_group_exists(self, dialog):
        """The Enabled Models QGroupBox should exist."""
        assert hasattr(dialog, "_models_tree")
        assert dialog._models_tree is not None

    def test_all_models_in_tree(self, dialog):
        """All available models should appear in the tree."""
        total = 0
        for i in range(dialog._models_tree.topLevelItemCount()):
            total += dialog._models_tree.topLevelItem(i).childCount()
        assert total == 4

    def test_initial_check_state_from_settings(self, dialog):
        """Models in enabledModels should be initially checked."""
        from PySide6.QtCore import Qt as _Qt
        checked = set()
        for i in range(dialog._models_tree.topLevelItemCount()):
            prov = dialog._models_tree.topLevelItem(i)
            for j in range(prov.childCount()):
                child = prov.child(j)
                data = child.data(0, _Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict) or data.get("kind") != "model":
                    continue
                if child.checkState(0) == _Qt.CheckState.Checked:
                    checked.add(data["id"])
        assert checked == {"deepseek-v4-flash", "qwythos-abliterated"}

    def test_apply_writes_enabled_models(self, dialog, pi_settings):
        """_apply() should write checked models to settings.json."""
        from PySide6.QtCore import Qt as _Qt
        pi_path, _, _ = pi_settings

        for i in range(dialog._models_tree.topLevelItemCount()):
            prov = dialog._models_tree.topLevelItem(i)
            for j in range(prov.childCount()):
                child = prov.child(j)
                data = child.data(0, _Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict) or data.get("kind") != "model":
                    continue
                if data["id"] == "deepseek-v4-pro":
                    child.setCheckState(0, _Qt.CheckState.Checked)
                if data["id"] == "deepseek-v4-flash":
                    child.setCheckState(0, _Qt.CheckState.Unchecked)

        dialog._apply()

        saved = json.loads(pi_path.read_text())
        enabled = saved.get("enabledModels", [])
        assert "deepseek-v4-pro" in enabled
        assert "deepseek-v4-flash" not in enabled
        assert "qwythos-abliterated" in enabled

    def test_apply_removes_all_when_none_checked(self, dialog, pi_settings):
        """Empty enabledModels when nothing checked."""
        from PySide6.QtCore import Qt as _Qt
        pi_path, _, _ = pi_settings

        for i in range(dialog._models_tree.topLevelItemCount()):
            prov = dialog._models_tree.topLevelItem(i)
            for j in range(prov.childCount()):
                child = prov.child(j)
                data = child.data(0, _Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict) or data.get("kind") != "model":
                    continue
                child.setCheckState(0, _Qt.CheckState.Unchecked)

        dialog._apply()
        saved = json.loads(pi_path.read_text())
        assert saved.get("enabledModels") == []

    def test_provider_groups_exist(self, dialog):
        """Models should be grouped by provider headers."""
        providers = set()
        for i in range(dialog._models_tree.topLevelItemCount()):
            prov = dialog._models_tree.topLevelItem(i)
            providers.add(prov.text(0))
        assert "deepseek" in providers
        assert "llama-cpp" in providers
        assert "test" in providers


# ═══════════════════════════════════════════════════════════════════
#  Compaction — per-model overrides
# ═══════════════════════════════════════════════════════════════════


class TestCompactionOverrides:
    """compaction.modelOverrides: render, edit, and write back."""

    def _dialog_with_overrides(self, chat_renderer, pi_settings, compaction=None):
        from ui.settings_dialog import SettingsDialog

        pi_path, cfg, models = pi_settings
        cfg = dict(cfg)
        cfg["compaction"] = compaction if compaction is not None else {
            "enabled": True,
            "reserveTokens": 19661,
            "keepRecentTokens": 13107,
            "modelOverrides": {
                "deepseek/deepseek-v4-flash": {
                    "reserveTokens": 50000,
                    "keepRecentTokens": 250000,
                },
            },
        }
        pi_path.write_text(json.dumps(cfg))

        dlg = SettingsDialog(
            chat=chat_renderer,
            available_models=models,
            bridge_config_dir="",
            stt_backend=None,
        )
        return dlg, pi_path

    def test_renders_stored_override(self, chat_renderer, pi_settings):
        """A stored override appears as one row with its two values."""
        dlg, _ = self._dialog_with_overrides(chat_renderer, pi_settings)
        try:
            assert dlg._ov_table.rowCount() == 1
            combo = dlg._ov_table.cellWidget(0, 0)
            assert combo.currentData() == "deepseek/deepseek-v4-flash"
            assert dlg._ov_table.cellWidget(0, 1).value() == 50000
            assert dlg._ov_table.cellWidget(0, 2).value() == 250000
        finally:
            dlg.close()

    def test_add_remove_and_save(self, chat_renderer, pi_settings):
        """Editing the table rewrites modelOverrides and nothing else."""
        dlg, pi_path = self._dialog_with_overrides(chat_renderer, pi_settings)
        try:
            dlg._add_override_row("deepseek/deepseek-v4-pro", 64000, 100000)
            dlg._ov_table.setCurrentCell(0, 0)
            dlg._on_override_remove()
            assert dlg._ov_table.rowCount() == 1

            dlg._apply()
            saved = json.loads(pi_path.read_text())
            assert saved["compaction"]["modelOverrides"] == {
                "deepseek/deepseek-v4-pro": {
                    "reserveTokens": 64000,
                    "keepRecentTokens": 100000,
                },
            }
            # the global values and the other keys are untouched
            assert saved["compaction"]["reserveTokens"] == 19661
            assert saved["compaction"]["keepRecentTokens"] == 13107
            assert saved["compaction"]["enabled"] is True
            assert saved["theme"] == "light"  # untouched keys keep their value
        finally:
            dlg.close()

    def test_removing_all_drops_the_key(self, chat_renderer, pi_settings):
        """No rows means no modelOverrides key, not an empty dict."""
        dlg, pi_path = self._dialog_with_overrides(chat_renderer, pi_settings)
        try:
            dlg._ov_table.setCurrentCell(0, 0)
            dlg._on_override_remove()
            dlg._apply()
            saved = json.loads(pi_path.read_text())
            assert "modelOverrides" not in saved["compaction"]
        finally:
            dlg.close()

    def test_unlisted_model_entry_is_kept(self, chat_renderer, pi_settings):
        """An override for a model that is not in the catalog survives a save."""
        dlg, pi_path = self._dialog_with_overrides(
            chat_renderer,
            pi_settings,
            compaction={"modelOverrides": {"ghost/model": {"reserveTokens": 70000}}},
        )
        try:
            assert dlg._ov_table.rowCount() == 1
            assert dlg._ov_table.cellWidget(0, 0).currentData() == "ghost/model"
            dlg._apply()
            saved = json.loads(pi_path.read_text())
            assert saved["compaction"]["modelOverrides"]["ghost/model"] == {
                "reserveTokens": 70000,
                # omitted in the file, so it takes the global default on save
                "keepRecentTokens": 20000,
            }
        finally:
            dlg.close()


# ═══════════════════════════════════════════════════════════════════
#  Pricing tab
# ═══════════════════════════════════════════════════════════════════


class TestPricingTab:
    def _models_item(self, dialog, model_id):
        for i in range(dialog._pricing_models_list.count()):
            it = dialog._pricing_models_list.item(i)
            if it.data(_Qt.ItemDataRole.UserRole) == model_id:
                return it
        raise AssertionError(f"model {model_id!r} not in list")

    def test_tab_exists(self, dialog):
        """Pricing tab should be present with a schedule tree."""
        assert dialog._tabs.tabText(4) == "Pricing"
        assert dialog._pricing_tree is not None

    def test_starts_empty(self, dialog):
        """No schedules → empty tree and disabled editor."""
        assert dialog._pricing_schedules == []
        assert dialog._pricing_tree.topLevelItemCount() == 0
        assert dialog._pricing_models_list.isEnabled() is False

    def test_add_table_seeds_deepseek_defaults(self, dialog):
        """Adding a table seeds DeepSeek's default peak windows."""
        dialog._on_pricing_add()
        assert len(dialog._pricing_schedules) == 1
        s = dialog._pricing_schedules[0]
        assert [(w.start, w.end) for w in s.windows] == [(1, 4), (6, 10)]
        assert dialog._pricing_windows_edit.text() == "01-04, 06-10"
        assert dialog._pricing_tree.topLevelItemCount() == 1
        assert dialog._pricing_models_list.isEnabled() is True

    def test_checking_model_assigns_to_schedule(self, dialog):
        """Checking a model adds it to the selected schedule."""
        dialog._on_pricing_add()
        item = self._models_item(dialog, "deepseek-v4-pro")
        item.setCheckState(_Qt.CheckState.Checked)
        assert "deepseek-v4-pro" in dialog._pricing_schedules[0].models
        # tree label reflects the model name
        assert "DeepSeek V4 Pro" in dialog._pricing_tree.topLevelItem(0).text(0)

    def test_unchecking_model_removes(self, dialog):
        """Unchecking a model removes it from the schedule."""
        dialog._on_pricing_add()
        item = self._models_item(dialog, "test-model")
        item.setCheckState(_Qt.CheckState.Checked)
        item.setCheckState(_Qt.CheckState.Unchecked)
        assert "test-model" not in dialog._pricing_schedules[0].models

    def test_model_only_in_one_table(self, dialog):
        """Checking a model in table B moves it out of table A."""
        dialog._on_pricing_add()          # table 0
        dialog._on_pricing_add()          # table 1 (now selected)
        item = self._models_item(dialog, "deepseek-v4-pro")
        item.setCheckState(_Qt.CheckState.Checked)   # in table 1
        # switch to table 0 and check the same model
        dialog._pricing_tree.setCurrentItem(
            dialog._pricing_tree.topLevelItem(0)
        )
        dialog._on_pricing_selection()
        item2 = self._models_item(dialog, "deepseek-v4-pro")
        item2.setCheckState(_Qt.CheckState.Checked)
        assert "deepseek-v4-pro" in dialog._pricing_schedules[0].models
        assert "deepseek-v4-pro" not in dialog._pricing_schedules[1].models

    def test_windows_edit_valid(self, dialog):
        """Editing the window text updates the schedule."""
        dialog._on_pricing_add()
        dialog._pricing_windows_edit.setText("06-10, 01-04")
        dialog._on_pricing_windows_edited()
        s = dialog._pricing_schedules[0]
        assert [(w.start, w.end) for w in s.windows] == [(6, 10), (1, 4)]

    def test_windows_edit_invalid_keeps_text_and_value(self, dialog):
        """Bad input is flagged inline; the schedule keeps its last good value."""
        dialog._on_pricing_add()
        original = [(w.start, w.end) for w in dialog._pricing_schedules[0].windows]
        dialog._pricing_windows_edit.setText("nonsense")
        dialog._on_pricing_windows_edited()
        assert [(w.start, w.end) for w in dialog._pricing_schedules[0].windows] == original
        # The typed text survives, and the note says why nothing was saved.
        assert dialog._pricing_windows_edit.text() == "nonsense"
        assert "not saved" in dialog._pricing_windows_note.text()

    def test_windows_edit_recovers_after_invalid(self, dialog):
        """A later valid edit clears the warning and takes effect."""
        dialog._on_pricing_add()
        dialog._pricing_windows_edit.setText("nonsense")
        dialog._on_pricing_windows_edited()
        dialog._pricing_windows_edit.setText("02-05")
        dialog._on_pricing_windows_edited()
        s = dialog._pricing_schedules[0]
        assert [(w.start, w.end) for w in s.windows] == [(2, 5)]
        assert "not saved" not in dialog._pricing_windows_note.text()

    # ── weekdays ─────────────────────────────────────────────

    def _day_box(self, dialog, day):
        return dialog._pricing_day_checks[day]

    def test_add_table_ticks_every_day(self, dialog):
        """A new table behaves like every table did before weekday support."""
        dialog._on_pricing_add()
        from controller.peak_pricing import ALL_DAYS
        assert dialog._pricing_schedules[0].days == list(ALL_DAYS)
        assert all(b.isChecked() for b in dialog._pricing_day_checks)
        assert dialog._pricing_tree.topLevelItem(0).text(2) == "every day"

    def test_unchecking_weekend_updates_schedule_and_row(self, dialog):
        """The DeepSeek weekend case, through the UI."""
        dialog._on_pricing_add()
        for day in (5, 6):
            self._day_box(dialog, day).setChecked(False)
        assert dialog._pricing_schedules[0].days == [0, 1, 2, 3, 4]
        assert dialog._pricing_tree.topLevelItem(0).text(2) == "Mon–Fri"

    def test_quick_day_buttons(self, dialog):
        dialog._on_pricing_add()
        dialog._on_pricing_quick_days([0, 1, 2, 3, 4])
        assert dialog._pricing_schedules[0].days == [0, 1, 2, 3, 4]
        assert not self._day_box(dialog, 5).isChecked()
        dialog._on_pricing_quick_days(())
        assert dialog._pricing_schedules[0].days == []
        assert dialog._pricing_tree.topLevelItem(0).text(2) == "no days"
        assert all(not b.isChecked() for b in dialog._pricing_day_checks)

    def test_day_selection_survives_table_switch(self, dialog):
        dialog._on_pricing_add()
        dialog._on_pricing_add()
        self._day_box(dialog, 6).setChecked(False)   # table 1
        assert dialog._pricing_schedules[1].days == [0, 1, 2, 3, 4, 5]
        dialog._pricing_tree.setCurrentItem(
            dialog._pricing_tree.topLevelItem(0)
        )
        dialog._on_pricing_selection()
        assert all(b.isChecked() for b in dialog._pricing_day_checks)
        assert dialog._pricing_schedules[0].days == list(range(7))

    # ── model filter ─────────────────────────────────────────

    def test_filter_hides_non_matching_models(self, dialog):
        dialog._on_pricing_add()
        item = self._models_item(dialog, "deepseek-v4-pro")
        item.setCheckState(_Qt.CheckState.Checked)
        dialog._pricing_model_filter.setText("qwythos")
        assert item.isHidden() is True
        assert item.checkState() == _Qt.CheckState.Checked  # filter is a view
        dialog._pricing_model_filter.setText("")
        assert item.isHidden() is False

    def test_filter_matches_model_id(self, dialog):
        dialog._on_pricing_add()
        dialog._pricing_model_filter.setText("test-model")
        hidden = [
            dialog._pricing_models_list.item(i).isHidden()
            for i in range(dialog._pricing_models_list.count())
        ]
        assert hidden.count(False) == 1

    # ── status line ──────────────────────────────────────────

    def test_status_warns_when_table_is_unused(self, dialog):
        dialog._on_pricing_add()
        assert "unused" in dialog._pricing_status.text()

    def test_status_warns_when_never_peak(self, dialog):
        dialog._on_pricing_add()
        dialog._pricing_schedules[0].models.append("test-model")
        dialog._on_pricing_quick_days(())
        assert "never peak" in dialog._pricing_status.text()

    def test_status_reports_current_state(self, dialog, monkeypatch):
        """The status line evaluates the schedule at the current instant."""
        from datetime import datetime, timezone

        import ui.settings_dialog as sd

        # Wednesday 02:00 UTC — inside the (1,4) window on a peak day.
        monkeypatch.setattr(
            sd, "now_utc",
            lambda: datetime(2026, 1, 7, 2, 0, tzinfo=timezone.utc),
        )
        dialog._on_pricing_add()
        dialog._pricing_schedules[0].models.append("test-model")
        dialog._on_pricing_selection()
        assert dialog._pricing_status.text().startswith("Now: peak ")
        # Saturday is off-peak under the same windows.
        monkeypatch.setattr(
            sd, "now_utc",
            lambda: datetime(2026, 1, 10, 2, 0, tzinfo=timezone.utc),
        )
        dialog._on_pricing_selection()
        assert dialog._pricing_status.text().startswith("Now: peak ")
        dialog._on_pricing_quick_days([0, 1, 2, 3, 4])
        assert dialog._pricing_status.text().startswith("Now: off-peak ")

    def test_apply_saves_schedules(self, dialog):
        """_apply persists schedules to QSettings."""
        from controller.peak_pricing import load_schedules
        dialog._on_pricing_add()
        dialog._pricing_schedules[0].models.append("test-model")
        dialog._apply()
        saved = load_schedules(dialog._settings)
        assert any("test-model" in s.models for s in saved)


class TestApplyPaths:
    """"Close & Apply" and the window's X both save; Cancel is the discard."""

    @pytest.fixture
    def chat(self, qapp):
        from ui.chat_renderer import ChatRenderer

        renderer = ChatRenderer()
        yield renderer
        # Drain queued renders while the view still exists; a timer already
        # holding the bound method would otherwise fire into a deleted widget.
        qapp.processEvents()
        renderer.deleteLater()
        qapp.processEvents()

    def _dialog(self, chat, models):
        from ui.settings_dialog import SettingsDialog

        return SettingsDialog(chat, models, "", None)

    def test_the_window_x_applies_the_page_settings(self, qapp, chat, pi_settings):
        from PySide6.QtCore import QSettings

        dlg = self._dialog(chat, pi_settings[2])
        dlg._pg_spin.setValue(7)
        dlg._pd_spin.setValue(4)

        dlg.close()  # what a titlebar X does

        assert chat._page_size == 7
        assert chat._pages_displayed == 4
        s = QSettings("llm-thalamus", "llm-thalamus")
        assert int(s.value("renderer/page_size")) == 7

    def test_cancel_still_discards(self, qapp, chat, pi_settings):
        start = chat._page_size
        dlg = self._dialog(chat, pi_settings[2])
        dlg._pg_spin.setValue(start + 3)

        dlg.reject()

        assert chat._page_size == start

    def test_system_theme_is_stored_as_chosen(self, qapp, chat, tmp_path, pi_settings):
        import json

        dlg = self._dialog(chat, pi_settings[2])
        dlg._pi_settings_path = tmp_path / "settings.json"
        dlg._pi_settings_path.write_text("{}")
        index = dlg._theme_cb.findText("system")
        if index < 0:
            import pytest

            pytest.skip("no system entry in the theme box")
        dlg._theme_cb.setCurrentIndex(index)

        dlg._on_close()

        stored = json.loads(dlg._pi_settings_path.read_text())
        assert stored["theme"] == "system"
