# Architecture

llm_thalamus is a PySide6 desktop GUI for the [pi coding agent](https://pi.dev/). It is a
frontend and nothing else: it spawns `pi --mode rpc` as a child process, speaks JSON lines over
stdin/stdout, and renders what comes back. It ships no LLM runtime and no compaction strategy —
those live in pi.

Its own context management is Magic Context's, as a pi extension; llm_thalamus stays out of it.

## The shape

One process, one thread, one pi child.

```
llm_thalamus.py ──> MainWindow ──> PiBridge ──(JSONL over stdio)──> pi --mode rpc
                        │
                        ├── ChatRenderer  (markdown → HTML → QWebEngineView page)
                        ├── SessionDialog (session tree, fork/resume)
                        ├── SettingsDialog, ModelDialog, CommandPalette, AttachmentBar
                        └── VoiceController, BrainWidget
```

Everything runs on the GUI thread on purpose. The bridge reads with `QProcess.readyRead` and emits
Qt signals; a Python thread doing that work segfaulted in cyclic GC while a `QWidget` destructor
ran, so concurrency is confined to where Qt already provides it (QProcess, QThread for STT).

## Decisions worth not re-litigating

- **`pi --mode rpc` is the backend, not a library.** No pi SDK is imported; the contract is the
  JSON protocol in `docs/`. A message that is a slash command executes in pi as an extension
  command, so the GUI can dispatch them by sending the text verbatim.
- **Every late signal is guarded by a generation counter.** Killing and restarting pi is normal
  (model switches, `/reload`), and a bridge that accepts output from a dead child corrupts state.
- **Model-written HTML is not rendered.** The markdown parser runs with `html: False`; a model
  writing `<script>` shows as text. This was a deliberate reversal of an earlier choice — it cost
  `[file: recording.wav]` playback, which now travels through the parser as a token and is
  replaced with the real player after parsing.
- **Links leave the app.** `NavigationTypeLinkClicked` on anything but `thalamus://` goes to
  `QDesktopServices.openUrl`, so clicking a link in a reply opens the browser instead of
  replacing the transcript with a web page that can read local files.
- **pi's config files are written atomically.** `~/.pi/agent/settings.json` holds every package,
  model and path pi needs to start; it is written to a temp file and `os.replace`d.
- **Peak pricing anchors on this week's UTC Monday**, not a fixed reference date, or the local
  window is an hour wrong for half the year.

## Layers

- `src/controller/` — no Qt widgets. `pi_bridge` (process + protocol), `peak_pricing` (pure
  arithmetic over DeepSeek's UTC windows), `memory_cost` (read-only spend accounting out of
  pi-memory's SQLite), `stt` (whisper model management and inference).
- `src/ui/` — widgets only, plus `chat_renderer`, which owns the HTML document, the
  `QWebEngineView` page and the `thalamus://` URL bridge.
- `tests/` — hands off the GUI except where it cannot be: `QT_QPA_PLATFORM=offscreen`, pytest-qt,
  and a session-scoped fixture that deletes top-level widgets before PySide6 tears itself down
  (otherwise the interpreter walks a dead vtable and exits 139 *after* reporting every test green).

## What it does not do

- No compaction, no summarisation, no memory store. That is Magic Context inside pi.
- No tool implementations of its own. pi's tools, extensions and skills are unchanged; what the app
  adds is a *pi config directory* it can point pi at — `resources/pi-config/` — holding models,
  settings, and two extensions: one registering the image-generation and TTS tools, one driving the
  confirmation dialog for dangerous bash commands. The directory is chosen in Settings; with it
  unselected, pi runs exactly as it would anywhere else.
- No network service, no daemon, no database. One window, one child process, files on disk.
