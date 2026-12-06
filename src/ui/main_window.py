"""MainWindow — the central Qt window connecting PiRPCBridge signals to the UI."""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QSettings, QTimer, QObject, QUrl, Signal

from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,

    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLayout,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from controller import memory_cost
from controller.pi_bridge import PiRPCBridge
from controller.peak_pricing import (
    format_days,
    load_schedules,
    local_equivalents,
    now_utc,
    status_for,
)
from controller.stt import available_backends, get_backend, SttBackend
from ui.chat_renderer import ChatRenderer
from ui.command_palette import CommandPalette
from ui.attachment_bar import AttachmentBar
from ui.model_dialog import ModelPickerDialog
from ui.session_dialog import SessionDialog
from ui.session_confirm_dialog import SessionConfirmDialog
from ui.settings_dialog import SettingsDialog
from ui.voice_controller import VoiceController
from ui.theme import THEMES
from ui.widgets import BrainWidget



# ── ANSI escapes in extension status text ───────────────────────
# Extensions emit terminal-coloured status lines; the panel shows PlainText.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


# ── Worker for background model downloads ───────────────────────


class _DownloadWorker(QObject):
    """Downloads an STT model in a background thread.

    Usage::

        thread = QThread()
        worker = _DownloadWorker(backend, model_name)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(thread.quit)
        worker.finished.connect(lambda m: ...)
        worker.error.connect(lambda e: ...)
        thread.start()
    """

    finished = Signal(str)   # model name on success
    error = Signal(str)      # error message on failure

    def __init__(self, backend: SttBackend, model: str) -> None:
        super().__init__()
        self._backend = backend
        self._model = model

    def run(self) -> None:
        try:
            self._backend.download_model(self._model)
            self.finished.emit(self._model)
        except Exception as exc:
            self.error.emit(str(exc))


# ── STT language codes (Whisper-supported subset) ─────────────────


# ── Model capability descriptions ─────────────────────────────────



class _WrappedLabel(QLabel):
    """A word-wrapped label that claims the height its text actually needs.

    A layout does not honour ``heightForWidth`` for wrapped labels — it
    squeezes them instead — and QLabel centres vertically by default, so a
    squeezed label loses lines off both ends.  Reporting the wrapped height
    as the minimum makes the panel grow and its scroll area do the scrolling.
    """

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        needed = self.heightForWidth(self.width())
        if needed > 0 and needed != self.minimumHeight():
            self.setMinimumHeight(needed)


class _SectionHeader(_WrappedLabel):
    """A bold caption that reports a click, for folding the block below it."""

    clicked = Signal()

    def __init__(self, text: str) -> None:
        super().__init__(text)
        font = self.font()
        font.setBold(True)
        self.setFont(font)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event) -> None:
        self.clicked.emit()
        event.accept()


class _Section(QWidget):
    """One block of the side panel: a caption that folds what it labels.

    Clicking the caption folds or unfolds the body.  A section with nothing
    in it hides entirely, so an empty list is not a heading over blank space.
    """

    fold_changed = Signal(bool)   # emitted on a click, not on set_expanded

    def __init__(
        self, title: str, body, expanded: bool = True,
        has_content: bool = True,
    ) -> None:
        super().__init__()
        self._title = title
        self._expanded = expanded
        self._has_content = has_content

        self.header = _SectionHeader(title)
        self.header.clicked.connect(self.toggle)

        # The body gets a widget of its own so it can be hidden as one thing:
        # a layout cannot be hidden, only the widgets it holds.
        self._body = QWidget()
        body_layout = QVBoxLayout(self._body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        if isinstance(body, QLayout):
            body_layout.addLayout(body)
        else:
            body_layout.addWidget(body)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.header)
        outer.addWidget(self._body)

        self._apply()

    def toggle(self) -> None:
        self.set_expanded(not self._expanded)
        self.fold_changed.emit(self._expanded)

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = expanded
        self._apply()

    def set_content(self, visible: bool) -> None:
        """Show the section when it has something to show, hide it otherwise."""
        self._has_content = visible
        self._apply()

    def _apply(self) -> None:
        arrow = "\u25be " if self._expanded else "\u25b8 "
        self.header.setText(arrow + self._title)
        self.setVisible(self._has_content)
        self._body.setVisible(self._has_content and self._expanded)


class _ViewerPage(QWebEnginePage):
    """The page inside a viewer tab: one file, or the desktop's problem.

    ``requestedUrl()`` is useless in ``createWindow`` — Qt hands the *page's* own
    data URL there, not the link target (measured 2026-12-05).  The target does
    arrive, correctly, at this page's ``acceptNavigationRequest``, which is why
    the decision lives here.
    """

    def __init__(self, decide: Any, parent: Any = None) -> None:
        super().__init__(parent)
        self._decide = decide

    def acceptNavigationRequest(
        self, url: QUrl, nav_type: Any, is_main_frame: bool
    ) -> bool:
        if is_main_frame:
            return bool(self._decide(self.parent(), url))
        return super().acceptNavigationRequest(url, nav_type, is_main_frame)


class MainWindow(QWidget):
    """A minimal Qt window connecting PiRPCBridge signals to ChatRenderer."""

    def __init__(self, bridge: PiRPCBridge, graphics_dir: Path):
        super().__init__()
        self.setWindowTitle("llm_thalamus")
        self.resize(1100, 700)

        self._settings = QSettings("llm-thalamus", "llm-thalamus")
        geom = self._settings.value("window/geometry")
        if geom is not None:
            self.restoreGeometry(geom)

        self._bridge = bridge
        self._stream_msg_seq: int = 0
        self._busy: bool = False
        self._compacting: bool = False
        self._first_turn_sent: bool = False
        self._provider: str = ""
        self._current_model_id: str = ""
        self._thinking_level: str = ""
        self._modalities: list[str] = []



        # --- chat (full width) ---
        self.chat = ChatRenderer()
        self._apply_stored_theme()

        # Tabs: index 0 is always the live session; the bar hides itself while
        # it is the only tab, so a plain session looks exactly as before.
        self._chat_tabs = QTabWidget()
        self._chat_tabs.setDocumentMode(True)
        self._chat_tabs.setTabsClosable(False)
        self._chat_tabs.tabCloseRequested.connect(self._on_close_tab)
        self._chat_tabs.addTab(self.chat, "Session")
        self._viewer_windows: set[Any] = set()  # top-levels nothing else owns
        self._sync_tab_bar()
        self.chat.set_tab_factory(self._new_viewer)

        self.chat_input = AttachmentBar()
        self.chat_input.sendRequested.connect(self._on_send)
        self.chat_input.textChanged.connect(self._on_input_text_changed)

        # ── slash command palette ─────────────────────────────────
        self._command_palette = CommandPalette()
        self._command_palette.attach(
            bridge, self.chat_input.input, self.chat_input
        )
        self._command_palette.command_requested.connect(self._on_command_requested)

        self.send_button = QPushButton("Send")
        self.send_button.clicked.connect(self._on_send)

        self.follow_up_button = QPushButton("Follow up")
        self.follow_up_button.setEnabled(False)
        self.follow_up_button.clicked.connect(self._on_follow_up)

        self.session_button = QPushButton("Session")
        self.session_button.clicked.connect(self._on_open_session_dialog)

        self.quit_button = QPushButton("Quit")
        self.quit_button.clicked.connect(self.close)

        # --- brain (positioned between input and buttons) ---
        self.brain = BrainWidget(graphics_dir)
        self.brain.set_state("thalamus")
        self.brain.setMinimumSize(220, 220)

        # Tick-based brightness pulse for thinking — advances by fixed increment
        # per tick, so delayed ticks don't cause jumps.
        self._thinking_tick_ms: int = 33  # ~30 fps
        self._thinking_half_ms: int = 1500  # time per half-cycle (0.5→1.0 or back)
        self._thinking_progress: float = 0.0  # 0→2 per full cycle
        self._thinking_timer = QTimer(self)
        self._thinking_timer.setInterval(self._thinking_tick_ms)
        self._thinking_timer.timeout.connect(self._on_thinking_tick)

        self._voice_button = QPushButton("🎤 Voice")
        self._voice_button.setStyleSheet("* { padding: 4px 8px; font-size: 11pt; }")
        self._voice_button.setToolTip("Hold to record, release to process")

        _attach_dir = Path.home() / ".pi" / "agent" / "sessions" / "attachments"
        _attach_dir.mkdir(parents=True, exist_ok=True)
        _stt_backend: SttBackend | None = None
        _backends = available_backends()
        if _backends:
            _stt_backend = get_backend(_backends[0])

        self._voice = VoiceController(
            self._voice_button,
            _stt_backend,
            self.chat_input,
            _attach_dir,
            parent=self,
        )
        self._voice.transcription_ready.connect(self._on_transcription_ready)
        self._voice.audio_ready.connect(self._on_voice_audio_ready)
        self._voice.error.connect(
            lambda msg: QMessageBox.warning(self, "STT Error", msg)
        )

        buttons_col = QVBoxLayout()
        buttons_col.setContentsMargins(0, 0, 0, 0)
        buttons_col.setSpacing(4)
        buttons_col.addWidget(self._voice_button)
        buttons_col.addWidget(self.send_button)
        buttons_col.addWidget(self.follow_up_button)
        buttons_col.addWidget(self.session_button)

        self.configure_button = QPushButton("Settings")
        self.configure_button.clicked.connect(lambda: self._on_settings_dialog(0))
        buttons_col.addWidget(self.configure_button)

        buttons_col.addWidget(self.quit_button)

        # --- status panel ---
        self._status_entries: dict[str, str] = {}

        self._status_frame = QFrame()
        self._status_frame.setObjectName("statusFrame")
        self._status_frame.setFrameShape(QFrame.Shape.StyledPanel)
        self._status_frame.setStyleSheet(
            "#statusFrame {"
            "  border: 1px solid #ccc; border-radius: 4px; padding: 4px 6px;"
            "  background: #f5f5f7; font-size: 9pt;"
            "}"
            "#statusFrame QLabel { color: #444; }"
        )
        # The panel takes the width the column gives it (the brain's) rather
        # than asking for as much as its longest status line would like - those
        # lines wrap, so their ideal width is not a width requirement.
        self._status_frame.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        status_vlayout = QVBoxLayout(self._status_frame)
        status_vlayout.setContentsMargins(0, 0, 0, 0)
        # One line of the panel's own text height between rows: enough to read
        # as separate groups, without the panel looking empty.
        status_vlayout.setSpacing(self.fontMetrics().height())

        def _caption(text: str) -> QLabel:
            """A block caption: bold, so it reads as a label and not a value."""
            label = QLabel(text)
            label.setWordWrap(True)
            font = label.font()
            font.setBold(True)
            label.setFont(font)
            return label

        # The panel is a narrow column, so every entry gets its own line and
        # wraps rather than setting the panel's width.

        # ── working directory and branch ────────────────────
        self._cwd_caption = _caption("Current Working Directory:")

        self._path_label = QLabel("\u00a0")
        self._path_label.setToolTip("Working directory and git branch")
        self._path_label.setWordWrap(True)
        # Placed by the ordering block at the end of the panel.

        # ── model and thinking level (both clickable) ───────
        row_model = QHBoxLayout()
        row_model.setContentsMargins(0, 0, 0, 0)
        row_model.setSpacing(6)

        self._model_label = QLabel("-")
        self._model_caption = _caption("Model:")
        self._model_label.setToolTip("Provider and model.  Click to change model, Ctrl+P to cycle.")
        self._model_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self._model_label.setWordWrap(True)
        self._model_label.mousePressEvent = lambda e: self._on_open_model_picker()
        row_model.addWidget(self._model_label)
        row_model.addStretch(1)

        self._thinking_label = QLabel("-")
        self._thinking_label.setToolTip("Thinking level.  Click to change, Shift+Tab to cycle.")
        self._thinking_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self._thinking_label.mousePressEvent = lambda e: self._on_thinking_level_menu()
        row_model.addWidget(self._thinking_label)

        # ── token counts ───────────────────────────────────
        self._tokens_label = QLabel("\u00a0")
        self._tokens_label.setToolTip(
            "Input ↑ / Output ↓ tokens (k=thousands, M=millions) — R = tokens\n"
            "served from the provider's prompt cache.  The percentage is the\n"
            "cache hit rate: R / (↑ + R), which is what decides whether input\n"
            "is billed at full price."
        )
        self._tokens_label.setWordWrap(True)

        self._tokens_caption = _caption("Token usage:")

        # ── what the session has cost so far ───────────────
        # Hidden until pi reports an amount worth showing, so neither a local
        # model (no rates) nor a fraction of a cent carries a flat $0.00.
        self._cost_label = QLabel("")
        self._cost_label.setToolTip(
            "This session's cost at the provider's published rates, as pi\n"
            "reports it.  The peak/off-peak badge qualifies it: DeepSeek's\n"
            "figures are peak rates, so an off-peak session bills at half."
        )
        self._cost_label.setWordWrap(True)
        self._cost_label.setVisible(False)

        # Tagging for the memory database is billed by the same provider but
        # sent by a different process, so pi's figure does not include it.
        self._memory_label = QLabel("")
        self._memory_label.setToolTip(
            "What pi-memory spent tagging this session's turns.  The tagger\n"
            "calls the provider directly, so this spend is absent from the\n"
            "session cost above and from pi's own accounting.  It appears\n"
            "only after turns have been tagged — the figure lags the chat."
        )
        self._memory_label.setWordWrap(True)
        self._memory_label.setVisible(False)
        self._memory_checked_at = 0.0

        # ── context usage and modality indicators ──────────
        row_context = QHBoxLayout()
        row_context.setContentsMargins(0, 0, 0, 0)
        row_context.setSpacing(6)

        self._context_label = QLabel("\u00a0")
        self._context_label.setToolTip("Context window usage — current tokens / total window size")
        self._context_label.setWordWrap(True)

        self._caps_caption = _caption("Model capabilities:")

        self._vision_icon = QLabel("\U0001f441\ufe0f")
        self._vision_icon.setToolTip("Model supports vision (images)")
        self._vision_icon.setStyleSheet("font-size: 11pt;")
        row_context.addWidget(self._vision_icon)

        self._audio_icon = QLabel("\U0001f3a4")
        self._audio_icon.setToolTip("Model supports audio (voice)")
        self._audio_icon.setStyleSheet("font-size: 11pt;")
        row_context.addWidget(self._audio_icon)

        row_context.addWidget(self._context_label)
        row_context.addStretch(1)

        # ── toggles for thinking and tool rendering ────────
        row_toggles = QHBoxLayout()
        row_toggles.setContentsMargins(0, 0, 0, 0)
        row_toggles.setSpacing(6)

        self._show_thinking_btn = QPushButton("Thinking ON")
        self._show_thinking_btn.setCheckable(True)
        self._show_thinking_btn.setChecked(True)
        self._show_thinking_btn.setFixedHeight(20)
        self._show_thinking_btn.setStyleSheet(
            "QPushButton { font-size: 10px; padding: 0 8px; border-radius: 3px; }"
            "QPushButton:checked { background: #4caf50; color: white; }"
            "QPushButton:!checked { background: #ccc; }"
        )
        self._show_thinking_btn.clicked.connect(self._on_toggle_thinking)
        row_toggles.addWidget(self._show_thinking_btn)

        self._show_tools_btn = QPushButton("Tools ON")
        self._show_tools_btn.setCheckable(True)
        self._show_tools_btn.setChecked(True)
        self._show_tools_btn.setFixedHeight(20)
        self._show_tools_btn.setStyleSheet(
            "QPushButton { font-size: 10px; padding: 0 8px; border-radius: 3px; }"
            "QPushButton:checked { background: #4caf50; color: white; }"
            "QPushButton:!checked { background: #ccc; }"
        )
        self._show_tools_btn.clicked.connect(self._on_toggle_tools)
        row_toggles.addWidget(self._show_tools_btn)
        row_toggles.addStretch(1)

        # Sync button state with renderer defaults from QSettings.
        self._show_thinking_btn.setChecked(self.chat._show_thinking)
        self._show_thinking_btn.setText("Thinking ON" if self.chat._show_thinking else "Thinking OFF")
        self._show_tools_btn.setChecked(self.chat._show_tools)
        self._show_tools_btn.setText("Tools ON" if self.chat._show_tools else "Tools OFF")

        # ── peak/off-peak pricing badge ────────────────────
        self._pricing_badge = QLabel("")
        self._pricing_badge.setFixedHeight(20)
        self._pricing_badge.setAlignment(Qt.AlignCenter)
        self._pricing_badge.setVisible(False)
        # Sits at the right-hand end of the toggles row.
        row_toggles.addWidget(self._pricing_badge)
        self._pricing_timer = QTimer(self)
        self._pricing_timer.setInterval(60_000)
        self._pricing_timer.timeout.connect(self._update_pricing_badge)
        self._pricing_timer.start()
        self._update_pricing_badge()

        self._status_extras_label = QLabel("")
        self._status_extras_label.setToolTip("Extension status indicators (MemPalace, Memory capture)")
        # Plain text so the newlines that separate one extension's status from
        # the next survive.
        self._status_extras_label.setTextFormat(Qt.TextFormat.PlainText)
        # These are several independent statuses joined into one string, so the
        # line is long and has no fixed shape.  Wrapping keeps it from setting
        # the width of the whole side panel.
        self._status_extras_label.setWordWrap(True)

        # ── what pi discovered for this session ────────────
        # Both lists are comma-joined names, so they wrap like the extension
        # statuses above them.  Hidden until pi has answered: on a fresh
        # process there is nothing to name yet.  Tools start folded — it is by
        # far the longest block, and rarely the one you are looking for.
        self._skills_label = _WrappedLabel("")
        self._skills_label.setWordWrap(True)
        self._skills_label.setTextFormat(Qt.TextFormat.PlainText)
        self._skills_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )

        self._tools_label = _WrappedLabel("")
        self._tools_label.setWordWrap(True)
        self._tools_label.setTextFormat(Qt.TextFormat.PlainText)
        self._tools_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self._tools_label.setToolTip(
            "Tools declared to the model, as pi's extension reported them at\n"
            "session start.  Active set changes mid-session show up on reload."
        )

        # Three foldable blocks, each shown only once it has something to name.
        # The bodies’ own visibility is the section's business, so nothing here
        # hides them individually.  Tools start folded, being the longest block
        # and rarely the one you are looking for; the fold survives restarts.
        self._extras_section = _Section(
            "Extensions:", self._status_extras_label, has_content=False,
            expanded=self._fold_setting("extensions", True),
        )
        self._skills_section = _Section(
            "Skills:", self._skills_label, has_content=False,
            expanded=self._fold_setting("skills", True),
        )
        self._tools_section = _Section(
            "Tools:", self._tools_label, expanded=self._fold_setting("tools", False),
            has_content=False,
        )
        for _key, _section in (
            ("extensions", self._extras_section),
            ("skills", self._skills_section),
            ("tools", self._tools_section),
        ):
            _section.fold_changed.connect(
                lambda expanded, key=_key: self._remember_fold(key, expanded)
            )

        # The panel, top to bottom: what you reach for, what the turn is
        # costing and what that cost, what the model can take, what the model
        # is and what it is doing, where you are, and what is recording.
        # A caption is glued to what it labels — they are one block — and the
        # line of space falls between blocks.  Token counts and the pricing
        # band sit under the same caption: the price is a property of them.
        def _labelled(caption: QLabel, body) -> QVBoxLayout:
            group = QVBoxLayout()
            group.setContentsMargins(0, 0, 0, 0)
            group.setSpacing(0)
            group.addWidget(caption)
            if isinstance(body, QLayout):
                group.addLayout(body)
            else:
                group.addWidget(body)
            return group

        status_vlayout.addLayout(row_toggles)          # Thinking / Tools / pricing
        status_vlayout.addLayout(
            _labelled(self._tokens_caption, self._tokens_label))
        status_vlayout.addWidget(self._cost_label)     # session cost
        status_vlayout.addWidget(self._memory_label)    # memory tagging spend
        status_vlayout.addLayout(_labelled(self._caps_caption, row_context))
        status_vlayout.addLayout(_labelled(self._model_caption, row_model))
        status_vlayout.addLayout(
            _labelled(self._cwd_caption, self._path_label))
        status_vlayout.addWidget(self._extras_section)
        status_vlayout.addWidget(self._skills_section)
        status_vlayout.addWidget(self._tools_section)
        status_vlayout.addStretch(1)

        # Side panel: the brain at the top, the status panel taking whatever
        # room is left, and the action buttons pinned to the bottom.  Width is
        # set by the brain's own minimum size; nothing is draggable (yet).
        #
        # The status panel scrolls: with skills and the tool set named in it,
        # its content is taller than the column, and squeezed labels lose
        # their wrapped lines rather than asking for more room.
        self._status_scroll = QScrollArea()
        self._status_scroll.setWidgetResizable(True)
        self._status_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._status_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._status_scroll.setWidget(self._status_frame)

        side_col = QVBoxLayout()
        side_col.setContentsMargins(0, 0, 0, 0)
        side_col.setSpacing(8)
        side_col.addWidget(self.brain, 0, Qt.AlignTop | Qt.AlignHCenter)
        side_col.addWidget(self._status_scroll, 1)
        side_col.addLayout(buttons_col)

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # Transcript and input share the left column.  The input spans that
        # column only, so the vertical seam beside the side panel stays clear.
        left_col = QVBoxLayout()
        left_col.setContentsMargins(0, 0, 0, 0)
        left_col.setSpacing(6)
        left_col.addWidget(self._chat_tabs, 1)
        left_col.addWidget(self.chat_input)

        main_row = QHBoxLayout()
        main_row.setContentsMargins(0, 0, 0, 0)
        main_row.setSpacing(6)
        main_row.addLayout(left_col, 1)
        main_row.addLayout(side_col, 0)

        root.addLayout(main_row, 1)

        # Start with the input collapsed to a single line.
        self._autosize_input()

        # --- wire signals ---
        bridge.stream_message_started.connect(self._on_stream_message_started)
        bridge.block_started.connect(self._on_block_started)
        bridge.block_delta.connect(self._on_block_delta)
        bridge.block_finished.connect(self._on_block_finished)
        bridge.stream_message_settled.connect(self._on_stream_message_settled)
        bridge.tool_execution_start.connect(self._on_tool_start)
        bridge.tool_execution_update.connect(self._on_tool_update)
        bridge.tool_execution_end.connect(self._on_tool_end)
        bridge.busy_changed.connect(self._on_busy)
        bridge.error.connect(self._on_error)
        bridge.history_turn.connect(self._on_history_turn)
        bridge.history_thinking.connect(self._on_history_thinking)
        bridge.entry_appended.connect(self._on_entry_appended)
        bridge.extension_ui_dialog.connect(self._on_extension_ui_dialog)
        bridge.extension_ui_notify.connect(self._on_extension_ui_notify)
        bridge.extension_ui_status.connect(self._on_extension_ui_status)

        bridge.response_received.connect(self._on_response_received)

        bridge.compact_start.connect(self._on_compact_start)
        bridge.compact_end.connect(self._on_compact_end)
        bridge.agent_settled.connect(self._on_agent_settled)
        bridge.thinking_level_changed.connect(self._on_thinking_level_changed)

        # ── async model capability queries ───────────────────────
        

        # brain click opens the RPC event log (placeholder for now)
        self.brain.clicked.connect(lambda: print("[brain] clicked"))

        # Track system theme changes for "system" theme mode.
        QApplication.instance().styleHints().colorSchemeChanged.connect(
            self._on_system_theme_changed
        )

        # Request initial status after startup.
        QTimer.singleShot(1200, self._refresh_status_bar)

        # Batch history renders until all startup messages arrive.
        self._history_batch_pending: bool = False

        # ── keyboard shortcuts (single source of truth) ──────────
        _shortcuts: dict[str, tuple[str, object, Qt.ShortcutContext | None]] = {
            "Escape": ("Abort / close palette", self._on_escape, None),
            "Ctrl+/": ("Open command palette", self._command_palette.open_dialog, None),
            "Ctrl+L": ("Open model picker", self._on_open_model_picker, None),
            "Ctrl+P": ("Cycle model forward", lambda: self._bridge.send_command({"type": "cycle_model"}), None),
            "Alt+Enter": ("Queue follow-up message", self._on_follow_up, None),
            "Shift+Tab": ("Cycle thinking level", self._on_cycle_thinking_level, Qt.ApplicationShortcut),
        }
        # Also used by /hotkeys and _on_show_hotkeys.
        self._shortcut_descriptions: dict[str, str] = {}
        for keyseq, (desc, handler, ctx) in _shortcuts.items():
            self._shortcut_descriptions[keyseq] = desc
            sc = QShortcut(QKeySequence(keyseq), self)
            sc.activated.connect(handler)
            if ctx is not None:
                sc.setContext(ctx)

        # Track current session path and its CWD for the path label.
        self._current_session_path: str | None = None
        self._current_session_cwd: str | None = None
        self._pending_rename: str | None = None
        self._available_models: list[dict] = []
        self._available_thinking_levels: list[str] = []
        self._session_dialog: SessionDialog | None = None
        self._session_dir_path: Path | None = None

    def closeEvent(self, event) -> None:
        """Save window layout before closing."""
        self._settings.setValue("window/geometry", self.saveGeometry())
        self.chat.persist_zoom()
        self._bridge.shutdown()
        super().closeEvent(event)

    # ── STT (speech-to-text) ────────────────────────────────────






    def _on_send(self) -> None:
        """Handle the Send/Stop button and ChatInput Enter key."""
        if self._compacting:
            return

        text = self.chat_input.resolve_text().strip()

        if self._busy:
            if not text:
                self._bridge.send_command({"type": "abort"})
                return
            self.chat.add_steer_message(text)
            self.chat_input.clear()
            self._bridge.send_command({"type": "steer", "message": text})
            return

        if not text:
            return
        # A slash command goes to pi as a prompt, arguments included: pi executes
        # extension commands from the prompt text (docs/rpc-commands.md). Unknown
        # text falls through and is sent as an ordinary message.
        if self._command_palette.try_dispatch(text):
            self.chat_input.clear()
            return
        # Use resolved text (with full paths) for display so the
        # renderer can resolve [file: /full/path] references.
        self.chat.add_turn("human", text)
        self._first_turn_sent = True
        self.chat_input.clear()

        # Only the voice button Direct mode sends audio via RPC.
        # Drag-dropped files use [file: /path] text — the model's
        # read tool or STT handles them from disk.
        self._bridge.submit_message(text)

    def _on_transcription_ready(self, text: str) -> None:
        """Insert transcribed text into the chat input."""
        cursor = self.chat_input.textCursor()
        cursor.insertText(text)
        self.chat_input.setTextCursor(cursor)

    def _on_voice_audio_ready(self, file_path: str, b64: str) -> None:
        """Handle Direct-mode audio from the VoiceController."""
        ref = f"[file: {file_path}]"
        self.chat.add_turn("human", f"🎤 {ref}")
        self.chat_input.clear()

        if self._modalities and "audio" in self._modalities:
            self._bridge.submit_message(
                "", audio=[{"type": "audio", "data": b64, "mimeType": "audio/wav"}]
            )
        else:
            self._bridge.submit_message(
                f"🎤 Voice recording attached: {ref}"
            )

    def _on_follow_up(self) -> None:
        """Queue a follow-up message for after the agent finishes."""
        raw = self.chat_input.toPlainText().strip()
        text = self.chat_input.resolve_text().strip()
        if not text:
            return
        self.chat.add_steer_message(f"[follow-up] {raw}")
        self.chat_input.clear()

        self._bridge.send_command({"type": "follow_up", "message": text})



    def _on_toggle_thinking(self) -> None:
        val = self._show_thinking_btn.isChecked()
        self._show_thinking_btn.setText("Thinking ON" if val else "Thinking OFF")
        self.chat.set_show_thinking(val)

    def _on_toggle_tools(self) -> None:
        val = self._show_tools_btn.isChecked()
        self._show_tools_btn.setText("Tools ON" if val else "Tools OFF")
        self.chat.set_show_tools(val)

    # ── slots: system theme tracking ────────────────────────────

    def _apply_stored_theme(self, path: Path | None = None) -> None:
        """Start on the theme the pi settings name, resolving ``system``.

        Until this existed a fresh window always drew on the template default,
        and a stored "system" choice was re-resolved into dark/light on the way
        in, so neither survived a restart.
        """
        settings_path = path or (Path.home() / ".pi" / "agent" / "settings.json")
        try:
            pi = json.loads(settings_path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        name = str(pi.get("theme", "dark"))
        if name == "system":
            scheme = QApplication.instance().styleHints().colorScheme()
            name = "dark" if scheme == Qt.ColorScheme.Dark else "light"
        theme = THEMES.get(name)
        if theme:
            self.chat.set_theme(theme)

    def _on_system_theme_changed(self) -> None:
        """Re-apply the system theme when the OS switches dark/light mode."""
        pi_path = Path.home() / ".pi" / "agent" / "settings.json"
        try:
            pi = json.loads(pi_path.read_text())
            if pi.get("theme") != "system":
                return
        except (OSError, json.JSONDecodeError):
            return
        scheme = QApplication.instance().styleHints().colorScheme()
        tn = "dark" if scheme == Qt.ColorScheme.Dark else "light"
        tc = THEMES.get(tn)
        if tc:
            self.chat.set_theme(tc)

    # ── slots: settings dialog ──────────────────────────────────

    def _on_settings_dialog(self, default_tab: int = 0) -> None:
        """Show the unified settings dialog."""
        from controller.stt import available_backends, get_backend
        _backends = available_backends()
        _stt = get_backend(_backends[0]) if _backends else None
        dlg = SettingsDialog(
            chat=self.chat,
            available_models=self._available_models,
            bridge_config_dir=self._bridge._pi_config_dir or "",
            stt_backend=_stt,
            default_tab=default_tab,
            parent=self,
        )
        dlg.restart_requested.connect(self._on_reload)
        dlg.exec()
        self._update_pricing_badge()  # schedules may have changed
        self._voice.refresh_mode()

    # ── slots: streaming ─────────────────────────────────────────

    def _on_stream_message_started(self, msg_seq: int, message: object) -> None:
        """An assistant message began.

        Streaming blocks are addressed by ``(msg_seq, contentIndex)``, so the
        only thing to do here is remember which message is open.
        """
        self._stream_msg_seq = msg_seq

    # Block kinds the renderer owns.  Tool blocks arrive on these same
    # signals, but their rendering belongs to the tool-execution path, which
    # is already keyed by ``toolCallId`` — so they are not forwarded.
    _RENDERED_BLOCK_KINDS = frozenset({"reply", "thinking"})

    def _on_block_started(
        self, index: int, kind: str, meta: object = None
    ) -> None:
        if kind in self._RENDERED_BLOCK_KINDS:
            self.chat.begin_block(self._stream_msg_seq, index, kind, meta)

    def _on_block_delta(self, index: int, kind: str, text: str) -> None:
        if kind in self._RENDERED_BLOCK_KINDS:
            self.chat.append_block_delta(
                self._stream_msg_seq, index, kind, text
            )

    def _on_block_finished(
        self, index: int, kind: str, payload: object = None
    ) -> None:
        if kind in self._RENDERED_BLOCK_KINDS:
            self.chat.end_block(self._stream_msg_seq, index, kind, payload)

    def _on_stream_message_settled(self, msg_seq: int, message: object) -> None:
        """Reconcile rendered blocks from pi's authoritative message.

        This covers aborted and failed streams, where a block may never have
        received its ``*_end``.
        """
        self.chat.settle_message(msg_seq, message)

    # ── slots: thinking ──────────────────────────────────────────

    def _on_thinking_tick(self) -> None:
        self._thinking_progress += self._thinking_tick_ms / self._thinking_half_ms
        if self._thinking_progress >= 2.0:
            self._thinking_progress -= 2.0
        # Map 0→2 to a sine-eased brightness: 0.5 at 0/2, 1.0 at 1.0
        angle = (1.0 - abs(self._thinking_progress - 1.0)) * math.pi / 2
        self.brain.setBrightness(0.5 + 0.5 * math.sin(angle))

    # ── slots: tools ─────────────────────────────────────────────

    def _on_tool_start(self, call_id: str, name: str, args: dict) -> None:
        self.chat.upsert_tool_event(call_id, {
            "event_type": "tool_call",
            "tool_call_id": call_id,
            "tool_name": name,
            "args": args,
        })

    def _on_tool_update(self, call_id: str, partial_text: str, details: object = None) -> None:
        """Streaming progress from a running tool (e.g. subagent output)."""
        # Clean escaped JSON sequences so the text is readable.
        cleaned = partial_text.replace("\\n", "\n").replace("\\t", "\t").replace("\\\"", '"')
        self.chat.upsert_tool_event(call_id, {
            "event_type": "tool_update",
            "tool_call_id": call_id,
            "partial_result": cleaned,
            "details": details,
        })

    def _on_tool_end(self, call_id: str, name: str, result_text: str, is_error: bool, details: dict = None) -> None:
        self.chat.upsert_tool_event(call_id, {
            "event_type": "tool_result",
            "tool_call_id": call_id,
            "tool_name": name,
            "result": result_text,
            "ok": not is_error,
            "details": details,
        })

    # ── slots: lifecycle ─────────────────────────────────────────

    def _on_compact_start(self, reason: str) -> None:
        """Disable the send button during compaction."""
        self._compacting = True
        self.send_button.setText("Compacting…")
        self.send_button.setEnabled(False)

    def _on_compact_end(self, reason: str, result: object) -> None:
        """Restore the send button after compaction finishes."""
        self._compacting = False
        self.send_button.setText("Stop" if self._busy else "Send")
        self.send_button.setEnabled(True)

    def _on_agent_settled(self) -> None:
        """Refresh status data after the agent has fully settled.

        ``agent_end`` fires before extension cleanup finishes, so
        ``_on_busy(false)`` handles the instant UI reset (buttons,
        brain, timer).  This slot fires later, after pi has run
        extension cleanup and resolved its idle-wait, and is the
        correct time to refresh token/context/model stats.
        """
        self._refresh_status_bar()

    def _on_busy(self, busy: bool) -> None:
        self._busy = busy
        # The renderer needs the turn boundary, not just the streaming state:
        # a running tool has no streaming block of its own.
        self.chat.set_turn_live(busy)
        self.send_button.setText("Stop" if busy else "Send")
        self.send_button.setEnabled(True)
        self.brain.set_state("llm" if busy else "thalamus")
        if busy:
            self._thinking_progress = 0.0
            self._thinking_timer.start()
        else:
            self._thinking_timer.stop()
            self.brain.setBrightness(1.0)
            self.follow_up_button.setEnabled(False)

    def _on_input_text_changed(self) -> None:
        """Update the button label to reflect whether typing steers or aborts."""
        if self._busy:
            has_text = bool(self.chat_input.toPlainText().strip())
            self.send_button.setText("Steer" if has_text else "Stop")
            self.follow_up_button.setEnabled(has_text)
        self._autosize_input()

    def _autosize_input(self) -> None:
        """Collapse the input to one line, growing it as text is typed.

        Capped at half the window, so a long prompt gets room to be written
        and read without pushing the transcript off screen.  Clearing the
        input hands the space back.

        Wrapped lines are counted from the character advance rather than from
        the document layout: ``QPlainTextEdit`` only lays out what is visible,
        so ``document().size()`` reports block counts, not pixels, and its
        scrollbar works in lines.  The input is monospaced, so counting is
        exact here anyway.
        """
        editor = self.chat_input.input
        fm = editor.fontMetrics()
        line_h = fm.lineSpacing()
        frame = 2 * int(editor.frameWidth())
        pad = 8
        one_line = line_h + frame + pad

        text = editor.toPlainText()
        if not text:
            content = one_line
        else:
            # Width basis is the stable widget width, not the viewport: the
            # viewport shrinks when a scrollbar appears, which would feed back
            # into the line count.  20px covers a possible scrollbar.
            avail = max(1, editor.width() - frame - 20)
            per_line = max(1, avail // max(1, fm.horizontalAdvance("x")))
            lines = sum(
                max(1, -(-len(seg) // per_line)) for seg in text.split("\n")
            )
            content = lines * line_h + frame + pad

        cap = max(one_line, int(self.height() * 0.5))
        target = min(max(content, one_line), cap)
        # Only touch the height when it actually changes: setFixedHeight
        # triggers a layout pass, and resizeEvent calls in here.
        if editor.height() != target:
            editor.setFixedHeight(target)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        super().resizeEvent(event)
        if hasattr(self, "chat_input"):
            self._autosize_input()

    def _on_escape(self) -> None:
        """Escape key: abort the current agent operation."""
        if self._busy:
            self._bridge.send_command({"type": "abort"})

    def _on_error(self, text: str) -> None:
        self.chat.add_turn("system", f"[Error] {text}")
        self.brain.set_state("inactive")

    def _fix_corrupted_session(self, error_text: str) -> None:
        """If the last assistant message in the current session is empty
        (content: []), replace it with the error text so the session
        recovers rather than staying poisoned with an empty message.
        """
        if not self._current_session_path:
            return
        try:
            import json
            path = Path(self._current_session_path)
            if not path.exists():
                return
            lines = path.read_text().splitlines()
            changed = False
            for i in range(len(lines) - 1, -1, -1):
                try:
                    entry = json.loads(lines[i])
                except json.JSONDecodeError:
                    continue
                if entry.get("type") != "message":
                    continue
                msg = entry.get("message", {})
                if msg.get("role") != "assistant":
                    continue
                content = msg.get("content", [])
                if not isinstance(content, list) or len(content) != 0:
                    continue
                # Found the last empty assistant message — replace with error.
                entry["message"]["content"] = [
                    {"type": "text", "text": f"[Error] {error_text}"}
                ]
                lines[i] = json.dumps(
                    entry, ensure_ascii=False, separators=(",", ":")
                )
                changed = True
                break
            if changed:
                path.write_text("\n".join(lines) + "\n")
                # Reload to reflect the fix.
                self._bridge.send_command({"type": "switch_session", "sessionPath": str(path)})
        except Exception as exc:
            print(f"[main_window] session fix failed: {exc}", file=__import__("sys").stderr)

    # ── slots: thinking level ─────────────────────────────────

    def _update_thinking_border(self) -> None:
        """Update the chat input border color based on current thinking level."""
        self.chat_input.set_thinking_border_color(self._thinking_level)

    def _on_entry_appended(self, entry_type: str, entry: object) -> None:
        """Handle a session entry appended by pi.

        Only ``custom`` entries are rendered — they have no streaming-event
        counterpart.  Everything else (``message``, ``toolResult``, etc.) is
        already handled by the streaming signals.
        """
        if entry_type == "custom" and isinstance(entry, dict):
            content = entry.get("content", "")
            if isinstance(content, list):
                text = "".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            else:
                text = str(content)
            if text:
                self.chat.add_activity(text)

    def _on_thinking_level_changed(self, level: str) -> None:
        """Update the UI when pi confirms the thinking level has changed.

        This is the single feedback path for all thinking level changes:
        menu selection, Shift+Tab cycling, model overrides, and session
        reload.  No optimistic updates — let pi tell us what level is
        actually in effect.
        """
        self._thinking_level = level
        self._thinking_label.setText(level if level else "-")
        self._update_thinking_border()

    def _on_cycle_thinking_level(self) -> None:
        """Cycle thinking level via RPC.

        The UI updates asynchronously when ``thinking_level_changed``
        arrives from pi.  No need for the extra ``get_state`` call.
        """
        self._bridge.send_command({"type": "cycle_thinking_level"})

    def _on_thinking_level_menu(self) -> None:
        """Show a QMenu with the current model's available thinking levels."""
        if not self._available_thinking_levels:
            # Not loaded yet — ask pi for the model-specific levels.
            self._bridge.send_command({"type": "get_available_thinking_levels"})
            return
        menu = QMenu(self)
        for level in self._available_thinking_levels:
            action = menu.addAction(level)
            action.setCheckable(True)
            if level == self._thinking_level:
                action.setChecked(True)
        chosen = menu.exec(self._thinking_label.mapToGlobal(
            self._thinking_label.rect().bottomLeft()))
        if chosen is not None:
            self._bridge.send_command({
                "type": "set_thinking_level",
                "level": chosen.text(),
            })

    # ── slots: session management ──────────────────────────────

    # ── viewer tabs ───────────────────────────────────────────────
    # What a tab can render.  Anything else (an archive, a binary, an audio
    # file) keeps going to the desktop's own handler on a click, and the
    # context menu's "open in new tab" falls back to the same place.
    #
    # `.html`, `.htm` and `.svg` are deliberately absent: a tab has
    # LocalContentCanAccessFileUrls on, so a document that can run script would
    # run it with access to the filesystem.  In the chat view that is impossible
    # (model HTML is escaped); opening such a file in a tab would hand it back.
    # The desktop's browser is the right place for them.
    _TABBABLE_SUFFIXES = frozenset(
        {
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico",
            ".pdf", ".txt", ".md", ".json", ".log", ".csv", ".tsv",
            ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
            ".py", ".gd", ".gdshader", ".glsl", ".sh", ".xml",
        }
    )

    def _sync_tab_bar(self) -> None:
        """The tab bar only exists while there is something to switch to."""
        self._chat_tabs.tabBar().setVisible(self._chat_tabs.count() > 1)
        self._chat_tabs.setTabsClosable(self._chat_tabs.count() > 1)

    def _on_close_tab(self, index: int) -> None:
        if index <= 0:  # the session tab is not closable
            return
        widget = self._chat_tabs.widget(index)
        self._chat_tabs.removeTab(index)
        if widget is not None:
            widget.deleteLater()
        self._sync_tab_bar()

    def _new_viewer(self, kind: str) -> Any:
        """Open a viewer — a tab, or a window of its own — for a context menu.

        Nothing is loaded yet: Qt loads the requested URL into the page it gets
        back, and ``_decide_viewer_navigation`` names the container or sends
        the request to the desktop and closes it again.
        """
        from PySide6.QtWebEngineWidgets import QWebEngineView

        view = QWebEngineView()
        page = _ViewerPage(self._decide_viewer_navigation, view)

        if kind == "window":
            window = QWidget()
            window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            window.resize(900, 700)
            layout = QVBoxLayout(window)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(view)
            window.hide()  # shown once the load is accepted
            # Nothing else keeps this window alive: a parentless QWidget is
            # owned by Python, and would be collected (with its view) the
            # moment this method returned.
            self._viewer_windows.add(window)
            window.destroyed.connect(
                lambda *_, w=window: self._viewer_windows.discard(w)
            )
        else:
            index = self._chat_tabs.addTab(view, "File")
            self._chat_tabs.setCurrentIndex(index)
            self._sync_tab_bar()

        self._configure_viewer_page(page)
        view.setPage(page)
        return page

    def _configure_viewer_page(self, page: Any) -> None:
        from PySide6.QtWebEngineCore import QWebEngineSettings

        page.settings().setAttribute(
            QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True
        )
        # Nothing a viewer shows needs script, and the page can reach local
        # files: keep both halves apart.
        page.settings().setAttribute(
            QWebEngineSettings.WebAttribute.JavascriptEnabled, False
        )

    def _decide_viewer_navigation(self, view: Any, url: QUrl) -> bool:
        """Allow a file the engine can show; hand anything else to the desktop."""
        path = Path(url.toLocalFile()) if url.scheme() == "file" else None
        index = self._chat_tabs.indexOf(view)
        in_tab = index > 0
        window = None if in_tab else view.window()
        if window is not None and window is self:
            window = None

        if path is None or path.suffix.lower() not in self._TABBABLE_SUFFIXES:
            if in_tab:
                self._on_close_tab(index)
            elif window is not None:
                window.close()
            QDesktopServices.openUrl(url)
            return False

        name = path.name[:30] or "File"
        if in_tab:
            self._chat_tabs.setTabText(index, name)
        elif window is not None:
            window.setWindowTitle(f"{name} — llm_thalamus")
            window.show()
        return True

    def _on_open_session_dialog(self) -> None:
        """Create (or show) the non‑modal session manager dialog."""
        if self._session_dialog is None:
            dlg = SessionDialog(self)
            dlg.new_requested.connect(self._on_new_session)
            dlg.new_session_with_cwd.connect(self._on_new_session_at_cwd)
            dlg.reload_requested.connect(self._on_reload)
            dlg.import_requested.connect(self._on_import_session)
            dlg.session_info_requested.connect(self._on_session_info)
            dlg.switch_requested.connect(self._on_switch_session)
            dlg.rename_requested.connect(self._on_rename_session)
            dlg.delete_requested.connect(self._on_delete_session)
            dlg.inspect_requested.connect(self._on_inspect_session)
            self._session_dialog = dlg

        dlg = self._session_dialog
        # Refresh the tree with latest data.
        dlg.refresh_sessions(
            str(self._session_dir()) if self._session_dir() else None,
            self._current_session_path,
        )
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_import_session(self) -> None:
        """Open a file dialog and switch to the selected .jsonl session."""
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import Session",
            str(Path.home() / ".pi" / "agent" / "sessions"),
            "Session files (*.jsonl)",
        )
        if not path:
            return
        # Resolve CWD, model, and thinking level from session file.
        cwd = self._read_session_cwd(path) or str(Path.cwd())
        self._current_session_cwd = cwd
        model_id, provider = self._read_session_model(path)
        thinking_level = self._read_session_thinking_level(path)

        # Show confirmation dialog.
        if not self._confirm_session_and_apply(
            cwd=cwd, model_id=model_id, provider=provider,
            thinking_level=thinking_level,
        ):
            return  # user cancelled

        self._bridge.send_command({
            "type": "switch_session",
            "sessionPath": path,
        })

    def _on_session_info(self) -> None:
        """Show current session info in a message box."""
        # Request latest state + stats and show once both arrive.
        self._bridge.send_command({"type": "get_state"})
        self._bridge.send_command({"type": "get_session_stats"})

        # We'll accumulate the results and show them via a helper.
        self._pending_session_info: dict[str, object] = {}

        def _on_info_get_state(data: dict) -> None:
            self._pending_session_info["sessionFile"] = data.get("sessionFile", "?")
            self._pending_session_info["sessionId"] = data.get("sessionId", "?")
            self._pending_session_info["sessionName"] = data.get("sessionName") or "(unnamed)"
            self._pending_session_info["messageCount"] = data.get("messageCount", "?")
            model = data.get("model")
            if isinstance(model, dict):
                self._pending_session_info["model"] = f"{model.get('provider','?')}/{model.get('name',model.get('id','?'))}"
            self._pending_session_info["thinkingLevel"] = data.get("thinkingLevel", "-")
            self._pending_session_info["cwd"] = str(Path.cwd())
            self._maybe_show_session_info()

        def _on_info_stats(data: dict) -> None:
            tokens = data.get("tokens", {})
            if isinstance(tokens, dict):
                parts: list[str] = []
                for label, key in [("Input", "input"), ("Output", "output"),
                                    ("Cache Read", "cacheRead"), ("Cache Write", "cacheWrite")]:
                    v = int(tokens.get(key, 0) or 0)
                    if v:
                        parts.append(f"{label}: {_fmt_tokens(v)}")
                self._pending_session_info["tokens"] = ", ".join(parts) if parts else "none"
            cost = data.get("cost", 0)
            if cost:
                self._pending_session_info["cost"] = f"${float(cost):.2f}"
            ctx = data.get("contextUsage", {})
            if isinstance(ctx, dict):
                pct = ctx.get("percent")
                if pct is not None:
                    self._pending_session_info["context"] = f"{float(pct):.0f}% ({ctx.get('tokens','?')}/{ctx.get('contextWindow','?')})"
            self._pending_session_info["userMessages"] = data.get("userMessages", "?")
            self._maybe_show_session_info()

        # Store the callbacks on the instance so the response handler can find them.
        self._on_info_get_state = _on_info_get_state
        self._on_info_stats = _on_info_stats

    def _maybe_show_session_info(self) -> None:
        """Show the session info dialog if both state and stats have arrived."""
        info = self._pending_session_info
        # Both get_state and get_session_stats provide at least some fragment.
        if "sessionFile" in info and "tokens" in info:
            msg_parts: list[str] = []
            for label, key in [
                ("Session file", "sessionFile"),
                ("Session ID", "sessionId"),
                ("Session name", "sessionName"),
                ("Working directory", "cwd"),
                ("Messages", "messageCount"),
                ("Model", "model"),
                ("Thinking level", "thinkingLevel"),
                ("Token usage", "tokens"),
            ]:
                v = info.get(key)
                if v is not None:
                    msg_parts.append(f"{label}: {v}")
            if "cost" in info:
                msg_parts.append(f"Cost: {info['cost']}")
            if "context" in info:
                msg_parts.append(f"Context: {info['context']}")

            QMessageBox.information(
                self,
                f"Session: {info.get('sessionName', '?')}",
                "\n".join(msg_parts),
            )
            # Clean up.
            self._pending_session_info = {}

    def _confirm_session_and_apply(self, cwd: str, model_id: str = "",
                                   provider: str = "",
                                   thinking_level: str = "") -> bool:
        """Show the session confirmation dialog and apply choices.

        Closes the session manager dialog first so it doesn't remain
        open behind the confirm dialog.

        If the user confirms, sends ``set_model`` and ``set_thinking_level``
        RPCs, updates local state (status bar labels, thinking border, etc.),
        and returns ``True``.  Returns ``False`` if the user cancelled.

        Args:
            cwd: Target working directory (shown in dialog).
            model_id: Pre-selected model ID (from session file or default).
            provider: Pre-selected provider for *model_id*.
            thinking_level: Pre-selected thinking level.
        """
        # Close the session manager dialog so it doesn't remain open
        # behind the confirm dialog.
        if self._session_dialog is not None and self._session_dialog.isVisible():
            self._session_dialog.close()

        # Ensure model list is loaded.
        if not self._available_models:
            self._bridge.send_command({"type": "get_available_models"})
            QMessageBox.information(
                self,
                "Loading Models",
                "Model list is loading.  Please try again in a moment.",
            )
            return False

        dlg = SessionConfirmDialog(
            cwd=cwd,
            available_models=self._available_models,
            current_model_id=model_id or self._current_model_id,
            current_provider=provider or self._provider,
            current_thinking_level=thinking_level or self._thinking_level,
            available_thinking_levels=self._available_thinking_levels,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return False

        # Apply model selection.
        self._current_model_id = dlg.selected_model_id
        self._provider = dlg.selected_provider
        self._bridge.send_command({
            "type": "set_model",
            "provider": dlg.selected_provider,
            "modelId": dlg.selected_model_id,
        })

        # Apply thinking level.
        if dlg.selected_thinking_level:
            self._thinking_level = dlg.selected_thinking_level
            self._bridge.send_command({
                "type": "set_thinking_level",
                "level": dlg.selected_thinking_level,
            })

        # Update status bar immediately.
        parts: list[str] = []
        if dlg.selected_provider:
            parts.append(f"({dlg.selected_provider})")
        # Look up friendly name from available models.
        model_name = dlg.selected_model_id
        for m in self._available_models:
            if m.get("id") == dlg.selected_model_id:
                candidate = m.get("name") or m.get("id") or ""
                if candidate:
                    model_name = candidate
                break
        parts.append(model_name)
        self._model_label.setText(" ".join(parts))
        self._thinking_label.setText(
            dlg.selected_thinking_level if dlg.selected_thinking_level else "-"
        )
        self._update_thinking_border()

        return True

    def _on_new_session_at_cwd(self, cwd: str) -> None:
        """Start a new session at *cwd*, already chosen in the session tree.

        No file picker: the directory was selected by the user, so go
        straight to the model/thinking confirmation dialog.
        """
        self._start_new_session_at(Path(cwd).resolve())

    def _on_new_session(self) -> None:
        """Open a file picker and start a new session at the chosen directory."""
        dir_path = QFileDialog.getExistingDirectory(
            self,
            "Select working directory for new session",
            str(Path.cwd()),
        )
        if not dir_path:
            return  # user cancelled

        self._start_new_session_at(Path(dir_path).resolve())

    def _start_new_session_at(self, target: Path) -> None:
        """Confirm model/thinking, then start a new session in *target*."""
        # pi's cwd is fixed at launch, so the restart decision has to follow
        # pi's session directory — not llm_thalamus's own process cwd.
        pi_cwd = Path(self._read_session_cwd(self._current_session_path or "")
                     or Path.cwd())
        # Resolve CWD immediately — the session file doesn't exist yet
        # (pi creates it), so read it from the directory the user picked.
        self._current_session_cwd = str(target)

        # Show confirmation dialog.
        if not self._confirm_session_and_apply(cwd=str(target)):
            return  # user cancelled

        if target == pi_cwd.resolve():
            # Same directory — just start a new session via RPC.
            self._bridge.send_command({"type": "new_session"})
        else:
            # Different directory — restart pi from the new CWD.
            # set_model/set_thinking_level were sent above but will be
            # lost on restart; re-send them after pi comes back up.
            self._bridge.restart(cwd=str(target))
            self.chat.clear()
            self._current_session_path = None
            self._refresh_session_list()
            # Single delayed call after bridge restart.
            QTimer.singleShot(1000, lambda: (
                self._bridge.send_command({
                    "type": "set_model",
                    "provider": self._provider,
                    "modelId": self._current_model_id,
                }),
                self._bridge.send_command({
                    "type": "set_thinking_level",
                    "level": self._thinking_level,
                }),
                self._refresh_status_bar(),
                self._bridge.send_command({"type": "new_session"}),
            ))

    # More shortcuts handled natively by widgets (added to help below).
    _HELP_SHORTCUTS: dict[str, str] = {
        "Enter":         "Send message",
        "Shift+Enter":   "New line in input",
        "Alt+Enter":     "Queue follow-up message",
        "Ctrl+Scroll":   "Zoom chat",
        "Up/Down":       "Navigate command palette",
        "Tab":           "Execute selected command",
    }

    def _on_show_hotkeys(self) -> None:
        """Show a dialog listing all keyboard shortcuts."""
        all_keys = {
            **self._shortcut_descriptions,
            **self._HELP_SHORTCUTS,
        }
        lines = ["Keyboard shortcuts:", ""]
        width = max(len(k) for k in all_keys)
        for key, desc in all_keys.items():
            lines.append(f"{key:<{width}}  {desc}")
        QMessageBox.information(self, "Keyboard Shortcuts", "\n".join(lines))

    def _on_copy_last(self) -> None:
        """Copy the last assistant message to clipboard."""
        for msg in reversed(self.chat._messages):
            if msg.get("kind") == "turn" and msg.get("role") == "you":
                text = msg.get("content", "")
                if text:
                    QApplication.clipboard().setText(text)
                break

    def _on_compact(self) -> None:
        """Send the compact RPC to compress context."""
        self._bridge.send_command({"type": "compact"})

    def _on_reload(self) -> None:
        """Restart the pi subprocess to pick up new extensions, skills,
        and configuration, then resume the current session."""
        # Resolve CWD from the session file header before restart.
        if self._current_session_path:
            cwd = self._read_session_cwd(self._current_session_path)
            if cwd:
                self._current_session_cwd = cwd
        self._bridge.restart(
            cwd=str(Path.cwd()),
            session_path=self._current_session_path,
        )
        self.chat.clear()
        self._refresh_session_list()
        # Single delayed call after bridge restart.
        # Both load_history and _refresh_status_bar send RPC commands via
        # stdin; if pi hasn't started yet they queue harmlessly.
        QTimer.singleShot(1000, lambda: (self._bridge.load_history(), self._refresh_status_bar()))

    def _on_switch_session(self, session_path: str) -> None:
        """Switch to a different session and reload conversation."""
        # Resolve CWD, model, and thinking level from session file.
        cwd = self._read_session_cwd(session_path) or str(Path.cwd())
        self._current_session_cwd = cwd
        model_id, provider = self._read_session_model(session_path)
        thinking_level = self._read_session_thinking_level(session_path)

        # Show confirmation dialog.
        if not self._confirm_session_and_apply(
            cwd=cwd, model_id=model_id, provider=provider,
            thinking_level=thinking_level,
        ):
            return  # user cancelled

        self._bridge.send_command({
            "type": "switch_session",
            "sessionPath": session_path,
        })

    def _on_inspect_session(self, session_path: str) -> None:
        """Open a read-only dialog showing the session's messages."""
        from ui.chat_renderer import ChatRenderer

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Inspect: {Path(session_path).stem[:40]}")
        dlg.resize(650, 500)
        layout = QVBoxLayout(dlg)

        viewer = ChatRenderer()

        # Stacked widget: index 0 = native placeholder (instant), index 1 = viewer.
        # Switch to the viewer once the WebEngine-heavy render completes.
        from PySide6.QtWidgets import QStackedWidget
        stack = QStackedWidget()

        placeholder = QLabel("Rendering session…")
        placeholder.setAlignment(Qt.AlignCenter)
        placeholder.setStyleSheet(
            "color: #888; font-size: 14pt;"
            "background: transparent;"
        )
        stack.addWidget(placeholder)  # index 0
        stack.addWidget(viewer)        # index 1
        stack.setCurrentIndex(0)
        layout.addWidget(stack, 1)

        btn_row = QHBoxLayout()
        switch_btn = QPushButton("Switch to this session")
        switch_btn.clicked.connect(lambda: (
            self._on_switch_session(session_path),
            dlg.accept(),
        ))
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        btn_row.addStretch()
        btn_row.addWidget(switch_btn)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        # Show the dialog immediately (placeholder QLabel is native Qt, renders
        # instantly), then populate asynchronously so the WebEngine-heavy
        # rendering doesn't block the UI.
        dlg.show()
        QTimer.singleShot(
            0, lambda: self._populate_inspect(viewer, session_path, dlg, stack)
        )
        dlg.exec()

    def _populate_inspect(
        self,
        viewer: "ChatRenderer",
        session_path: str,
        dlg: QDialog,
        stack: "QStackedWidget | None" = None,
    ) -> None:
        """Parse and render a session file into an already-visible dialog."""
        try:
            viewer.begin_batch()
            with open(session_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    msg = entry.get("message", {}) if isinstance(entry, dict) else None
                    if not isinstance(msg, dict):
                        continue
                    role = msg.get("role", "")
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        parts = []
                        for b in content:
                            if isinstance(b, dict) and b.get("type") == "text":
                                parts.append(b.get("text", ""))
                        text = " ".join(parts)
                    else:
                        text = str(content) if content else ""
                    if not text:
                        continue
                    display_role = "human" if role == "user" else "you"
                    viewer.add_turn(display_role, text)
            viewer.end_batch()
            if stack is not None:
                stack.setCurrentIndex(1)
        except (OSError, UnicodeDecodeError) as e:
            QMessageBox.warning(dlg, "Error", f"Failed to read session:\n{e}")

    def _on_command_requested(self, name: str, remaining: str) -> None:
        """Handle a slash command that needs UI interaction.

        Currently supports:
          - /name  → opens the rename dialog
          - /compact → compact context RPC
          - /new   → opens directory picker (same as Session → New)
          - /export → calls export_html RPC directly
        """
        if name == "name":
            session_path = self._current_session_path
            if session_path:
                current_name = remaining if remaining else ""
                new_name, ok = QInputDialog.getText(
                    self, "Set Session Name", "New name:",
                    text=current_name,
                )
                if ok and new_name:
                    self._bridge.send_command({
                        "type": "set_session_name",
                        "name": new_name,
                    })
        elif name in ("model", "scoped-models"):
            self._on_open_model_picker()
        elif name == "session":
            self._on_session_info()
        elif name in ("resume", "tree", "import"):
            self._on_open_session_dialog()
        elif name == "settings":
            self._on_settings_dialog(1)
        elif name == "quit":
            self.close()
        elif name == "hotkeys":
            self._on_show_hotkeys()
        elif name == "copy":
            self._on_copy_last()
        elif name == "reload":
            self._on_reload()
        elif name == "compact":
            self._on_compact()
        elif name == "new":
            self._on_new_session()
        elif name == "export":
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Export Session",
                str(Path.home() / "session.html"),
                "HTML files (*.html);;All files (*)",
            )
            if path:
                self._bridge.send_command({
                    "type": "export_html",
                    "outputPath": path,
                })
            else:
                # No path — pi uses a default location.
                self._bridge.send_command({"type": "export_html"})

    def _on_rename_session(self, session_path: str, new_name: str) -> None:
        """Set the display name for a session."""
        if session_path == self._current_session_path:
            self._bridge.send_command({
                "type": "set_session_name",
                "name": new_name,
            })
        else:
            # Switch first, then rename on the response handler.
            self._pending_rename = new_name
            self._bridge.send_command({
                "type": "switch_session",
                "sessionPath": session_path,
            })

    def _on_delete_session(self, paths: list[str]) -> None:
        """Delete one or more session files from disk."""
        failed: list[str] = []
        for session_path in paths:
            try:
                p = Path(session_path)
                if p.exists():
                    p.unlink()
            except OSError as e:
                failed.append(f"{Path(session_path).name}: {e}")
        self._refresh_session_list()
        if failed:
            QMessageBox.warning(
                self, "Error",
                f"Failed to delete {len(failed)} session(s):\n"
                + "\n".join(failed[:5])
            )

    def _on_session_switched(self) -> None:
        """Called after new_session or switch_session succeeds.

        Clears the chat, reloads history, and refreshes the
        session list.
        """
        self.chat.clear()
        self._bridge.load_history()

        # Re-apply the chosen model and thinking level after the switch.
        # pi processes RPC commands concurrently, so a ``set_model`` sent
        # before ``new_session``/``switch_session`` can be overwritten when
        # the new session starts with the default model. Sending it again
        # here (after the switch succeeded) guarantees it sticks.
        if self._current_model_id:
            self._bridge.send_command({
                "type": "set_model",
                "provider": self._provider,
                "modelId": self._current_model_id,
            })
        if self._thinking_level:
            self._bridge.send_command({
                "type": "set_thinking_level",
                "level": self._thinking_level,
            })

        self._refresh_session_list()
        self._refresh_status_bar()

        # If a rename was queued before the switch, send it now.
        if self._pending_rename:
            self._bridge.send_command({
                "type": "set_session_name",
                "name": self._pending_rename,
            })
            self._pending_rename = None

    def _session_dir(self) -> Path | None:
        """Resolve the pi session storage directory.

        Returns None if we can't determine the location.
        """
        if self._session_dir_path is not None:
            return self._session_dir_path
        cfg = self._bridge._pi_config_dir
        if cfg:
            self._session_dir_path = Path(cfg) / "sessions"
        else:
            self._session_dir_path = Path.home() / ".pi" / "agent" / "sessions"
        if not self._session_dir_path.is_dir():
            self._session_dir_path = None
        return self._session_dir_path

    def _refresh_session_list(self) -> None:
        """Re-scan the session directory and update the session dialog tree.

        Only refreshes if the dialog is currently visible.
        """
        dlg = self._session_dialog
        if dlg is not None and dlg.isVisible():
            dlg.refresh_sessions(
                str(self._session_dir()) if self._session_dir() else None,
                self._current_session_path,
            )

    # ── helpers ───────────────────────────────────────────────────

    def _read_enabled_model_ids(self) -> set[str]:
        """Read enabled model IDs from pi's settings.json."""
        try:
            data = json.loads(
                (Path.home() / ".pi" / "agent" / "settings.json").read_text()
            )
            return set(data.get("enabledModels", []))
        except (OSError, json.JSONDecodeError):
            return set()

    # ── slots: model picker ──────────────────────────────────

    def _on_open_model_picker(self) -> None:
        """Open the model picker dialog and send ``set_model`` on accept."""
        if not self._available_models:
            # Models not loaded yet — request and defer.
            self._bridge.send_command({"type": "get_available_models"})
            QMessageBox.information(
                self,
                "Model Picker",
                "Model list is being loaded.  Please try again in a moment.",
            )
            return

        enabled_ids = self._read_enabled_model_ids()

        dlg = ModelPickerDialog(self._available_models, enabled_ids, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            if dlg.selected_model_id and dlg.selected_provider:
                self._bridge.send_command({
                    "type": "set_model",
                    "provider": dlg.selected_provider,
                    "modelId": dlg.selected_model_id,
                })

    # ── slots: session management ──────────────────────────────

    def _on_get_state(self, data: dict) -> None:
        """Handle ``get_state`` response — update model and session info."""
        # Update current session path.
        session_file = data.get("sessionFile")
        if session_file:
            self._current_session_path = str(session_file)
            # A brand-new session's file has no header yet, so the read
            # returns None.  Keep the cwd we already know rather than
            # dropping it and falling back to the process cwd.
            resolved = self._read_session_cwd(self._current_session_path)
            if resolved:
                self._current_session_cwd = resolved
            self._update_path_label()
            dlg = self._session_dialog
            if dlg is not None and dlg.isVisible():
                dlg.set_current_session(self._current_session_path)

        # Update model label.
        model = data.get("model")
        if isinstance(model, dict):
            provider = str(model.get("provider", ""))
            model_id = str(model.get("id", ""))
            if model_id != self._current_model_id:
                # The model changed — reset the per-model thinking levels
                # cache so the menu reflects the new model's capabilities.
                self._available_thinking_levels = []
            self._provider = provider
            self._current_model_id = model_id
            self._update_pricing_badge()  # current model now known
            thinking_level = str(data.get("thinkingLevel", ""))
            self._thinking_level = thinking_level
            self._update_thinking_border()
            model_name = model.get("name") or model.get("id") or "?"
            parts: list[str] = []
            if self._provider:
                parts.append(f"({self._provider})")
            parts.append(model_name)
            self._model_label.setText(" ".join(parts))
            self._thinking_label.setText(thinking_level if thinking_level else "-")

            # Update modality indicators from config (baseline)
            model_input = model.get("input", ["text"])
            self._modalities = list(model_input) if isinstance(model_input, list) else []
            self._update_modality_icons()

            # Query backend for authoritative modality info
            base_url = model.get("baseUrl", "")
            model_id = model.get("id", "")
            if base_url and model_id:
                self._query_backend_capabilities(base_url, model_id)

    # ── model capability queries ────────────────────────────────

    def _update_modality_icons(self) -> None:
        """Set icon text based on model capabilities.

        Empty text hides the icon; the emoji shows it.  This is more
        reliable than setVisible() across Qt/emoji combinations.
        """
        self._vision_icon.setText("\U0001f441\ufe0f" if "image" in self._modalities else "")
        self._audio_icon.setText("\U0001f3a4" if "audio" in self._modalities else "")

    def _query_backend_capabilities(self, base_url: str, model_id: str) -> None:
        """Query the model backend's /v1/models endpoint for authoritative
        capability info (input_modalities).  Only known to work with
        llama.cpp; other providers are skipped.

        Queries synchronously — for a local backend this is < 50 ms.
        """
        import json, urllib.request

        url = base_url.rstrip("/") + "/models"
        if "localhost" not in url and "127.0.0.1" not in url:
            return

        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode())
        except (OSError, json.JSONDecodeError, ValueError):
            return

        for entry in data.get("data", []):
            if entry.get("id") == model_id:
                arch = entry.get("architecture", {})
                modalities = arch.get("input_modalities", [])
                if isinstance(modalities, list):
                    merged = list(self._modalities)
                    changed = False
                    for m in modalities:
                        if m not in merged:
                            merged.append(m)
                            changed = True
                    if changed:
                        self._modalities = merged
                        self._update_modality_icons()
                break

    def _on_history_turn(self, role: str, content: str, _ts: str) -> None:
        # Map pi roles to chat renderer roles.
        # pi roles: "user", "assistant", "toolResult", "bashExecution"
        display_role = "human" if role == "user" else "you"
        self.chat.begin_batch()
        self.chat.add_turn(display_role, content)
        if not self._history_batch_pending:
            self._history_batch_pending = True
            QTimer.singleShot(0, self._flush_history_batch)

    def _on_history_thinking(self, text: str, _ts: str) -> None:
        # History thinking bubbles start collapsed.
        self.chat.begin_batch()
        self.chat.add_thinking(text)
        if not self._history_batch_pending:
            self._history_batch_pending = True
            QTimer.singleShot(0, self._flush_history_batch)

    def _flush_history_batch(self) -> None:
        """Render all accumulated history messages in one shot."""
        self._history_batch_pending = False
        self.chat.end_batch()

    # ── slots: extension UI ───────────────────────────────────────

    def _on_extension_ui_dialog(
        self, request_id: str, method: str, title: str, data: dict
    ) -> None:
        """Show a Qt dialog for a pi ``extension_ui_request`` and send the
        response back through the bridge."""
        response: dict

        if method == "confirm":
            message = str(data.get("message", ""))
            reply = QMessageBox.question(
                self, title, message,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            response = {"confirmed": reply == QMessageBox.StandardButton.Yes}

        elif method == "select":
            options_raw = data.get("options", [])
            options = (
                [str(o) for o in options_raw]
                if isinstance(options_raw, list) else []
            )
            item, ok = QInputDialog.getItem(
                self, title, "Choose:", options, 0, False,
            )
            if ok:
                response = {"value": item}
            else:
                response = {"cancelled": True}

        elif method == "input":
            placeholder = str(data.get("placeholder", ""))
            text, ok = QInputDialog.getText(self, title, placeholder)
            if ok:
                response = {"value": text}
            else:
                response = {"cancelled": True}

        elif method == "editor":
            prefill = str(data.get("prefill", ""))
            dlg = QDialog(self)
            dlg.setWindowTitle(title)
            dlg.resize(500, 400)
            layout = QVBoxLayout(dlg)
            editor = QTextEdit()
            editor.setPlainText(prefill)
            layout.addWidget(editor)
            buttons = QDialogButtonBox(
                QDialogButtonBox.StandardButton.Ok
                | QDialogButtonBox.StandardButton.Cancel,
            )
            buttons.accepted.connect(dlg.accept)
            buttons.rejected.connect(dlg.reject)
            layout.addWidget(buttons)
            if dlg.exec() == QDialog.DialogCode.Accepted:
                response = {"value": editor.toPlainText()}
            else:
                response = {"cancelled": True}

        else:
            return  # unknown method, don't respond

        self._bridge.send_extension_ui_response(request_id, response)

    def _on_extension_ui_notify(self, message: str, notify_type: str) -> None:
        """Show an extension notification in the transcript.

        This is how an extension reports what a command did — `/ponytail lite`
        answers here and nowhere else, so printing to stderr alone makes a
        working command look broken.
        """
        print(
            f"[notify] [{notify_type}] {message}",
            flush=True,
        )
        # Startup chatter ("llama-server starting", "Ponytail loaded") would sit
        # above the first exchange on every launch.  Warnings and errors are
        # never suppressed.
        if notify_type == "info" and not self._first_turn_sent:
            return
        self.chat.add_activity(message, notify_type)

    def _on_extension_ui_status(self, key: str, text: str) -> None:
        """Handle a setStatus extension_ui_request.

        When *text* is non-empty, store/update the entry for *key*.
        When *text* is empty, remove the entry (status was cleared).

        Extensions colour their status lines with ANSI escapes for a terminal;
        this label is PlainText, so they would show up as `[38;5;102m`.  Strip
        them here, once, rather than at every redraw.
        """
        text = _ANSI_ESCAPE.sub("", text)
        if text:
            self._status_entries[key] = text
        else:
            self._status_entries.pop(key, None)
        self._update_status_extras()

    def _update_status_extras(self) -> None:
        """Rebuild the status extras label from current entries.

        One extension's status per line: these are independent plugins, and
        joined with spaces they reflowed into a single paragraph as soon as the
        first one wrapped.
        """
        parts = [v for v in self._status_entries.values() if v]
        if not parts:
            self._extras_section.set_content(False)
            return
        self._status_extras_label.setText("\n".join(parts))
        self._extras_section.set_content(True)

    def _update_pricing_badge(self) -> None:
        """Reflect the active model's peak/off-peak status in row 2.

        Reloads schedules from QSettings so pricing edits apply without a
        restart. Hidden when the active model is in no pricing schedule.
        """
        self._pricing_schedules = load_schedules(self._settings)
        status = status_for(
            self._pricing_schedules, self._current_model_id, now_utc()
        )
        if status is None:
            self._pricing_badge.setVisible(False)
            return
        if status == "peak":
            text, color = "\u26a1 Peak", "#d95f02"   # amber
        else:
            text, color = "Off-peak", "#4caf50"      # green
        self._pricing_badge.setText(text)
        self._pricing_badge.setStyleSheet(
            "QLabel {"
            f"  font-size: 10px; padding: 0 8px; border-radius: 3px;"
            f"  color: white; background: {color};"
            "}"
        )
        self._pricing_badge.setToolTip(self._pricing_tooltip())
        self._pricing_badge.setVisible(True)

    def _pricing_tooltip(self) -> str:
        schedule = next(
            (s for s in self._pricing_schedules
             if self._current_model_id in s.models),
            None,
        )
        local_now = now_utc().astimezone()
        if schedule is None:
            return f"Local time: {local_now:%H:%M} {local_now.tzname()}"
        local = ", ".join(local_equivalents(schedule)) or "none"
        return (
            f"Local time: {local_now:%H:%M} {local_now.tzname()}\n"
            f"Peak days: {format_days(schedule.days)} (UTC)\n"
            f"Peak (local): {local}"
        )

    # ── slots: status bar ────────────────────────────────────────

    def _on_response_received(self, command: str, response: object) -> None:
        """Route RPC responses to the appropriate handler."""
        if not isinstance(response, dict):
            return
        if not response.get("success"):
            # Graceful error handling for failed commands (e.g., sending
            # audio/image to a model that doesn't support it). Show the
            # error in the chat and reset busy state so the user can
            # continue.
            if command in ("prompt", "steer", "follow_up", "switch_session",
                           "new_session", "clone", "fork"):
                err = response.get("error", "Command failed")
                # Truncate verbose API errors to the first line
                summary = err.split("\n")[0][:300]
                self.chat.add_turn("system", f"\u26a0\ufe0f {summary}")
                self._on_busy(False)
            return
        data = response.get("data")
        if not isinstance(data, dict):
            return

        if command == "get_state":
            if hasattr(self, "_on_info_get_state"):
                self._on_info_get_state(data)
                del self._on_info_get_state
                return  # Don't double-handle
            self._on_get_state(data)
        elif command == "get_available_models":
            models = data.get("models", [])
            if isinstance(models, list):
                self._available_models = models
        elif command == "get_available_thinking_levels":
            levels = data.get("levels", [])
            if isinstance(levels, list):
                self._available_thinking_levels = [str(l) for l in levels]
        elif command == "set_model":
            self._refresh_status_bar()
        elif command == "cycle_model":
            self._refresh_status_bar()
        elif command == "get_commands":
            cmds = data.get("commands", [])
            if isinstance(cmds, list):
                self._command_palette.set_dynamic_commands(cmds)
                self._show_skills(cmds)
            # A reply proves pi finished starting, so its session_start hook
            # has written the tools manifest — the startup timer can fire
            # before that (pi takes seconds to load its extensions).
            self._refresh_tool_list()
        elif command == "new_session":
            cancelled = data.get("cancelled", False)
            if not cancelled:
                self._on_session_switched()
        elif command == "switch_session":
            cancelled = data.get("cancelled", False)
            if not cancelled:
                self._on_session_switched()
        elif command == "set_session_name":
            self._refresh_session_list()
        elif command == "clone":
            cancelled = data.get("cancelled", False)
            if not cancelled:
                self._on_session_switched()
        elif command == "get_session_stats":
            if hasattr(self, "_on_info_stats"):
                self._on_info_stats(data)
                del self._on_info_stats
                return
            tokens = data.get("tokens")
            if isinstance(tokens, dict):
                inp = int(tokens.get("input", 0) or 0)
                out = int(tokens.get("output", 0) or 0)
                cache = int(tokens.get("cacheRead", 0) or 0)
                parts: list[str] = []
                if inp:
                    parts.append(f"↑{_fmt_tokens(inp)}")
                if out:
                    parts.append(f"↓{_fmt_tokens(out)}")
                if cache:
                    parts.append(f"R{_fmt_tokens(cache)}")
                hit = _cache_hit(inp, cache)
                if hit:
                    parts.append(hit)
                if parts:
                    self._tokens_label.setText(" ".join(parts))
                else:
                    self._tokens_label.setText("\u00a0")
            self._context_label.setText(_format_context_usage(data.get("contextUsage")))
            try:
                cost = float(data.get("cost") or 0)
            except (TypeError, ValueError):
                cost = 0.0
            if cost:
                self._cost_label.setText(f"Session cost: ${cost:.2f}")
                self._refresh_memory_cost()
            # Visible only once the rounded figure says something: at two
            # decimals a fraction of a cent would read as a flat $0.00.
            self._cost_label.setVisible(round(cost, 2) > 0)

    #: Tagging spend changes only when the tagger runs, and reading it opens
    #: another process's database, so it is refreshed on a slow throttle.
    MEMORY_REFRESH_SECONDS = 30.0

    def _refresh_memory_cost(self) -> None:
        """Show what tagging this session has cost, if anything has."""
        now = time.monotonic()
        if now - self._memory_checked_at < self.MEMORY_REFRESH_SECONDS:
            return
        self._memory_checked_at = now
        session_id = memory_cost.session_uuid(self._current_session_path)
        spent = memory_cost.session_tag_spend(session_id)
        if not spent:
            self._memory_label.setVisible(False)
            return
        calls, cost = spent
        noun = "call" if calls == 1 else "calls"
        self._memory_label.setText(f"Memory tagging: ${cost:.4f} ({calls} {noun})")
        self._memory_label.setVisible(True)

    def _fold_setting(self, key: str, default: bool) -> bool:
        """The remembered fold state of a side-panel section."""
        return bool(
            self._settings.value(f"panel/{key}_expanded", int(default), type=int)
        )

    def _remember_fold(self, key: str, expanded: bool) -> None:
        self._settings.setValue(f"panel/{key}_expanded", 1 if expanded else 0)
        self._settings.sync()

    def _show_skills(self, commands: list) -> None:
        """Fill the Skills block from pi's ``get_commands`` reply.

        ``get_commands`` covers extension commands, prompt templates and
        skills alike; only the skills are named here.  Their names arrive
        prefixed ``skill:`` for invocation, which the caption already says.
        """
        skills = [
            c for c in commands
            if isinstance(c, dict) and c.get("source") == "skill"
        ]
        names = [
            str(c.get("name", "")).removeprefix("skill:") for c in skills
        ]
        tip = "\n".join(
            f"{n} \u2014 {c.get('description') or ''}".rstrip(" \u2014")
            for n, c in zip(names, skills)
        )
        self._show_panel_list(
            self._skills_section, self._skills_label, names, tip
        )

    def _refresh_tool_list(self) -> None:
        """Fill the Tools block from the manifest pi's extension wrote.

        RPC has no command that lists tools, so the llm-thalamus-tools
        extension writes the active set at session start.  A missing file
        just leaves the block hidden.
        """
        cfg = self._bridge._pi_config_dir
        base = Path(cfg) if cfg else Path.home() / ".pi" / "agent"
        try:
            data = json.loads((base / "thalamus-tools.json").read_text())
            names = [str(n) for n in data.get("tools", [])]
        except (OSError, ValueError, AttributeError):
            names = []
        self._show_panel_list(
            self._tools_section, self._tools_label, sorted(names), ""
        )

    @staticmethod
    def _show_panel_list(
        section: _Section, label: QLabel, names: list[str], tooltip: str
    ) -> None:
        """Show *names* in *label*, or hide the whole *section* if there are none."""
        names = [n for n in names if n]
        label.setText(", ".join(names))
        if tooltip:
            label.setToolTip(tooltip)
        section.set_content(bool(names))

    def _refresh_status_bar(self) -> None:
        """Request fresh state and stats from pi; update local info."""
        self._update_path_label()
        self._refresh_session_list()
        self._refresh_tool_list()
        self._bridge.send_command({"type": "get_state"})
        self._bridge.send_command({"type": "get_session_stats"})
        self._bridge.send_command({"type": "get_commands"})
        self._bridge.send_command({"type": "get_available_models"})
        self._bridge.send_command({"type": "get_available_thinking_levels"})
        self._update_pricing_badge()

    def _update_path_label(self) -> None:
        """Update the path label with active session's CWD and optional git branch.

        Falls back to the process CWD (``Path.cwd()``) before any session
        has been resolved — during the brief window between startup and the
        first ``get_state`` response.
        """
        cwd = Path(self._current_session_cwd) if self._current_session_cwd else Path.cwd()
        home = Path.home()
        try:
            short = f"~/{cwd.relative_to(home)}" if cwd.is_relative_to(home) else str(cwd)
        except ValueError:
            short = str(cwd)
        branch = _git_branch(cwd)
        if branch:
            self._path_label.setText(f"{short} ({branch})")
        else:
            self._path_label.setText(short)

    @staticmethod
    def _read_session_cwd(session_file: str) -> str | None:
        """Read ``cwd`` from a session file's JSONL header (first line)."""
        import json
        try:
            with open(session_file, "r", encoding="utf-8") as f:
                first = f.readline()
            if not first:
                return None
            header = json.loads(first)
            cwd = header.get("cwd")
            return str(cwd) if cwd else None
        except (OSError, json.JSONDecodeError, ValueError):
            return None

    @staticmethod
    def _read_session_model(session_file: str) -> tuple[str, str]:
        """Read the last ``model_change`` entry from a session file.

        Returns ``(provider, model_id)``, or ``("", "")`` if none found.
        """
        import json
        provider = ""
        model_id = ""
        try:
            with open(session_file, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") == "model_change":
                        pid = entry.get("provider", "")
                        mid = entry.get("modelId", "")
                        if pid and mid:
                            provider = str(pid)
                            model_id = str(mid)
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return provider, model_id

    @staticmethod
    def _read_session_thinking_level(session_file: str) -> str:
        """Read the last ``thinking_level_change`` entry from a session file.

        Returns the level string, or ``""`` if none found.
        """
        import json
        level = ""
        try:
            with open(session_file, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") == "thinking_level_change":
                        lv = entry.get("thinkingLevel", "")
                        if lv:
                            level = str(lv)
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        return level



# ── helpers ──────────────────────────────────────────────────────────


def _git_branch(cwd: Path) -> str:
    """Return the current git branch name, or empty string on failure."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=2,
        )
        branch = result.stdout.strip()
        if result.returncode == 0 and branch and branch != "HEAD":
            return branch
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return ""


def _cache_hit(uncached_input: int, cached: int) -> str:
    """Cache hit rate as a bracketed percentage, or "" when it is not reported.

    pi splits prompt tokens into input (miss) and cacheRead (hit), so the rate
    is cached / (input + cached) — the figure the provider bills on.  A
    provider that reports no cache reads has no rate to show; printing 0%
    would claim a measurement nobody made.
    """
    total = uncached_input + cached
    if not cached or not total:
        return ""
    return f"({100 * cached / total:.0f}%)"


def _format_context_usage(ctx: Any) -> str:
    """Render pi's context usage as tokens of the window, not just a percentage.

    A bare percentage hides the two numbers that matter — how full the window is
    and how big it is — and the panel already has the space for both. Falls back
    to the percentage alone when pi reports no window size.
    """
    if not isinstance(ctx, dict):
        return "\u00a0"
    pct = ctx.get("percent")
    tokens = ctx.get("tokens")
    window = ctx.get("contextWindow")
    try:
        tokens_n = int(tokens) if tokens is not None else None
        window_n = int(window) if window is not None else None
    except (TypeError, ValueError):
        tokens_n = window_n = None

    if tokens_n is not None and window_n:
        text = f"Context: {_fmt_tokens(tokens_n)} / {_fmt_tokens(window_n)}"
        if pct is not None:
            text += f" ({float(pct):.0f}%)"
        return text
    if pct is not None:
        return f"Context: {float(pct):.0f}%"
    return "\u00a0"


def _fmt_tokens(count: int) -> str:
    """Format a token count with k / M suffix."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 1_000:
        return f"{count // 1_000}k"
    return str(count)
