# Structure

Where everything lives, and what each file is responsible for. Sizes are approximate and drift;
the responsibilities do not.

```
llm_thalamus/
├── resources/
│   ├── graphics/                  icons
│   └── pi-config/                 a pi config dir this app can select: models.json, settings.json,
│                                  auth template, and extensions/ (llm-thalamus-tools registers the
│                                  image-generation and TTS tools; tool-approval.ts drives the
│                                  dangerous-bash confirmation dialog)
├── src/
│   ├── llm_thalamus.py            entry point: QApplication, theme, dev/installed paths, MainWindow  (138)
│   ├── controller/
│   │   ├── pi_bridge.py           QProcess around `pi --mode rpc`; JSONL framing, generations  (767)
│   │   ├── peak_pricing.py        DeepSeek peak/off-peak windows, pure, unit-tested  (262)
│   │   ├── memory_cost.py         memory-tagging spend for a session, read from pi-memory's SQLite  (59)
│   │   └── stt.py                 whisper model download, validation, inference  (354)
│   └── ui/
│       ├── main_window.py         the window: send path, command dispatch, side panel, status, transcript  (2342)
│       ├── chat_renderer.py       markdown→HTML, HTML template, _ChatPage, thalamus:// bridge  (2348)
│       ├── widgets.py             brain widget, chat input, SessionListWidget (the session tree), attachment helpers  (963)
│       ├── settings_dialog.py     display, pi backend, speech-to-text, extensions, pricing tabs  (1300)
│       ├── session_dialog.py      the tree plus current/selected action groups  (211)
│       ├── session_confirm_dialog.py  preview before starting a session  (203)
│       ├── model_dialog.py        model picker with capabilities and pricing  (235)
│       ├── command_palette.py     slash-command entry: first-word filter, args, hint line  (348)
│       ├── attachment_bar.py      attachment sidebar and chips, `[file: …]` resolution  (230)
│       ├── voice_controller.py    recording lifecycle, STT download worker, TTS playback  (284)
│       └── theme.py               palette, CSS values, theme guard
├── tests/                         395 tests; offscreen Qt, pytest-qt, 30 s hang cap
├── docs/
│   ├── pi-rpc-integration.md      the protocol as implemented
│   ├── renderer-spec.md           what the chat view must render and how
│   └── rpc-signal-mapping.md      pi events → UI signals
├── pytest.ini                     timeout = 30, timeout_method = thread
└── .pi/pi-harness.json            harness-loop gate: the pytest command, autoInstall off
```

There is no repo-root launcher script: the entry point is `src/llm_thalamus.py`, and the packaged
`/usr/bin/llm-thalamus` is a wrapper the AUR package installs.

## Rules that follow from the layout

- **`controller/` imports nothing from `ui/`.** The bridge does not know widgets exist; UI code
  subscribes to signals.
- **`ui/` never speaks the protocol.** Anything that formats, parses or sequences JSON lines
  belongs in `pi_bridge`; UI code receives already-decoded events.
- **`peak_pricing` is pure; `memory_cost` is read-only.** Neither imports Qt. `peak_pricing` does no
  I/O at all; `memory_cost` opens pi-memory's SQLite database read-only and reports nothing when it
  is absent, empty or busy.
- **`chat_renderer` owns all HTML.** Templates, escaping, the `thalamus://` handlers and the
  navigation policy live there, so a rendering security question has exactly one file to answer.
- **New UI file ⇒ a new `tests/test_*.py`.** `stt` and `voice_controller` went untested for months
  while both wrote and deleted files; they are covered now, and the next module starts that way.
