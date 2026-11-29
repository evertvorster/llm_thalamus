"""PiRPCBridge — spawns pi --mode rpc and emits Qt signals from its event stream."""

from __future__ import annotations

import json
import sys

from PySide6.QtCore import (
    QObject,
    QProcess,
    QProcessEnvironment,
    Signal,
)


class PiRPCBridge(QObject):
    """Spawns `pi --mode rpc` as a subprocess and emits Qt signals from the RPC event stream.

    The reader thread reads JSONL from pi's stdout and routes each event to the
    appropriate signal.  Qt signals are thread-safe, so emitting from the reader
    thread is safe.

    Constructor args:
        pi_config_dir:  If non-empty, set as ``PI_CODING_AGENT_DIR`` in the
                        subprocess environment.  Default ``""`` (no override).
    """

    # ── message streaming (identity-based) ─────────────────────────────
    # pi labels every streaming chunk with its block type and ``contentIndex``,
    # and delimits blocks with ``*_start`` / ``*_end``.  We keep that identity
    # instead of inferring placement from arrival order, so a delta always
    # lands in the block it belongs to.
    stream_message_started = Signal(int, object)  # msg_seq, assistant message
    block_started = Signal(int, str, object)      # content_index, kind, meta
    block_delta = Signal(int, str, str)           # content_index, kind, delta
    block_finished = Signal(int, str, object)     # content_index, kind, payload
    stream_message_settled = Signal(int, object)  # msg_seq, authoritative message

    # ── thinking / reasoning blocks ─────────────────────────────────────
    thinking_level_changed = Signal(str)   # level: "off"|"minimal"|...|"max"

    # ── tool execution ──────────────────────────────────────────────────
    tool_execution_start = Signal(str, str, dict)   # toolCallId, toolName, args
    tool_execution_update = Signal(str, str, object) # toolCallId, partial_text, details
    tool_execution_end = Signal(str, str, str, bool, object) # toolCallId, toolName,
                                                               #   result_text, isError, details

    # ── lifecycle ───────────────────────────────────────────────────────
    busy_changed = Signal(bool)
    agent_settled = Signal()
    error = Signal(str)

    # ── history loading ─────────────────────────────────────────────────
    history_turn = Signal(str, str, str)   # role, content, timestamp
    history_thinking = Signal(str, str)     # thinking_text, timestamp

    # ── command acknowledgement ─────────────────────────────────────────
    response_received = Signal(str, object)   # command name, response object

    # ── compaction ──────────────────────────────────────────────────────
    compact_start = Signal(str)          # reason: "manual"|"threshold"|"overflow"
    compact_end = Signal(str, object)    # reason, result dict or None

    # ── session entries ─────────────────────────────────────────────────
    entry_appended = Signal(str, object)   # entry_type, entry dict

    # ── extension UI ────────────────────────────────────────────────────
    extension_ui_dialog = Signal(str, str, str, object)  # request_id, method,
                                                          #   title, data_dict
    extension_ui_notify = Signal(str, str)                # message, notify_type
    extension_ui_status = Signal(str, str)                # status_key, status_text

    # ────────────────────────────────────────────────────────────────────

    def __init__(self, pi_config_dir: str = "", parent: QObject | None = None):
        super().__init__(parent)
        self._pi_config_dir: str = pi_config_dir
        self._process: QProcess | None = None
        # Bumped on every spawn, so a signal from a process that has already
        # been replaced (or shut down) is recognisable and ignored.
        self._generation: int = 0
        # Partial line left over between readyRead deliveries.  Bytes, not text:
        # a delivery can end mid-character, and decoding each delivery on its own
        # would turn the two halves of one character into `?` twice.
        self._stdout_buffer: bytes = b""
        # Commands issued before pi reports ``started`` — replayed then.
        self._outbox: list[str] = []
        # Monotonic id for assistant messages, so streaming blocks have a
        # stable address across incremental updates and full re-renders.
        self._assistant_msg_seq: int = 0

    # ── public API ──────────────────────────────────────────────────────

    def start(self, resume: bool = True, session_path: str | None = None) -> None:
        """Spawn ``pi --mode rpc`` and wire its output to the event router.

        Args:
            resume:       If True, auto-resume the most recent session (``-c``).
            session_path: If given, resume a specific session (``--session``).
                          Overrides ``resume``.
        """
        if session_path:
            args = ["--session", str(session_path)]
        else:
            args = ["-c"] if resume else []
        self._spawn(args)

    def submit_message(
        self, text: str, images: list[dict] | None = None,
        audio: list[dict] | None = None,
    ) -> None:
        """Send a user prompt to pi."""
        cmd: dict = {"type": "prompt", "message": text}
        if images:
            cmd["images"] = images
        if audio:
            cmd["audio"] = audio
        self._send(cmd)

    def send_command(self, cmd: dict) -> None:
        """Send an arbitrary RPC command (e.g. set_model, new_session)."""
        self._send(cmd)

    def send_extension_ui_response(
        self, request_id: str, response: dict
    ) -> None:
        """Send an ``extension_ui_response`` back to pi.

        Called from the main thread (Qt slot) after the user has responded
        to a permission / input dialog.
        """
        self._send(
            {"type": "extension_ui_response", "id": request_id, **response}
        )

    def load_history(self) -> None:
        """Request the whole session history from pi.

        Uses ``get_entries`` rather than ``get_messages``: the latter returns
        pi's *active context*, which after a compaction is the summary plus the
        retained range — so a compacted session would load as a fraction of
        itself.  ``get_entries`` is the session as stored, pre-compaction
        history included.  Responses arrive as ``history_turn`` signals.
        """
        self._send({"type": "get_entries"})

    def restart(self, cwd: str, session_path: str | None = None) -> None:
        """Shutdown pi and restart it from *cwd* (a new working directory).

        After ``_on_new_session`` picks a directory different from the current
        CWD, the bridge must be restarted because pi's CWD is set at process
        launch and cannot change.

        When *session_path* is provided, pi resumes that specific session.
        When ``None`` (default), pi auto‑resumes the most recent session with
        the ``-c`` flag.
        """
        self.shutdown()

        args = ["--session", str(session_path)] if session_path else ["-c"]
        self._spawn(args, cwd=cwd)

        # Reset any stale busy state from the previous process.
        self.busy_changed.emit(False)

    def shutdown(self) -> None:
        """Stop pi.  Safe to call when it is not running."""
        # Invalidate the outgoing process first: its ``finished`` signal may
        # arrive while the next one is already up, and must be ignored.
        self._generation += 1
        self._outbox.clear()
        self._stdout_buffer = b""

        proc = self._process
        self._process = None
        if proc is None:
            return
        if proc.state() != QProcess.ProcessState.NotRunning:
            proc.terminate()
            if not proc.waitForFinished(5000):
                proc.kill()
                proc.waitForFinished(3000)
        proc.deleteLater()

    # ── process plumbing ────────────────────────────────────────────────

    def _spawn(self, args: list[str], cwd: str | None = None) -> None:
        """Start ``pi --mode rpc`` in a QProcess and wire its output up.

        All of this runs on the GUI thread, deliberately.  A reading
        ``threading.Thread`` is Python running off the GUI thread, and CPython's
        cyclic GC can then run there and destroy a Qt object that Python owns —
        which Qt forbids, and which showed up as a segfault inside
        ``QWidget::~QWidget`` while a long session's history was being parsed.
        One process, one thread, no class of that bug.
        """
        self._generation += 1
        generation = self._generation

        env = QProcessEnvironment.systemEnvironment()
        if self._pi_config_dir:
            env.insert("PI_CODING_AGENT_DIR", self._pi_config_dir)
        # pi must not phone home (package checks, update notices) behind a
        # desktop app's back: the user updates pi themselves, deliberately.
        env.insert("PI_OFFLINE", "1")

        proc = QProcess(self)
        proc.setProcessEnvironment(env)
        # pi's diagnostics belong in the journal, as they were when stderr was
        # inherited from a Popen child.
        proc.setProcessChannelMode(
            QProcess.ProcessChannelMode.ForwardedErrorChannel
        )
        if cwd:
            proc.setWorkingDirectory(cwd)
        proc.setProgram("pi")
        proc.setArguments(["--mode", "rpc", *args])

        proc.readyReadStandardOutput.connect(
            lambda: self._on_stdout(generation)
        )
        proc.started.connect(lambda: self._flush_outbox(generation))
        proc.finished.connect(
            lambda code, status: self._on_finished(generation, code, status)
        )
        proc.errorOccurred.connect(
            lambda err: self._on_process_error(generation, err)
        )

        self._process = proc
        self._stdout_buffer = b""
        proc.start()

    def _send(self, cmd: dict) -> None:
        line = json.dumps(cmd, ensure_ascii=False, separators=(",", ":")) + "\n"
        proc = self._process
        if proc is None or proc.state() != QProcess.ProcessState.Running:
            # pi is not up yet (startup, or a restart in flight): hold the
            # command and replay it once the process reports ``started``.
            self._outbox.append(line)
            return
        proc.write(line.encode("utf-8"))

    def _flush_outbox(self, generation: int) -> None:
        proc = self._process
        if (
            generation != self._generation
            or proc is None
            or proc.state() != QProcess.ProcessState.Running
            or not self._outbox
        ):
            return
        pending, self._outbox = self._outbox, []
        for line in pending:
            proc.write(line.encode("utf-8"))

    def _on_stdout(self, generation: int) -> None:
        proc = self._process
        if generation != self._generation or proc is None:
            return
        # Buffer bytes and decode whole lines: a delivery can split a multi-byte
        # character, and decoding it in halves corrupts it.
        self._stdout_buffer += bytes(proc.readAllStandardOutput())
        while b"\n" in self._stdout_buffer:
            raw, self._stdout_buffer = self._stdout_buffer.split(b"\n", 1)
            self._handle_line(raw.decode("utf-8", "replace"))

    def _handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            print(f"[pi_bridge] bad JSON: {line!r}", file=sys.stderr)
            return
        self._route_event(event)

    def _on_finished(
        self, generation: int, exit_code: int, _status: object
    ) -> None:
        if generation != self._generation:
            return
        self._outbox.clear()
        if exit_code != 0:
            print(
                f"[pi_bridge] pi exited with code {exit_code}",
                file=sys.stderr,
            )

    def _on_process_error(self, generation: int, err: object) -> None:
        if generation != self._generation:
            return
        if err == QProcess.ProcessError.FailedToStart:
            self.error.emit("pi failed to start")
        elif err == QProcess.ProcessError.Crashed:
            self.error.emit("pi crashed")

    def _route_event(self, event: dict) -> None:
        et = event.get("type", "")

        # ── bracketing ─────────────────────────────────────────
        if et == "agent_start":
            self.busy_changed.emit(True)
            return
        if et == "agent_end":
            self.busy_changed.emit(False)
            return
        if et == "turn_start":
            # Turn boundaries no longer drive rendering — blocks carry their own
            # identity.  Busy state comes from agent_start / agent_end.
            return

        # ── message lifecycle ────────────────────────────
        if et == "message_start":
            # pi emits message_start for every message (assistant, tool results).
            # Only assistant messages carry streaming content blocks.
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                self._assistant_msg_seq += 1
                self.stream_message_started.emit(self._assistant_msg_seq, message)
            return
        if et == "turn_end":
            # turn_end brackets a turn; message_end carries the authoritative
            # message, so there is nothing to do here.
            return

        # ── message updates (streaming text + thinking) ───────
        if et == "message_update":
            self._route_message_update(event)
            return
        if et == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("role") == "assistant":
                # The authoritative final message.  The renderer reconciles from
                # it, which also covers aborted / failed streams where a block
                # never received its ``*_end``.
                self.stream_message_settled.emit(
                    self._assistant_msg_seq, message
                )
                stop_reason = str(message.get("stopReason", ""))
                if stop_reason and stop_reason not in (
                    "stop", "toolUse", "deferred",
                ):
                    detail = str(message.get("errorMessage") or "").strip()
                    text = f"stream ended \u2014 {stop_reason}"
                    self.error.emit(f"{text}: {detail}" if detail else text)
            return

        # ── tool execution ────────────────────────────────────
        if et == "tool_execution_start":
            self.tool_execution_start.emit(
                event.get("toolCallId", ""),
                event.get("toolName", ""),
                event.get("args", {}),
            )
            return
        if et == "tool_execution_update":
            partial_result = event.get("partialResult", {})
            self.tool_execution_update.emit(
                event.get("toolCallId", ""),
                _extract_text_from_content(partial_result),
                partial_result.get("details") if isinstance(partial_result, dict) else {},
            )
            return
        if et == "tool_execution_end":
            result = event.get("result", {})
            self.tool_execution_end.emit(
                event.get("toolCallId", ""),
                event.get("toolName", ""),
                _extract_text_from_content(result),
                event.get("isError", False),
                result.get("details") if isinstance(result, dict) else None,
            )
            return

        # ── errors ────────────────────────────────────────────
        if et == "auto_retry_end":
            if not event.get("success", True):
                self.error.emit(event.get("finalError", "Unknown error"))
            return

        # ── compaction ────────────────────────────────────────
        if et == "compaction_start":
            self.compact_start.emit(event.get("reason", "unknown"))
            return
        if et == "compaction_end":
            self.compact_end.emit(
                event.get("reason", "unknown"),
                event.get("result", None),
            )
            return

        # ── command acknowledgements ──────────────────────────
        if et == "response":
            self.response_received.emit(
                event.get("command", ""),
                event,
            )
            # Handle get_entries — emit structured history so tool
            # calls and results render as tool stacks rather than
            # separate chat bubbles, and thinking blocks are preserved.
            if event.get("command") == "get_entries" and event.get("success"):
                data = event.get("data", {})
                if not isinstance(data, dict):
                    data = {}
                entries = data.get("entries", [])
                self._emit_structured_history(
                    active_path_messages(entries, data.get("leafId"))
                )
            return

        # ── session entry appended ───────────────────────────
        if et == "entry_appended":
            entry = event.get("entry", {})
            if isinstance(entry, dict):
                self.entry_appended.emit(
                    str(entry.get("type", "")), entry
                )
            return

        # ── agent settled (after extension cleanup) ──────────
        if et == "agent_settled":
            self.agent_settled.emit()
            return

        # ── thinking level change ────────────────────────────
        if et == "thinking_level_changed":
            level = event.get("level", "")
            if level:
                self.thinking_level_changed.emit(level)
            return

        # ── extension UI requests ───────────────────────────
        if et == "extension_ui_request":
            self._route_extension_ui(event)
            return

        # ── unrecognised ──────────────────────────────────────
        print(
            f"[pi_bridge] unrecognised event type: {et}",
            file=sys.stderr,
        )

    def _route_message_update(self, event: dict) -> None:
        """Route one streaming content-block update.

        Every chunk pi sends is labelled with both its block type and its
        ``contentIndex``, and ``*_start`` / ``*_end`` delimit the blocks.  We
        keep that identity so a delta always lands in the block it belongs to.
        """
        ame = event.get("assistantMessageEvent")
        if not isinstance(ame, dict):
            return
        at = ame.get("type", "")

        # The agent loop translates provider-level start/done/error into
        # message_start / message_end, so they normally never reach us here.
        if at in ("start", "done", "error"):
            return

        idx = ame.get("contentIndex")
        if not isinstance(idx, int):
            print(
                f"[pi_bridge] content update without contentIndex: {at}",
                file=sys.stderr,
            )
            return

        if at == "text_start":
            self.block_started.emit(idx, "reply", None)
        elif at == "text_delta":
            self.block_delta.emit(idx, "reply", str(ame.get("delta", "")))
        elif at == "text_end":
            self.block_finished.emit(idx, "reply", ame.get("content"))
        elif at == "thinking_start":
            self.block_started.emit(idx, "thinking", None)
        elif at == "thinking_delta":
            self.block_delta.emit(idx, "thinking", str(ame.get("delta", "")))
        elif at == "thinking_end":
            self.block_finished.emit(idx, "thinking", ame.get("content"))
        elif at == "toolcall_start":
            self.block_started.emit(
                idx,
                "tool",
                {"id": ame.get("id", ""), "toolName": ame.get("toolName", "")},
            )
        elif at == "toolcall_delta":
            self.block_delta.emit(idx, "tool", str(ame.get("delta", "")))
        elif at == "toolcall_end":
            self.block_finished.emit(idx, "tool", ame.get("toolCall"))
        else:
            print(
                f"[pi_bridge] unrecognised message update type: {at}",
                file=sys.stderr,
            )

    # ── extension UI routing ───────────────────────────────────

    def _route_extension_ui(self, event: dict) -> None:
        """Route an ``extension_ui_request`` to the appropriate signal."""
        method = event.get("method", "")
        request_id = str(event.get("id", ""))

        if method in ("select", "confirm", "input", "editor"):
            # Dialog methods — pi blocks waiting for a response.
            title = str(event.get("title") or "")
            data: dict[str, object] = {}
            for key in ("message", "options", "placeholder", "prefill"):
                val = event.get(key)
                if val is not None:
                    data[key] = val
            self.extension_ui_dialog.emit(request_id, method, title, data)
        elif method == "notify":
            self.extension_ui_notify.emit(
                str(event.get("message", "")),
                str(event.get("notifyType", "info")),
            )
        elif method == "setStatus":
            key = str(event.get("statusKey", ""))
            text = event.get("statusText")
            if text is not None and key:
                self.extension_ui_status.emit(key, str(text))
            elif key:
                # statusText omitted or undefined → clear this status entry.
                self.extension_ui_status.emit(key, "")
        elif method in ("setWidget", "setTitle", "set_editor_text"):
            # TUI-only and fire-and-forget: llm_thalamus renders none of them, so
            # there is nothing to do. They arrive often — pi-subagents repaints a
            # fleet widget and Magic Context a todo overlay — and echoing each one
            # filled the chat with "extension ui: setWidget" (294 during a single
            # subagent run, and one per response after the ponytail review).
            # stderr keeps them findable when one of these starts mattering.
            print(f"[extension ui] {method} (ignored)", flush=True)
        else:
            self.extension_ui_notify.emit(
                f"extension ui: unknown method {method}", "warning"
            )

    # ── history emission ──────────────────────────────────────

    def _emit_structured_history(self, messages: list[dict]) -> None:
        """Emit tool and text events from a list of pi AgentMessages.

        Unlike the old flat ``history_turn(role, flat_string)`` approach,
        this method:

        * Extracts ``toolCall`` blocks from assistant messages and emits
          ``tool_execution_start`` / ``tool_execution_end`` for each
          one (matched with the corresponding ``toolResult`` message).
        * Preserves ``thinking`` blocks as separate thinking bubbles via the
          ``history_thinking`` signal, so they render as collapsible cards.
        * Skips ``toolResult`` and ``bashExecution`` messages as
          separate bubbles — they are rendered in tool stacks or
          omitted respectively.
        """
        # ── pass 1: index tool results by toolCallId ──────────
        tool_results: dict[str, dict] = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("role") == "toolResult":
                cid = str(msg.get("toolCallId", ""))
                if cid:
                    tool_results[cid] = msg

        # ── pass 2: emit structured history ────────────────────
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role", "unknown")
            ts = str(msg.get("timestamp", ""))
            content = msg.get("content", "")

            if role == "user":
                text = _str_content(content)
                # Check for audio content stored in the session (from
                # Direct mode voice recordings).  Emit an inline
                # <audio> player with a data URI so the renderer
                # shows a playable element on session reload without
                # duplicating data to disk.
                audio_content = msg.get("audioContent")
                if audio_content and not text:
                    for a_item in audio_content:
                        a_mime = a_item.get("mimeType", "audio/wav")
                        a_data = a_item.get("data", "")
                        if a_data:
                            text += (
                                f'\U0001f3a4 <audio controls '
                                f'src="data:{a_mime};base64,{a_data}">'
                                f"voice recording</audio>"
                            )
                self.history_turn.emit("user", text, ts)

            elif role == "assistant":
                if isinstance(content, list):
                    text_parts: list[str] = []
                    thinking_parts: list[str] = []
                    tool_blocks: list[dict] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        bt = block.get("type", "")
                        if bt == "text":
                            text_parts.append(str(block.get("text", "")))
                        elif bt == "thinking":
                            thinking_parts.append(
                                str(block.get("thinking", ""))
                            )
                        elif bt == "toolCall":
                            tool_blocks.append(block)

                    # Emit thinking and text BEFORE tool execution events so
                    # the renderer receives them in the correct semantic
                    # order (thinking/text first, then tool_stack).
                    text = "".join(text_parts)
                    thinking = "".join(thinking_parts)
                    if thinking:
                        self.history_thinking.emit(thinking, ts)
                    if text:
                        self.history_turn.emit("assistant", text, ts)
                    elif not thinking and not tool_blocks:
                        # Failed turn — show the error message.
                        error_msg = msg.get("errorMessage", "")
                        if error_msg:
                            self.history_turn.emit("assistant", str(error_msg), ts)

                    # Now emit tool execution events (tool_stack lands
                    # AFTER thinking/text in _messages).
                    for block in tool_blocks:
                        call_id = str(block.get("id", ""))
                        name = str(block.get("name", ""))
                        args = block.get("arguments", {})
                        if isinstance(args, str):
                            try:
                                args = json.loads(args)
                            except (json.JSONDecodeError, TypeError):
                                args = {}
                        if not isinstance(args, dict):
                            args = {}
                        self.tool_execution_start.emit(
                            call_id, name, args
                        )
                        result_msg = tool_results.get(call_id)
                        if result_msg is not None:
                            result_text = _str_content(
                                result_msg.get("content", "")
                            )
                            self.tool_execution_end.emit(
                                call_id, name, result_text,
                                result_msg.get("isError", False),
                                None,
                            )
                else:
                    self.history_turn.emit(
                        "assistant", _str_content(content), ts
                    )

            elif role == "toolResult":
                # Rendered via tool_execution_end emitted above.
                pass

            elif role == "bashExecution":
                # Pre-prompt bash — not UI-relevant for history.
                pass

            elif role == "compactionSummary":
                summary = msg.get("summary", "")
                tokens_before = msg.get("tokensBefore", 0)
                text = (
                    f"\N{package}\ [compaction]\n"
                    f"Compacted from {tokens_before:,} tokens.\n"
                    f"{summary}"
                )
                self.history_turn.emit("system", text, ts)

            elif role == "custom":
                if msg.get("display", True):
                    content = _str_content(msg.get("content", ""))
                    custom_type = msg.get("customType", "")
                    text = f"[{custom_type}]\n{content}"
                    self.history_turn.emit("system", text, ts)


# ── helpers ──────────────────────────────────────────────────────────

def active_path_messages(
    entries: list[dict], leaf_id: str | None
) -> list[dict]:
    """The messages of the branch the session is on, oldest first.

    ``get_entries`` hands over the session as an append-only *tree*, including
    abandoned branches, so arrival order is not display order.  Walking
    ``parentId`` back from the leaf gives the branch actually in use.

    Only ``message`` entries become bubbles, plus a summary bubble for each
    ``compaction`` entry — the same two things the previous ``get_messages``
    path put on screen.  Metadata entries (``model_change``,
    ``thinking_level_change``, ``label``, ``session_info``, ``custom``) and
    ``branch_summary`` are skipped, as they were before.

    Returns an empty list for an empty session (``leaf_id`` is null) or when
    the leaf is missing from *entries*.
    """
    by_id: dict[str, dict] = {
        str(e["id"]): e
        for e in entries
        if isinstance(e, dict) and e.get("id")
    }

    chain: list[dict] = []
    seen: set[str] = set()
    node = str(leaf_id) if leaf_id else ""
    while node and node in by_id and node not in seen:
        # ``seen`` also guards a broken chain that loops back on itself.
        seen.add(node)
        entry = by_id[node]
        chain.append(entry)
        node = str(entry.get("parentId") or "")
    chain.reverse()

    messages: list[dict] = []
    for entry in chain:
        kind = str(entry.get("type") or "")
        if kind == "message" and isinstance(entry.get("message"), dict):
            message = dict(entry["message"])
            message.setdefault("timestamp", entry.get("timestamp", ""))
            messages.append(message)
        elif kind == "compaction":
            # pi's context replaces the summarised range with this; the
            # transcript keeps the range and marks the boundary.
            messages.append({
                "role": "compactionSummary",
                "summary": entry.get("summary", ""),
                "tokensBefore": entry.get("tokensBefore", 0),
                "timestamp": entry.get("timestamp", ""),
            })
    return messages


def _extract_text_from_content(result: dict) -> str:
    """Extract concatenated text from an OpenAI-style content array."""
    content = result.get("content", [])
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "".join(parts)


def _str_content(content: object) -> str:
    """Convert a pi message content field to a plain string.

    Handles plain strings, arrays of ``{type: text, text: ...}`` blocks,
    and fallback ``str()`` for unexpected shapes.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return str(content)
