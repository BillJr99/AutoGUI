# autogui-voice-1226, slice 0: design

Written by omp-tmp7. Branch `feat/voice-prompt`, base `feat/gui-suite` at `2afb7e3`.

## What the feature is

A push-to-talk hotkey records from the microphone, transcribes locally with a small speech model, and
puts the text in AutoGUI's input box as if typed. Default hotkey **Ctrl+Shift+A**, configurable.
Recording stops on release; recognition runs during it so only one short wait follows.

Three surfaces have to agree on one sentence: the TUI (Textual), the REST server (FastAPI), and any
client that calls `/api/task`. This design keeps one code path for all three.

## Engine comparison

Every engine was checked against the brief's five constraints: runs offline, MIT/Apache or BSD, small,
streaming or near-real-time, global hotkey on Windows/macOS/Linux/X11.

| Engine | Licence | Small model | Streaming API | Notes |
|---|---|---|---|---|
| **Vosk** (`vosk`) | Apache 2.0 | `small-en-us-0.15`, ~40 MB | yes: `KaldiRecognizer.AcceptWaveform` returns partial/final JSON per chunk | the classic choice; word-level timing; Python wheel ships the runtime, model is separate |
| **whisper.cpp** (`pywhispercpp` / `faster-whisper`) | MIT | `base.en` ~75 MB, `small.en` ~244 MB | no native streaming; `faster-whisper` transcribes a buffer in one call | strongest English accuracy of the three; you re-run on growing buffers |
| **Sherpa-ONNX** (`sherpa-onnx`) | Apache 2.0 | streamed zipformer ~130 MB, plus VAD | yes: `OnlineRecognizer` + `OnlineStream` with a VAD front end | newest of the three; one wheel carries runtime and streaming; models are per-language bundles |
| OpenAI Whisper (`openai-whisper`) | MIT | `tiny.en` 75 MB, `base.en` 142 MB | no | CPU-bound transcription of a whole file; simplest code, weakest fit for "as you speak" |
| Google `speech_recognition` | BSD-3 | none | n/a | network APIs, so out by the offline constraint |

Tradeoff, stated plainly. Vosk wins on size and the mature streaming loop but its English model is the
least accurate of the group and the project moves slowly. whisper.cpp has the best accuracy and an MIT
licence but no streaming: the recorder would transcribe overlapping windows, which costs more CPU for a
feature whose value is latency. Sherpa-ONNX is the middle: Apache 2.0, real streaming with a VAD, and it
is actively maintained.

## Recommendation: Sherpa-ONNX primary, Vosk fallback

Use `sherpa-onnx` for recognition. It is the only engine that satisfies every constraint without a
compromise on latency or licence, its `OnlineRecognizer` gives partial results as you speak, and a VAD
means silence ends a turn without a timer. Fall back to `vosk` when sherpa-onnx cannot be installed
(its wheels are large and it needs onnxruntime), because a 40 MB Apache model is the safest second
choice. Do not add faster-whisper in this slice: its non-streaming shape would need a second code path
to preserve "as you speak".

Both stay optional dependencies in `requirements-voice.txt`, auto-installed only when
`voice.enabled=true`, mirroring how `pytesseract` and `playwright` are handled today
(`tools.auto_install_*`).

Model acquisition: download on first run into the user's config directory, never into the repo, with a
one-line message naming the URL and size. No model ships in the tree.

## Hotkey

`keyboard` (MIT) registers a global hotkey on Windows, macOS and Linux X11, and is the smallest
dependency that works on all three. Two honest limitations, to be stated in the README rather than hidden:

- **Linux Wayland**: no global hotkeys from userspace. Detect Wayland and report "not available on this
  session" rather than failing silently. AutoGUI already documents X11-only automation for the same reason.
- **macOS**: needs Accessibility permission (System Settings > Privacy). First use must surface the exact
  pane to grant, and the error message must name it.

If `keyboard` proves unreliable on a given platform the design does not depend on it: the hotkey is one
adapter behind `voice/hotkey.py`, and a config value of `null` turns the hotkey off while leaving a menu
and keybinding path working inside the TUI.

Chord parsing: accept `ctrl+shift+a` plus single-letter/single-key forms, reject anything with no
modifier, and store the normalized string. Ctrl+Shift+A is free in Textual's current bindings
(`tui/app.py:88-98` uses ctrl+c/r/s/t/p/x/d, f1, escape).

## Config

Add a `voice` block, following the existing `safety`/`tools` pattern in `config.json.example` and
`config_load.py` (deep merge, then validate):

```json
"voice": {
  "enabled": false,
  "hotkey": "ctrl+shift+a",
  "engine": "sherpa-onnx",
  "model_dir": null,
  "language": "en",
  "max_seconds": 60,
  "push_to_talk": true
}
```

Validation: `hotkey` matches the chord grammar or is `null`; `engine` is one of the two names;
`max_seconds` is 5..300. Unknown keys are rejected, as elsewhere.

## Recording and transcription

One module, `voice/recorder.py`: an `asyncio` task owns a queue; the hotkey thread pushes start/stop
events onto it with `call_soon_threadsafe` so no audio callback touches the event loop. Audio capture is
`sounddevice` (BSD-2, ships binary wheels) writing 16 kHz mono frames into a ring buffer capped by
`max_seconds`. Recognition runs on a worker thread: feed frames to the online recognizer, keep the last
partial text, and emit `{text, final}` through an async callback. Stop on key release, or on a VAD
silence threshold, or on `max_seconds`.

Failure paths, each with a visible outcome rather than a traceback over the layout (the TUI already
bridges stderr into the conversation, `tui/app.py:_install_log_handler`): no device found, no model,
permission denied, hotkey unavailable on Wayland.

## Insertion, one path

`_run_agent_work(text)` in `tui/app.py:239` is the single place a sentence becomes a turn. Voice inserts
by setting the `#input-bar` value and calling the same handler the Enter key triggers
(`handle_input`, `tui/app.py:232`), after clearing the field. That reuses the disabled-input guard, the
log line, and the Textual worker, so voice cannot bypass the pause/stop machinery.

For the REST surface the brief asks for `POST /api/voice/transcribe` taking raw audio bytes and
returning `{text, final}`. That endpoint runs the same recorder/recognizer with the bytes as the buffer,
so the server can serve a client without a keyboard. It never submits a task itself: the caller posts the
text to `/api/task` exactly as a typed message does. Auth is the service key already required on
`/api/*`, so no new trust boundary.

## Files

```
voice/__init__.py        exports start/stop and the transcription entry points
voice/config.py          the schema above, load and validate
voice/hotkey.py          keyboard adapter; None when unavailable
voice/recorder.py        ring buffer, sounddevice capture, silence/max cutoffs
voice/engine.py          sherpa-onnx and vosk adapters behind one Recognizer interface
voice/model.py           download/cache a model bundle into the config dir
api.py                   POST /api/voice/transcribe
tui/app.py               hotkey wiring, insertion via handle_input, status line
tests/test_voice*.py     config validation, chord parse, recorder buffer, engine fake, endpoint auth
requirements-voice.txt   optional deps, commented install lines per platform
README.md                the feature, both engine tradeoffs, Wayland/macOS limits
```

Tests use a fake recognizer and a synthetic buffer; no test needs a microphone or a model download.

## Slices

1. `voice/config.py` + validation tests + config example. No behaviour change.
2. `voice/recorder.py` + `voice/engine.py` with a fake engine: push-to-talk, silence cutoff, max cutoff,
   insertion through `handle_input`, TUI tests with a fake hotkey.
3. `voice/model.py` + the sherpa-onnx adapter, model download, README.
4. `voice/hotkey.py` real registration, the Wayland and macOS-permission messages, vosk fallback.
5. `POST /api/voice/transcribe` + auth test + README.

Slice 2 lands the visible behaviour on a stubbed engine, so slices 3-4 swap real implementations without
touching the insertion path again.

## Risks

- A global hotkey that fails to register must be loud, not silent: a missing mic or permission is the
  likeliest first-run failure.
- Model download on first use can be slow; it must show progress and be cancellable, never blocking the
  TUI event loop.
- Running recognition in a thread while Textual owns the UI means every insertion goes through
  `call_soon_threadsafe`; forgetting that is the classic way to corrupt a Textual layout.
- `sounddevice` can fail on a machine with no default input even when a mic exists; list devices and let
  the user pick one rather than assuming index 0.
