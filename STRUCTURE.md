# Structure

Where everything lives, and what each file is responsible for. Sizes are approximate and drift;
the responsibilities do not.

```
llm_thalamus/
├── llm-thalamus           launcher (dev), packaged copy at /usr/lib/llm_thalamus/
├── src/
│   ├── llm_thalamus.py            entry point: QApplication, theme, MainWindow  (~140 lines)
│   ├── controller/
│   │   ├── pi_bridge.py           QProcess around `pi --mode rpc`; JSONL framing, generations  (~330)
│   │   ├── peak_pricing.py        DeepSeek peak/off-peak windows, pure, unit-tested  (~180)
│   │   ├── memory_cost.py         pi session/memory cost accounting  (~200)
│   │   └── stt.py                 whisper model download, validation, inference  (~354)
│   └── ui/
│       ├── main_window.py         the window: send path, command dispatch, status, transcript  (~1300)
│       ├── chat_renderer.py       markdown→HTML, HTML template, _ChatPage, thalamus:// bridge  (~1600)
│       ├── widgets.py             custom painting: brain widget, chat input, attachment bar bits  (~960)
│       ├── settings_dialog.py     pi settings, models, extensions, TTS/STT tabs  (~1300)
│       ├── session_dialog.py      session tree: browse, resume, fork, rename, delete  (~700)
│       ├── session_confirm_dialog.py  preview before starting a session  (~300)
│       ├── model_dialog.py        model picker with capabilities and pricing  (~400)
│       ├── command_palette.py     slash-command entry: first-word filter, args, hint line  (~260)
│       ├── attachment_bar.py      dropped/pasted files as chips, `[file: …]` resolution  (~180)
│       ├── voice_controller.py    recording lifecycle, TTS playback  (~630)
│       └── theme.py               palette, CSS values, theme guard
├── tests/                         395 tests; offscreen Qt, pytest-qt, 30 s hang cap
├── docs/
│   ├── pi-rpc-integration.md      the protocol as implemented
│   ├── renderer-spec.md           what the chat view must render and how
│   └── rpc-signal-mapping.md      pi events → UI signals
├── pytest.ini                     timeout = 30, timeout_method = thread
└── .pi/pi-harness.json            harness-loop gate: the pytest command, autoInstall off
```

## Rules that follow from the layout

- **`controller/` imports nothing from `ui/`.** The bridge does not know widgets exist; UI code
  subscribes to signals.
- **`ui/` never speaks the protocol.** Anything that formats, parses or sequences JSON lines
  belongs in `pi_bridge`; UI code receives already-decoded events.
- **`peak_pricing` and `memory_cost` are pure** and carry their own tests — no Qt, no I/O.
- **`chat_renderer` owns all HTML.** Templates, escaping, the `thalamus://` handlers and the
  navigation policy live there, so a rendering security question has exactly one file to answer.
- **New UI file ⇒ a new `tests/test_*.py`.** `stt` and `voice_controller` went untested for months
  while both wrote and deleted files; they are covered now, and the next module starts that way.
