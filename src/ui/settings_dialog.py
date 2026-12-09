"""SettingsDialog — unified settings dialog (Display + pi Backend + STT)."""

from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QSettings, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from controller.peak_pricing import (
    ALL_DAYS,
    DAY_NAMES,
    DEFAULT_PEAK_WINDOWS,
    PricingSchedule,
    PricingSlot,
    format_days,
    format_windows,
    is_peak,
    load_schedules,
    local_equivalents,
    now_utc,
    parse_windows,
    save_schedules,
)
from controller.stt import available_backends, get_backend, SttBackend
from ui.chat_renderer import ChatRenderer
from ui.theme import THEMES

# ── Coqui-TTS model URIs ─────────────────────────────────────────

_TTS_MODELS: list[str] = [
    "tts_models/en/ljspeech/tacotron2-DDC",
    "tts_models/en/ljspeech/glow-tts",
    "tts_models/en/ljspeech/vits",
    "tts_models/en/ljspeech/fast_pitch",
    "tts_models/en/ljspeech/tacotron2-DDC_ph",
    "tts_models/en/ljspeech/speedy-speech",
    "tts_models/en/ljspeech/tacotron2-DCA",
    "tts_models/en/ljspeech/overflow",
    "tts_models/en/ljspeech/neural_hmm",
    "tts_models/en/jenny/jenny",
    "tts_models/en/vctk/vits",
    "tts_models/en/vctk/fast_pitch",
    "tts_models/en/ek1/tacotron2",
    "tts_models/en/multi-dataset/tortoise-v2",
    "tts_models/multilingual/multi-dataset/xtts_v2",
    "tts_models/multilingual/multi-dataset/your_tts",
    "tts_models/multilingual/multi-dataset/bark",
    "tts_models/de/thorsten/tacotron2-DDC",
    "tts_models/de/thorsten/vits",
    "tts_models/fr/mai/tacotron2-DDC",
    "tts_models/es/mai/tacotron2-DDC",
]

# ── STT language codes (Whisper-supported subset) ─────────────────

_STT_LANGUAGES: list[tuple[str, str]] = [
    ("auto", "Auto-detect"),
    ("af", "Afrikaans"),
    ("ar", "Arabic"),
    ("de", "German"),
    ("en", "English"),
    ("es", "Spanish"),
    ("fr", "French"),
    ("it", "Italian"),
    ("ja", "Japanese"),
    ("ko", "Korean"),
    ("nl", "Dutch"),
    ("pl", "Polish"),
    ("pt", "Portuguese"),
    ("ru", "Russian"),
    ("sw", "Swahili"),
    ("tl", "Tagalog"),
    ("xh", "Xhosa"),
    ("zh", "Chinese"),
    ("zu", "Zulu"),
]

# ── Model capability descriptions ─────────────────────────────────

_STT_MODEL_INFO: dict[str, tuple[str, str]] = {
    "tiny":         ("~150 MB", "English only, low accuracy"),
    "tiny.en":      ("~150 MB", "English only"),
    "base":         ("~300 MB", "Good English, poor multi-language"),
    "base.en":      ("~300 MB", "English only, faster"),
    "small":        ("~1.5 GB", "Good multi-language"),
    "small.en":     ("~1.5 GB", "English only, good accuracy"),
    "medium":       ("~3 GB", "Very good multi-language"),
    "medium.en":    ("~3 GB", "English only, high accuracy"),
    "large":        ("~6 GB", "Best multi-language"),
    "large-v1":     ("~6 GB", "Best multi-language"),
    "large-v2":     ("~6 GB", "Best multi-language"),
    "large-v3":     ("~6 GB", "Best multi-language (recommended)"),
    "large-v3-turbo": ("~3 GB", "Best multi-language, faster"),
    "turbo":        ("~3 GB", "Best multi-language, faster"),
    "distil-large-v2":  ("~3 GB", "Good multi-language, fast"),
    "distil-large-v3":  ("~3 GB", "Good multi-language, fast"),
    "distil-large-v3.5":("~3 GB", "Good multi-language, fast"),
}


# ── Spin-row builder ──────────────────────────────────────────────


# pi validates these token ranges; the global controls and the per-model rows
# must agree, so they are stated once.
RESERVE_RANGE = (1024, 131072)
KEEP_RECENT_RANGE = (1024, 262144)


def _sr(label: str, cur: int, mn: int, mx: int) -> tuple[QHBoxLayout, QSpinBox]:
    """Build a labeled spin-row."""
    r = QHBoxLayout()
    r.addWidget(QLabel(label))
    sp = QSpinBox()
    sp.setRange(mn, mx)
    sp.setValue(cur)
    r.addWidget(sp)
    r.addStretch()
    return r, sp


# ═══════════════════════════════════════════════════════════════════
#  SettingsDialog
# ═══════════════════════════════════════════════════════════════════


class SettingsDialog(QDialog):
    """Unified settings dialog with Display, pi Backend, and STT tabs.

    Signals:
        restart_requested:  Emitted when pi needs to restart (config dir
                            changed or Backend tab was active).
    """

    restart_requested = Signal()

    def __init__(
        self,
        chat: ChatRenderer,
        available_models: list[dict],
        bridge_config_dir: str,
        stt_backend: SttBackend | None,
        default_tab: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(720, 600)
        self.setModal(True)

        self._chat = chat
        self._available_models = available_models
        self._stt_backend = stt_backend
        self._settings = QSettings("llm-thalamus", "llm-thalamus")
        self._pi_settings_path = Path.home() / ".pi" / "agent" / "settings.json"
        self._initial_cfg_dir = bridge_config_dir or ""

        self._build_ui(default_tab)

    # ── UI construction ──────────────────────────────────────────

    def _build_ui(self, default_tab: int) -> None:
        layout = QVBoxLayout(self)
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)

        self._build_display_tab()
        self._build_backend_tab()
        self._build_stt_tab()
        self._build_extensions_tab()
        self._build_pricing_tab()
        self._tabs.setCurrentIndex(default_tab)

        # ── Buttons ─────────────────────────────────────────────
        br = QHBoxLayout()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        apply_btn = QPushButton("Close && Apply")
        apply_btn.clicked.connect(self._on_close)
        br.addStretch()
        br.addWidget(cancel_btn)
        br.addWidget(apply_btn)
        layout.addLayout(br)

    # ── Tab 1: Display ──────────────────────────────────────────

    def _build_display_tab(self) -> None:
        pi_settings = self._read_pi_settings()

        disp = QWidget()
        dl = QVBoxLayout(disp)
        dl.setSpacing(8)

        # Theme
        self._theme_cb = QComboBox()
        self._theme_cb.addItems(["dark", "light", "system"])
        t = str(pi_settings.get("theme", "dark"))
        i = self._theme_cb.findText(t)
        if i >= 0:
            self._theme_cb.setCurrentIndex(i)
        r = QHBoxLayout()
        r.addWidget(QLabel("Theme:"))
        r.addWidget(self._theme_cb)
        r.addStretch()
        dl.addLayout(r)

        dl.addSpacing(8)
        # One page is on screen at a time; this is how much it may hold.  A
        # page ends wherever the budget runs out, so this - not a message
        # count - decides how much of the transcript one screen shows.
        pg_l, self._pg_spin = _sr(
            "Page size (KB):", self._chat._page_bytes // 1024, 64, 1536,
        )
        dl.addLayout(pg_l)

        dl.addStretch()
        self._tabs.addTab(disp, "Display")

    # ── Tab 2: pi Backend ───────────────────────────────────────

    def _build_backend_tab(self) -> None:
        pi_settings = self._read_pi_settings()

        bk = QWidget()
        bl = QVBoxLayout(bk)
        bl.setSpacing(8)

        # Provider
        self._prov_cb = QComboBox()
        self._prov_cb.setEditable(True)
        self._prov_cb.addItems(
            sorted(set(m.get("provider", "") for m in self._available_models))
        )
        v = str(pi_settings.get("defaultProvider", ""))
        if v:
            i = self._prov_cb.findText(v)
            self._prov_cb.setCurrentIndex(max(0, i))
        r = QHBoxLayout()
        r.addWidget(QLabel("Default provider:"))
        r.addWidget(self._prov_cb, 1)
        bl.addLayout(r)

        # Model
        self._mod_cb = QComboBox()
        self._mod_cb.setEditable(True)
        self._mod_cb.addItems(
            sorted(set(m.get("id", "") for m in self._available_models))
        )
        v = str(pi_settings.get("defaultModel", ""))
        if v:
            i = self._mod_cb.findText(v)
            self._mod_cb.setCurrentIndex(max(0, i))
        r = QHBoxLayout()
        r.addWidget(QLabel("Default model:"))
        r.addWidget(self._mod_cb, 1)
        bl.addLayout(r)

        # Thinking level
        self._tl_cb = QComboBox()
        self._tl_cb.addItems(["off", "minimal", "low", "medium", "high", "xhigh"])
        v = str(pi_settings.get("defaultThinkingLevel", "low"))
        i = self._tl_cb.findText(v)
        if i >= 0:
            self._tl_cb.setCurrentIndex(i)
        r = QHBoxLayout()
        r.addWidget(QLabel("Default thinking level:"))
        r.addWidget(self._tl_cb)
        r.addStretch()
        bl.addLayout(r)

        # Checkboxes
        self._hide_cb = QCheckBox("Hide thinking blocks")
        cur = int(self._settings.value("display/show_thinking", 1) or 1)
        self._hide_cb.setChecked(cur != 1)
        bl.addWidget(self._hide_cb)

        self._quiet_cb = QCheckBox("Quiet startup (skip wake-up header)")
        self._quiet_cb.setChecked(bool(pi_settings.get("quietStartup", False)))
        bl.addWidget(self._quiet_cb)

        # Project trust
        self._trust_cb = QComboBox()
        self._trust_cb.addItems(["ask", "always", "never"])
        v = str(pi_settings.get("defaultProjectTrust", "ask"))
        i = self._trust_cb.findText(v)
        if i >= 0:
            self._trust_cb.setCurrentIndex(i)
        r = QHBoxLayout()
        r.addWidget(QLabel("Default project trust:"))
        r.addWidget(self._trust_cb)
        r.addStretch()
        bl.addLayout(r)

        bl.addSpacing(12)

        # Compaction group
        cg = QGroupBox("Compaction")
        cl = QVBoxLayout(cg)
        comp = pi_settings.get("compaction", {})
        self._comp_en = QCheckBox("Enable auto-compaction")
        self._comp_en.setChecked(bool(comp.get("enabled", True)))
        cl.addWidget(self._comp_en)
        cr_l, self._cr_spin = _sr(
            "Reserve tokens:", int(comp.get("reserveTokens", 16384)), *RESERVE_RANGE,
        )
        cl.addLayout(cr_l)
        ck_l, self._ck_spin = _sr(
            "Keep recent tokens:", int(comp.get("keepRecentTokens", 20000)),
            *KEEP_RECENT_RANGE,
        )
        cl.addLayout(ck_l)

        # Per-model overrides — pi keys these by exact "provider/modelId" and
        # resolves each field separately against the ordinary values above.
        ov_title = QLabel("Per-model overrides")
        ov_font = ov_title.font()
        ov_font.setBold(True)
        ov_title.setFont(ov_font)
        cl.addWidget(ov_title)

        self._ov_table = QTableWidget(0, 3)
        self._ov_table.setHorizontalHeaderLabels(
            ["Model", "Reserve tokens", "Keep recent tokens"]
        )
        self._ov_table.verticalHeader().setVisible(False)
        self._ov_table.setMinimumHeight(90)
        self._ov_table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch
        )
        cl.addWidget(self._ov_table)

        ov_btns = QHBoxLayout()
        ov_add = QPushButton("Add model")
        ov_remove = QPushButton("Remove")
        ov_add.clicked.connect(lambda: self._add_override_row())
        ov_remove.clicked.connect(self._on_override_remove)
        ov_btns.addWidget(ov_add)
        ov_btns.addWidget(ov_remove)
        ov_btns.addStretch()
        cl.addLayout(ov_btns)

        overrides = comp.get("modelOverrides", {})
        if isinstance(overrides, dict):
            for model_key, spec in overrides.items():
                if not isinstance(spec, dict):
                    continue  # a malformed entry is skipped, never a crash
                self._add_override_row(
                    str(model_key),
                    spec.get("reserveTokens"),
                    spec.get("keepRecentTokens"),
                )

        bl.addWidget(cg)

        # Retry group
        rg = QGroupBox("Retry")
        rl = QVBoxLayout(rg)
        ret = pi_settings.get("retry", {})
        self._ret_en = QCheckBox("Enable auto-retry")
        self._ret_en.setChecked(bool(ret.get("enabled", True)))
        rl.addWidget(self._ret_en)
        rm_l, self._rm_spin = _sr(
            "Max retries:", int(ret.get("maxRetries", 3)), 0, 10,
        )
        rl.addLayout(rm_l)
        bl.addWidget(rg)

        # ── Enabled Models group ──────────────────────────────
        emg = QGroupBox("Enabled Models")
        eml = QVBoxLayout(emg)
        self._models_tree = QTreeWidget()
        self._models_tree.setHeaderHidden(True)
        self._models_tree.setIndentation(12)
        self._models_tree.setAnimated(True)
        self._models_tree.setStyleSheet(
            "QTreeWidget { border: 1px solid #ccc; }"
            "QTreeWidget::item { padding: 2px 4px; }"
        )

        enabled = set(pi_settings.get("enabledModels", []))
        by_provider: dict[str, list[dict]] = {}
        for m in self._available_models:
            pid = m.get("id", "")
            prov = m.get("provider", "?")
            name = m.get("name") or pid or "?"
            ctx = m.get("contextWindow", 0) or 0
            by_provider.setdefault(prov, []).append(
                {"id": pid, "name": name, "provider": prov, "contextWindow": ctx}
            )

        for prov in sorted(by_provider.keys(), key=str.lower):
            group = by_provider[prov]
            header = QTreeWidgetItem([prov])
            fnt = header.font(0)
            fnt.setBold(True)
            header.setFont(0, fnt)
            header.setFlags(
                header.flags()
                & ~Qt.ItemFlag.ItemIsUserCheckable
                & ~Qt.ItemFlag.ItemIsSelectable
            )
            header.setData(0, Qt.ItemDataRole.UserRole, {"kind": "provider"})
            self._models_tree.addTopLevelItem(header)

            for m in sorted(group, key=lambda x: x["name"].lower()):
                ctx_str = self._ctx_k(m.get("contextWindow", 0))
                label = f"  {m['name']}  ({ctx_str} ctx)"
                item = QTreeWidgetItem([label])
                item.setFlags(
                    item.flags() | Qt.ItemFlag.ItemIsUserCheckable
                )
                item.setCheckState(
                    0,
                    Qt.CheckState.Checked
                    if m["id"] in enabled
                    else Qt.CheckState.Unchecked,
                )
                item.setData(
                    0,
                    Qt.ItemDataRole.UserRole,
                    {"kind": "model", "id": m["id"], "provider": m["provider"]},
                )
                header.addChild(item)

        for i in range(self._models_tree.topLevelItemCount()):
            self._models_tree.expandItem(self._models_tree.topLevelItem(i))

        eml.addWidget(self._models_tree)
        bl.addWidget(emg)

        # ── pi Config directory ────────────────────────────────
        cfg_group = QGroupBox("pi Config")
        cfg_layout = QVBoxLayout(cfg_group)

        local_cfg = str(
            Path(__file__).resolve().parent.parent.parent
            / "resources" / "pi-config"
        )

        self._cfg_default = QRadioButton("Default (~/.pi/agent/)")
        self._cfg_local = QRadioButton("Local (shipped pi-config)")
        self._cfg_custom = QRadioButton("Custom:")
        self._cfg_custom_path = QLineEdit()
        self._cfg_custom_path.setPlaceholderText("/path/to/pi-config")
        cfg_browse = QPushButton("Browse...")

        if not self._initial_cfg_dir or self._initial_cfg_dir == local_cfg:
            self._cfg_default.setChecked(not self._initial_cfg_dir)
            self._cfg_local.setChecked(self._initial_cfg_dir == local_cfg)
        else:
            self._cfg_custom.setChecked(True)
            self._cfg_custom_path.setText(self._initial_cfg_dir)

        cfg_layout.addWidget(self._cfg_default)
        cfg_layout.addWidget(self._cfg_local)
        custom_row = QHBoxLayout()
        custom_row.addWidget(self._cfg_custom)
        custom_row.addWidget(self._cfg_custom_path, 1)
        custom_row.addWidget(cfg_browse)
        cfg_layout.addLayout(custom_row)

        cfg_browse.clicked.connect(
            lambda: self._cfg_custom_path.setText(
                QFileDialog.getExistingDirectory(self, "Select pi config directory")
                or self._cfg_custom_path.text()
            )
        )

        self._cfg_default.toggled.connect(self._on_cfg_changed)
        self._cfg_local.toggled.connect(self._on_cfg_changed)
        self._cfg_custom_path.textChanged.connect(self._on_cfg_changed)

        bl.addWidget(cfg_group)
        bl.addStretch()
        # Wrap the backend tab in a scroll area so the window can shrink
        # while keeping all backend settings accessible.
        scroll = QScrollArea()
        scroll.setWidget(bk)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._tabs.addTab(scroll, "pi Backend")

    # ── Tab 3: Speech-to-Text ───────────────────────────────────

    def _build_stt_tab(self) -> None:
        stt_w = QWidget()
        stt_layout = QVBoxLayout(stt_w)
        stt_layout.setSpacing(8)

        backend = self._stt_backend
        available = backend is not None

        status_label = QLabel()
        if available:
            status_label.setText(
                f"Backend: {backend.name} (\u2713 available)"
            )
            status_label.setStyleSheet("color: #4caf50;")
        else:
            status_label.setText(
                "STT backend: not installed. "
                "Install python-faster-whisper to enable speech-to-text."
            )
            status_label.setStyleSheet("color: #f44336;")
            status_label.setWordWrap(True)
        stt_layout.addWidget(status_label)

        if not available:
            stt_layout.addStretch()
            self._tabs.addTab(stt_w, "Speech-to-Text")
            return

        # ── Model row ──────────────────────────────────────────
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel("Model:"))

        self._stt_model_cb = QComboBox()
        self._stt_model_cb.addItems(backend.available_models())
        saved_model = self._settings.value("stt/model", "base")
        idx = self._stt_model_cb.findText(str(saved_model))
        if idx >= 0:
            self._stt_model_cb.setCurrentIndex(idx)
        model_row.addWidget(self._stt_model_cb, 1)

        stt_download_btn = QPushButton("Download")
        stt_delete_btn = QPushButton("Delete")
        stt_delete_btn.setEnabled(False)
        model_row.addWidget(stt_download_btn)
        model_row.addWidget(stt_delete_btn)
        stt_layout.addLayout(model_row)

        # ── Cache info ─────────────────────────────────────────
        cache_group = QGroupBox("Model Cache")
        cache_layout = QVBoxLayout(cache_group)

        self._stt_cache_loc = QLabel()
        self._stt_cache_size = QLabel()
        self._stt_models_table = QLabel()
        self._stt_models_table.setWordWrap(True)
        self._stt_models_table.setTextFormat(Qt.PlainText)

        cache_layout.addWidget(self._stt_cache_loc)
        cache_layout.addWidget(self._stt_cache_size)
        cache_layout.addWidget(self._stt_models_table)
        stt_layout.addWidget(cache_group)

        # ── Recording mode ─────────────────────────────────────
        rec_row = QHBoxLayout()
        rec_row.addWidget(QLabel("Recording mode:"))
        self._stt_rec_cb = QComboBox()
        self._stt_rec_cb.addItems(["Push-to-talk", "Dialog"])
        saved_mode = self._settings.value("stt/recording_mode", "Push-to-talk")
        idx2 = self._stt_rec_cb.findText(str(saved_mode))
        if idx2 >= 0:
            self._stt_rec_cb.setCurrentIndex(idx2)
        rec_row.addWidget(self._stt_rec_cb)
        rec_row.addStretch()
        stt_layout.addLayout(rec_row)

        # ── Voice mode ─────────────────────────────────────
        voice_row = QHBoxLayout()
        voice_row.addWidget(QLabel("Voice mode:"))
        self._stt_voice_cb = QComboBox()
        self._stt_voice_cb.addItems(["STT", "Direct"])
        saved_voice = self._settings.value("stt/voice_mode", "stt")
        iv = self._stt_voice_cb.findText(str(saved_voice).capitalize())
        if iv >= 0:
            self._stt_voice_cb.setCurrentIndex(iv)
        voice_row.addWidget(self._stt_voice_cb)
        voice_row.addStretch()
        stt_layout.addLayout(voice_row)

        # ── Task ───────────────────────────────────────────────
        task_row = QHBoxLayout()
        task_row.addWidget(QLabel("Task:"))
        self._stt_task_cb = QComboBox()
        self._stt_task_cb.addItems(["Transcribe", "Translate to English"])
        saved_task = self._settings.value("stt/task", "Transcribe")
        i3 = self._stt_task_cb.findText(str(saved_task))
        if i3 >= 0:
            self._stt_task_cb.setCurrentIndex(i3)
        task_row.addWidget(self._stt_task_cb)
        task_row.addStretch()
        stt_layout.addLayout(task_row)

        # ── Language ───────────────────────────────────────────
        lang_row = QHBoxLayout()
        lang_row.addWidget(QLabel("Language:"))
        self._stt_lang_cb = QComboBox()
        for code, label in _STT_LANGUAGES:
            self._stt_lang_cb.addItem(
                f"{label} ({code})" if code != "auto" else label, code
            )
        saved_lang = self._settings.value("stt/language", "auto")
        li = self._stt_lang_cb.findData(str(saved_lang))
        if li >= 0:
            self._stt_lang_cb.setCurrentIndex(li)
        self._stt_lang_cb.setToolTip(
            "Set the spoken language for better accuracy.\n"
            "'Auto-detect' lets Whisper guess the language.\n"
            "Picking the right language improves results, \n"
            "especially with smaller models."
        )
        lang_row.addWidget(self._stt_lang_cb)
        lang_row.addStretch()
        stt_layout.addLayout(lang_row)

        # ── Model info label ───────────────────────────────────
        self._stt_info_label = QLabel("")
        self._stt_info_label.setWordWrap(True)
        self._stt_info_label.setStyleSheet(
            "color: var(--meta-text, #888); font-size: 10px; padding: 4px 0;"
        )
        stt_layout.addWidget(self._stt_info_label)

        self._stt_model_cb.currentTextChanged.connect(self._update_stt_model_info)
        self._update_stt_model_info()

        # ── Wire buttons ───────────────────────────────────────
        self._stt_model_cb.currentTextChanged.connect(self._on_stt_model_changed)
        stt_download_btn.clicked.connect(self._on_stt_download)
        stt_delete_btn.clicked.connect(self._on_stt_delete)

        self._stt_download_btn = stt_download_btn
        self._stt_delete_btn = stt_delete_btn

        # ── Populate cache info ────────────────────────────────
        self._refresh_stt_cache()

        stt_layout.addStretch()
        self._tabs.addTab(stt_w, "Speech-to-Text")

    # ── Tab 4: Tool Extensions ────────────────────────────────

    def _build_extensions_tab(self) -> None:
        pi_settings = self._read_pi_settings()
        ext = pi_settings  # flat keys, same pattern as other tabs

        ext_w = QWidget()
        el = QVBoxLayout(ext_w)
        el.setSpacing(8)

        self._sdxl_model = self._path_row(
            el, "SDXL model path:",
            ext.get("sdxl_model_path", "/home/evert/models/sdxl-base"),
            directory=True,
        )
        self._sd15_model = self._path_row(
            el, "SD 1.5 model path:",
            ext.get("sd15_model_path", "/home/evert/models/sd15"),
            directory=True,
        )
        self._img_out = self._path_row(
            el, "Image output directory:",
            ext.get("image_output_dir", "/home/evert/Pictures/Stable Diffusion"),
            directory=True,
        )
        self._voice_sample = self._path_row(
            el, "TTS voice sample (WAV):",
            ext.get("voice_sample_path",
                    "/home/evert/Videos/Own/Projects/2026/Voice_Sample2.wav"),
            directory=False,
        )
        self._tts_out = self._path_row(
            el, "TTS output directory:",
            ext.get("tts_output_dir", "/tmp"),
            directory=True,
        )

        # ── TTS model URIs ─────────────────────────────────────
        note = QLabel(
            "Models download on first use (~1–6 GB each). "
            "Click ‘Scan cached’ to see which are ready."
        )
        note.setWordWrap(True)
        note.setStyleSheet(
            "color: var(--meta-text, #888); font-size: 10px; padding: 2px 0;"
        )
        el.addWidget(note)

        self._tts_direct_model = QComboBox()
        self._model_combo(el, "TTS direct model:", self._tts_direct_model,
                          button=("Scan cached", self._on_scan_tts_models))

        # Initial default values
        self._tts_direct_model.addItems(_TTS_MODELS)
        self._tts_direct_model.setCurrentText(
            ext.get("tts_direct_model", "tts_models/en/ljspeech/tacotron2-DDC")
        )

        el.addStretch()
        self._tabs.addTab(ext_w, "Tool Extensions")

    # ── Tab 5: Pricing ────────────────────────────────────────

    def _build_pricing_tab(self) -> None:
        self._pricing_schedules = load_schedules(self._settings)

        pw = QWidget()
        pl = QVBoxLayout(pw)
        pl.setSpacing(8)

        # ── Schedules: one row per table ──────────────────────
        head = QHBoxLayout()
        head.addWidget(QLabel("Schedules"))
        head.addStretch()
        add_btn = QPushButton("Add")
        add_btn.clicked.connect(self._on_pricing_add)
        rm_btn = QPushButton("Remove")
        rm_btn.clicked.connect(self._on_pricing_remove)
        head.addWidget(add_btn)
        head.addWidget(rm_btn)
        pl.addLayout(head)

        self._pricing_tree = QTreeWidget()
        self._pricing_tree.setHeaderLabels(
            ["Models", "Peak windows (UTC)", "Days"]
        )
        self._pricing_tree.setColumnCount(3)
        self._pricing_tree.setRootIsDecorated(False)  # a flat list of tables
        # Fixed height: the editor's fields must stay on screen in a
        # dialog that is only so tall.
        self._pricing_tree.setFixedHeight(140)
        header = self._pricing_tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        self._pricing_tree.itemSelectionChanged.connect(
            self._on_pricing_selection
        )
        pl.addWidget(self._pricing_tree)

        # ── Editor for the selected table ─────────────────────
        self._pricing_group = QGroupBox("Selected table")
        gl = QVBoxLayout(self._pricing_group)

        wr = QHBoxLayout()
        wr.addWidget(QLabel("Peak windows (UTC):"))
        self._pricing_windows_edit = QLineEdit()
        self._pricing_windows_edit.editingFinished.connect(
            self._on_pricing_windows_edited
        )
        wr.addWidget(self._pricing_windows_edit, 1)
        gl.addLayout(wr)

        self._pricing_windows_note = QLabel("")
        self._pricing_windows_note.setWordWrap(True)
        gl.addWidget(self._pricing_windows_note)

        gl.addWidget(QLabel("Days (UTC):"))
        dr = QHBoxLayout()
        self._pricing_day_checks: list[QCheckBox] = []
        for day, name in enumerate(DAY_NAMES):
            box = QCheckBox(name)
            box.toggled.connect(self._on_pricing_day_toggled)
            dr.addWidget(box)
            self._pricing_day_checks.append(box)
        dr.addSpacing(12)
        for label, days in (
            ("Weekdays", range(5)),
            ("Every day", ALL_DAYS),
            ("None", ()),
        ):
            btn = QPushButton(label)
            btn.clicked.connect(
                partial(self._on_pricing_quick_days, tuple(days))
            )
            dr.addWidget(btn)
        dr.addStretch()
        gl.addLayout(dr)

        gl.addWidget(QLabel("Models:"))
        self._pricing_model_filter = QLineEdit()
        self._pricing_model_filter.setPlaceholderText("Filter models…")
        self._pricing_model_filter.textChanged.connect(
            self._filter_pricing_models
        )
        gl.addWidget(self._pricing_model_filter)

        self._pricing_models_list = QListWidget()
        self._pricing_models_list.setFixedHeight(160)
        self._pricing_models_list.itemChanged.connect(
            self._on_pricing_model_toggled
        )
        self._populate_models_list()
        gl.addWidget(self._pricing_models_list)

        pl.addWidget(self._pricing_group)

        # Outside the group: the group is disabled when no table is selected.
        self._pricing_status = QLabel("")
        self._pricing_status.setWordWrap(True)
        pl.addWidget(self._pricing_status)
        pl.addStretch()

        self._populate_pricing_tree()
        self._tabs.addTab(pw, "Pricing")

    # ── Pricing helpers ───────────────────────────────────────

    def _sync_day_checks(self, days) -> None:
        for day, box in enumerate(self._pricing_day_checks):
            box.blockSignals(True)
            box.setChecked(day in days)
            box.blockSignals(False)

    def _on_pricing_day_toggled(self) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            return
        self._pricing_schedules[idx].days = [
            day for day, box in enumerate(self._pricing_day_checks)
            if box.isChecked()
        ]
        self._populate_pricing_tree()

    def _on_pricing_quick_days(self, days, _checked: bool = False) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            return
        self._pricing_schedules[idx].days = [
            d for d in ALL_DAYS if d in days
        ]
        self._populate_pricing_tree()

    def _filter_pricing_models(self, text: str) -> None:
        needle = text.strip().lower()
        for i in range(self._pricing_models_list.count()):
            item = self._pricing_models_list.item(i)
            model_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
            hit = needle in item.text().lower() or needle in model_id.lower()
            item.setHidden(bool(needle) and not hit)

    def _set_windows_note(self, text: str, warn: bool = False) -> None:
        self._pricing_windows_note.setText(text)
        self._pricing_windows_note.setStyleSheet(
            "color: #f44336; font-size: 12px;"
            if warn
            else "color: var(--meta-text, #888); font-size: 12px;"
        )
        self._pricing_windows_edit.setStyleSheet(
            "border: 1px solid #f44336;" if warn else ""
        )

    def _update_pricing_status(self, schedule) -> None:
        """Say what the selected table does right now."""
        if schedule is None:
            self._pricing_status.setText("")
            return
        warn = False
        if not schedule.models:
            text = "No models selected — this table is unused."
            warn = True
        elif not schedule.days:
            text = "Now: never peak (no days ticked)."
            warn = True
        elif not schedule.windows:
            text = "Now: never peak (no peak windows)."
            warn = True
        else:
            now = now_utc()
            local = now.astimezone()
            state = "peak" if is_peak(schedule, now) else "off-peak"
            text = (
                f"Now: {state} · local "
                f"{', '.join(local_equivalents(schedule))} · "
                f"{local:%a %H:%M} {local.tzname()}"
            )
        self._pricing_status.setText(text)
        self._pricing_status.setStyleSheet(
            "color: #f44336; font-size: 13px; padding: 2px 0;"
            if warn
            else "color: var(--meta-text, #888); font-size: 13px; "
                 "padding: 2px 0;"
        )

    def _selected_pricing_index(self) -> int | None:
        item = self._pricing_tree.currentItem()
        while item is not None and item.parent() is not None:
            item = item.parent()
        if item is None:
            return None
        data = item.data(0, Qt.ItemDataRole.UserRole)
        return data if isinstance(data, int) else None

    def _names_for_ids(self, ids: list[str]) -> list[str]:
        by_id = {
            m.get("id", ""): (m.get("name") or m.get("id") or "?")
            for m in self._available_models
        }
        return [by_id.get(i, i) for i in ids]

    def _populate_pricing_tree(self) -> None:
        prev = self._selected_pricing_index()
        self._pricing_tree.blockSignals(True)
        self._pricing_tree.clear()
        for i, s in enumerate(self._pricing_schedules):
            names = ", ".join(self._names_for_ids(s.models))
            windows = format_windows(s.windows) if s.windows else "—"
            top = QTreeWidgetItem([
                names or "(no models — never matched)",
                windows,
                format_days(s.days),
            ])
            top.setData(0, Qt.ItemDataRole.UserRole, i)
            self._pricing_tree.addTopLevelItem(top)
        self._pricing_tree.blockSignals(False)
        if self._pricing_tree.topLevelItemCount():
            target = (
                prev
                if prev is not None
                and 0 <= prev < self._pricing_tree.topLevelItemCount()
                else 0
            )
            self._pricing_tree.setCurrentItem(
                self._pricing_tree.topLevelItem(target)
            )
        self._on_pricing_selection()

    def _populate_models_list(self) -> None:
        self._pricing_models_list.blockSignals(True)
        self._pricing_models_list.clear()
        for m in self._available_models:
            mid = m.get("id", "")
            name = m.get("name") or mid or "?"
            prov = m.get("provider", "")
            label = f"{name} ({prov})" if prov else name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, mid)
            item.setToolTip(mid)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self._pricing_models_list.addItem(item)
        self._pricing_models_list.blockSignals(False)

    def _sync_models_checkboxes(self, schedule) -> None:
        self._pricing_models_list.blockSignals(True)
        for i in range(self._pricing_models_list.count()):
            item = self._pricing_models_list.item(i)
            mid = item.data(Qt.ItemDataRole.UserRole)
            item.setCheckState(
                Qt.CheckState.Checked
                if mid in schedule.models
                else Qt.CheckState.Unchecked
            )
        self._pricing_models_list.blockSignals(False)

    def _on_pricing_selection(self) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            self._pricing_group.setEnabled(False)
            self._pricing_windows_edit.setText("")
            self._set_windows_note("")
            self._sync_day_checks(())
            self._update_pricing_status(None)
            return
        schedule = self._pricing_schedules[idx]
        self._pricing_group.setEnabled(True)
        self._sync_models_checkboxes(schedule)
        self._sync_day_checks(schedule.days)
        self._pricing_windows_edit.setText(format_windows(schedule.windows))
        self._set_windows_note(
            "Format: HH-HH, comma separated — e.g. 01-04, 06-10. "
            "Start is inclusive, end is exclusive."
        )
        self._update_pricing_status(schedule)

    def _on_pricing_model_toggled(self, item: QListWidgetItem) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            return
        schedule = self._pricing_schedules[idx]
        mid = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            # A model belongs to at most one schedule.
            for other in self._pricing_schedules:
                if other is not schedule and mid in other.models:
                    other.models.remove(mid)
            if mid not in schedule.models:
                schedule.models.append(mid)
        elif mid in schedule.models:
            schedule.models.remove(mid)
        self._populate_pricing_tree()

    def _on_pricing_windows_edited(self) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            return
        text = self._pricing_windows_edit.text().strip()
        if not text:
            self._pricing_schedules[idx].windows = []
            self._set_windows_note("")
            self._populate_pricing_tree()
            return
        try:
            windows = parse_windows(text)
        except ValueError as exc:
            # Keep what was typed; the schedule keeps its last good value.
            self._set_windows_note(
                f"⚠ {exc} — not saved. The table still uses the previous "
                f"value.",
                warn=True,
            )
            return
        self._set_windows_note(
            "Format: HH-HH, comma separated — e.g. 01-04, 06-10. "
            "Start is inclusive, end is exclusive."
        )
        self._pricing_schedules[idx].windows = windows
        self._populate_pricing_tree()

    def _on_pricing_add(self) -> None:
        schedule = PricingSchedule(
            windows=[PricingSlot(*w) for w in DEFAULT_PEAK_WINDOWS]
        )
        self._pricing_schedules.append(schedule)
        self._populate_pricing_tree()
        last = self._pricing_tree.topLevelItemCount() - 1
        self._pricing_tree.setCurrentItem(self._pricing_tree.topLevelItem(last))
        self._on_pricing_selection()

    def _on_pricing_remove(self) -> None:
        idx = self._selected_pricing_index()
        if idx is None or not (0 <= idx < len(self._pricing_schedules)):
            return
        del self._pricing_schedules[idx]
        self._populate_pricing_tree()
    def _model_combo(self, layout: QVBoxLayout, label: str, cb: QComboBox,
                       button: tuple[str, callable] | None = None) -> None:
        """Build a labeled editable model combobox row, with optional button."""
        cb.setEditable(True)
        r = QHBoxLayout()
        r.addWidget(QLabel(label))
        r.addWidget(cb, 1)
        if button:
            btn = QPushButton(button[0])
            btn.clicked.connect(button[1])
            r.addWidget(btn)
        layout.addLayout(r)

    # ── TTS model scanning ────────────────────────────────────

    def _on_scan_tts_models(self) -> None:
        """Query coqui-tts for all models and mark which are cached."""
        import subprocess
        script = str(
            Path.home() / ".pi" / "agent" / "extensions" / "bin" / "tts_models.py"
        )
        try:
            result = subprocess.run(
                ["/opt/coqui-tts/venv/bin/python3", script],
                capture_output=True, text=True, timeout=30,
            )
            data = json.loads(result.stdout)
        except Exception:
            QMessageBox.warning(self, "Scan Error",
                                "Could not query coqui-tts models.")
            return

        # Build sorted list: cached first, then uncached, all with indicators
        cached = [m for m, v in data.items() if v]
        uncached = [m for m, v in data.items() if not v]
        cached.sort()
        uncached.sort()

        labels = {
            m: f"{m}  \u2713" if v else m
            for m, v in data.items()
        }
        all_models = cached + uncached
        items = [labels[m] for m in all_models]

        # Update the direct-model combo preserving current selection
        combo = self._tts_direct_model
        current = combo.currentText()
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(items)
        i = combo.findText(labels.get(current, current))
        if i < 0:
            i = combo.findText(current)
        if i >= 0:
            combo.setCurrentIndex(i)
        else:
            combo.setCurrentText(current)
        combo.blockSignals(False)

    def _path_row(
        self, layout: QVBoxLayout, label: str, default: str, directory: bool
    ) -> QLineEdit:
        """Build a labeled path row with Browse button."""
        row = QHBoxLayout()
        row.addWidget(QLabel(label))
        le = QLineEdit(default)
        row.addWidget(le, 1)
        btn = QPushButton("Browse...")
        if directory:
            btn.clicked.connect(
                lambda: le.setText(
                    QFileDialog.getExistingDirectory(self, f"Select {label}")
                    or le.text()
                )
            )
        else:
            btn.clicked.connect(
                lambda: le.setText(
                    QFileDialog.getOpenFileName(
                        self, f"Select {label}", "", "Audio (*.wav)"
                    )[0] or le.text()
                )
            )
        row.addWidget(btn)
        layout.addLayout(row)
        return le

    # ── STT helpers ─────────────────────────────────────────────

    def _update_stt_model_info(self) -> None:
        name = self._stt_model_cb.currentText()
        info = _STT_MODEL_INFO.get(name)
        if info:
            self._stt_info_label.setText(
                f"{name}: {info[0]} \u2014 {info[1]}"
            )
        else:
            self._stt_info_label.setText("")

    def _refresh_stt_cache(self) -> None:
        backend = self._stt_backend
        if backend is None:
            return
        info = backend.cache_info()
        self._stt_cache_loc.setText(f"Location: {info['location']}")
        self._stt_cache_size.setText(f"Total: {info['size_human']}")
        lines: list[str] = []
        for m in info["models"]:
            status = (
                f"{m['size_human']} cached"
                if m["downloaded"]
                else "not cached"
            )
            lines.append(f"  {m['name']:24s} \u2014 {status}")
        self._stt_models_table.setText("\n".join(lines))

        cur = self._stt_model_cb.currentText()
        downloaded = backend.is_model_downloaded(cur)
        self._stt_download_btn.setEnabled(not downloaded)
        self._stt_delete_btn.setEnabled(downloaded)

    def _on_stt_model_changed(self) -> None:
        if self._stt_backend is None:
            return
        cur = self._stt_model_cb.currentText()
        downloaded = self._stt_backend.is_model_downloaded(cur)
        self._stt_download_btn.setEnabled(not downloaded)
        self._stt_delete_btn.setEnabled(downloaded)

    def _on_stt_download(self) -> None:
        if self._stt_backend is None:
            return
        cur = self._stt_model_cb.currentText()
        self._stt_download_btn.setEnabled(False)
        self._stt_download_btn.setText("Downloading\u2026")
        QApplication.processEvents()
        try:
            self._stt_backend.download_model(cur)
        except Exception as exc:
            QMessageBox.warning(
                self, "Download Error",
                f"Failed to download model '{cur}':\n{exc}",
            )
        finally:
            self._stt_download_btn.setText("Download")
            self._refresh_stt_cache()

    def _on_stt_delete(self) -> None:
        if self._stt_backend is None:
            return
        cur = self._stt_model_cb.currentText()
        reply = QMessageBox.question(
            self, "Delete Model",
            f"Delete cached model '{cur}'?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self._stt_backend.delete_model(cur)
        except Exception as exc:
            QMessageBox.warning(
                self, "Delete Error",
                f"Failed to delete model '{cur}':\n{exc}",
            )
        self._refresh_stt_cache()

    # ── Apply / Close ───────────────────────────────────────────

    def _cfg_value(self) -> str:
        """Return the selected pi config directory."""
        if self._cfg_default.isChecked():
            return ""
        if self._cfg_local.isChecked():
            return str(
                Path(__file__).resolve().parent.parent.parent
                / "resources" / "pi-config"
            )
        return self._cfg_custom_path.text().strip()

    def _on_cfg_changed(self) -> None:
        """Handle pi config directory changes (used by _apply for restart check)."""
        pass

    def _apply(self) -> None:
        """Apply all settings and emit restart_requested if needed."""

        # Display tab
        self._chat.configure(page_bytes=self._pg_spin.value() * 1024)
        # Keep the choice, resolve only what is drawn.  Storing the resolved
        # name threw "system" away, which also made _on_system_theme_changed a
        # no-op: it re-applies only while the file still says "system".
        chosen_theme = self._theme_cb.currentText()
        effective_theme = chosen_theme
        if effective_theme == "system":
            scheme = QApplication.instance().styleHints().colorScheme()
            effective_theme = "dark" if scheme == Qt.ColorScheme.Dark else "light"
        tc = THEMES.get(effective_theme)
        if tc:
            self._chat.set_theme(tc)

        # Build new pi settings
        pi_settings = self._read_pi_settings()
        new_pi = dict(pi_settings)

        # Per-model compaction overrides. An empty table removes the key rather
        # than writing an empty dict, so pi falls back to the ordinary values.
        overrides = self._collect_overrides()
        comp_new: dict[str, Any] = {
            # Keep keys this dialog does not edit (unknown future keys).
            **pi_settings.get("compaction", {}),
            "enabled": self._comp_en.isChecked(),
            "reserveTokens": self._cr_spin.value(),
            "keepRecentTokens": self._ck_spin.value(),
        }
        if overrides:
            comp_new["modelOverrides"] = overrides
        else:
            comp_new.pop("modelOverrides", None)

        new_pi.update({
            "theme": chosen_theme,
            "defaultProvider": self._prov_cb.currentText(),
            "defaultModel": self._mod_cb.currentText(),
            "defaultThinkingLevel": self._tl_cb.currentText(),
            "hideThinkingBlock": self._hide_cb.isChecked(),
            "quietStartup": self._quiet_cb.isChecked(),
            "defaultProjectTrust": self._trust_cb.currentText(),
            "compaction": comp_new,
            "retry": {
                "enabled": self._ret_en.isChecked(),
                "maxRetries": self._rm_spin.value(),
            },
        })
        self._settings.setValue(
            "display/show_thinking", 0 if self._hide_cb.isChecked() else 1
        )
        new_pi["sdxl_model_path"] = self._sdxl_model.text().strip()
        new_pi["sd15_model_path"] = self._sd15_model.text().strip()
        new_pi["image_output_dir"] = self._img_out.text().strip()
        new_pi["voice_sample_path"] = self._voice_sample.text().strip()
        new_pi["tts_output_dir"] = self._tts_out.text().strip()
        new_pi["tts_direct_model"] = self._tts_direct_model.currentText().strip()

        # Collect enabled model IDs from the model tree.
        enabled_ids: list[str] = []
        for i in range(self._models_tree.topLevelItemCount()):
            prov_item = self._models_tree.topLevelItem(i)
            for j in range(prov_item.childCount()):
                child = prov_item.child(j)
                data = child.data(0, Qt.ItemDataRole.UserRole)
                if not isinstance(data, dict) or data.get("kind") != "model":
                    continue
                if child.checkState(0) == Qt.CheckState.Checked:
                    enabled_ids.append(data["id"])
        new_pi["enabledModels"] = enabled_ids

        # STT settings
        if self._stt_backend is not None:
            self._settings.setValue("stt/model", self._stt_model_cb.currentText())
            self._settings.setValue(
                "stt/recording_mode", self._stt_rec_cb.currentText()
            )
            self._settings.setValue(
                "stt/voice_mode", self._stt_voice_cb.currentText().lower()
            )
            self._settings.setValue("stt/task", self._stt_task_cb.currentText())
            self._settings.setValue("stt/language", self._stt_lang_cb.currentData())

        # Pricing tab
        save_schedules(self._settings, self._pricing_schedules)

        self._settings.sync()
        # pi cannot start without this file, so it is never rewritten in place:
        # a crash mid-write would leave it truncated.  Write beside it, then swap.
        try:
            tmp = self._pi_settings_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(new_pi, indent=2))
            os.replace(tmp, self._pi_settings_path)
        except OSError:
            pass

        # Check if pi needs restart
        cfg_val = self._cfg_value()
        needs_restart = self._tabs.currentIndex() == 1 or cfg_val != self._initial_cfg_dir
        if needs_restart:
            self.restart_requested.emit()

    def _on_close(self) -> None:
        """Apply all pending changes and close."""
        self._apply()
        self.accept()

    def closeEvent(self, event: Any) -> None:
        """The window's X applies, exactly like "Close & Apply".

        QDialog's default is reject(), which discarded every edit silently —
        the X looked like "keep what I just set" and was the opposite.  Cancel
        is still the one explicit way to throw changes away.
        """
        self._on_close()
        event.accept()

    # ── helpers ─────────────────────────────────────────────────

    # ── per-model compaction overrides ──────────────────────────

    @staticmethod
    def _model_key(model: dict) -> str:
        """pi keys modelOverrides by exact "provider/modelId"."""
        return f"{model.get('provider', '')}/{model.get('id', '')}"

    @staticmethod
    def _ctx_k(ctx: Any) -> str:
        """Context window as pi's model lists show it: 1000K, or ? when unknown."""
        return f"{int(ctx) // 1000}K" if ctx else "?"

    @staticmethod
    def _int_or(value: Any, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _add_override_row(
        self, model_key: str | None = None, reserve: Any = None, keep: Any = None
    ) -> None:
        """Append one override row, pre-selecting `model_key` when given."""
        row = self._ov_table.rowCount()
        self._ov_table.insertRow(row)

        combo = QComboBox()
        for model in self._available_models:
            key = self._model_key(model)
            ctx = self._int_or(model.get("contextWindow", 0), 0)
            combo.addItem(f"{key}  ({self._ctx_k(ctx)} ctx)", key)
        if model_key:
            idx = combo.findData(model_key)
            if idx < 0:
                # A model that is no longer listed still keeps its entry:
                # dropping it here would delete the setting on the next save.
                combo.addItem(model_key, model_key)
                idx = combo.count() - 1
            combo.setCurrentIndex(idx)
        self._ov_table.setCellWidget(row, 0, combo)

        reserve_spin = QSpinBox()
        reserve_spin.setRange(*RESERVE_RANGE)
        reserve_spin.setValue(self._int_or(reserve, self._cr_spin.value()))
        self._ov_table.setCellWidget(row, 1, reserve_spin)

        keep_spin = QSpinBox()
        keep_spin.setRange(*KEEP_RECENT_RANGE)
        keep_spin.setValue(self._int_or(keep, self._ck_spin.value()))
        self._ov_table.setCellWidget(row, 2, keep_spin)

    def _on_override_remove(self) -> None:
        """Drop the selected row, or the last one when nothing is selected."""
        row = self._ov_table.currentRow()
        if row < 0 and self._ov_table.rowCount():
            row = self._ov_table.rowCount() - 1
        if row >= 0:
            self._ov_table.removeRow(row)

    def _collect_overrides(self) -> dict[str, dict[str, int]]:
        """Read the override table back into pi's modelOverrides shape."""
        overrides: dict[str, dict[str, int]] = {}
        for row in range(self._ov_table.rowCount()):
            combo = self._ov_table.cellWidget(row, 0)
            reserve = self._ov_table.cellWidget(row, 1)
            keep = self._ov_table.cellWidget(row, 2)
            if not (
                isinstance(combo, QComboBox)
                and isinstance(reserve, QSpinBox)
                and isinstance(keep, QSpinBox)
            ):
                continue
            key = str(combo.currentData() or "")
            if not key or key in overrides:
                continue  # first row wins when a model is listed twice
            overrides[key] = {
                "reserveTokens": reserve.value(),
                "keepRecentTokens": keep.value(),
            }
        return overrides

    def _read_pi_settings(self) -> dict:
        try:
            return json.loads(self._pi_settings_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
