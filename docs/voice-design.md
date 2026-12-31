# Voice input design proposal

The [setup guide](voice-real-test.md) covers the terminal interface. This proposal also
describes possible REST support, model downloads and audible cues. Those features remain
unimplemented.

## What the feature is

A push-to-talk hotkey records from the microphone, transcribes locally with a small speech model, and
puts the text in AutoGUI's input box as if typed. Default hotkey **Ctrl+Shift+A**, configurable.
Recording stops on release; recognition runs during it so only one short wait follows.

Three surfaces have to agree on one sentence: the TUI (Textual), the REST server (FastAPI), and any
client that calls `/api/task`. This design keeps one code path for all three.

## Engine comparison

Every engine was checked against the lane brief's five constraints: runs offline, MIT/Apache or BSD, small,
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

Model acquisition: download on first run into the user's config directory, never into the repo. Rules:

- HTTPS only, a pinned URL and model version, and a **sha256 checked before use**: a hash mismatch deletes
  the file and reports, never loads.
- the **model's own licence** is named in the README (Sherpa's are CC-BY-4.0 or Apache 2.0 per bundle;
  Vosk's models are Apache 2.0), not just the engine's.
- the size is shown and the user must say yes the first time; a failure leaves no half-written file.
- prefer a small int8 English streaming model; slice 2 measures the int8 against the fp32 bundle for
  load time and latency and keeps the smaller one.

## Hotkey

`pynput` (LGPL-3.0) registers a global hotkey on Windows, macOS and Linux X11 without root: its own
limitation page lists the backends as `darwin`, `win32`, `xorg` (default on Linux) and `uinput`
(root, keyboards only). `keyboard` is out for this feature: its README states "Linux (requires sudo)"
and "experimental OS X support", and it reads `/dev/input` directly, so it would make AutoGUI need root,
which it must never do. Native calls remain the fallback (`RegisterHotKey` on Windows, `XGrabKey` on
X11) if pynput's listener proves unreliable on a given machine.

What happens to the keypress, per backend, from pynput's documentation and source (read here, not run):
its listener observes events and does **not** swallow them.

| Platform | Backend | How it observes | Takes the chord? |
|---|---|---|---|
| Windows | `win32` | a low-level hook (`_util/win32.py`) | only if `win32_event_filter` calls `suppress_event`; otherwise the front app sees it too |
| macOS | `darwin` | Quartz event tap | only if you pass `darwin_intercept`; otherwise the app sees it too |
| Linux/X11 | `xorg` | the **RECORD** extension (`_util/xorg.py`), not `XGrabKey` | no: RECORD copies delivered events to the recorder, it does not take them |

So AutoGUI takes the chord itself where that matters, because Chrome binds Ctrl+Shift+A to tab search:

- Windows: register with `RegisterHotKey` first and keep the listener for observation; a registered hotkey
  is delivered to AutoGUI and not to the front window.
- Linux/X11: `XGrabKey` with `owner_events=False`, which delivers the event only to the grabbing client
  while the grab is up.
- macOS: pass `darwin_intercept`.

Sources read: the pynput FAQ (`pynput.readthedocs.io/en/latest/faq.html`) for `darwin_intercept`, the
keyboard docs for `win32_event_filter`/`suppress_event`, and `lib/pynput/_util/xorg.py` for the RECORD
context (issue #691 notes the extension may be absent). Nothing here has been run on a real desktop;
slice 4 tests the outcome on whatever machine it runs on. The README carries a short table for users.

Two more limitations, stated in the README rather than hidden:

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
  "mode": "press",
  "submit": "show",
  "sound": true
}
```

`mode` is `"press"` (the default, "press once to start", one press starts, and it ends on a
pause, a second press, or `max_seconds`) or `"hold"` (hold to talk, release to stop). By default, `submit` is `"show"`.
Review the text in the input box and press Enter to send it. Choose `"send"` for automatic submission.
`sound` turns the short start/stop tone on or off. Validation: `hotkey` matches the chord grammar or is
`null`; `engine` is one of the two names; `max_seconds` is 5..300; `mode` and `submit` are the two values
above. Unknown keys are rejected, as elsewhere.

## Noticing, cancelling, submitting

AutoGUI is normally behind another window, so the sign must be audible as well as visible: a short start
tone and stop tone (`voice.sound`, off on request), plus the TUI status line. No voice, no sound: silent
failures are the failure mode this avoids.

Submission rules, one place:

- `submit: "send"` sends automatically only when the input box is empty and available.
- `submit: "show"` (default) puts the transcript in `#input-bar` for editing, and nothing is sent until Enter.
- Escape during or after listening cancels and sends nothing.
- silence, or a transcription that comes back empty, sends nothing.
- a busy agent behaves exactly as typed text: the sentence is visible in the conversation, queued by the
  existing machinery, and never dropped.

## Recording and transcription

One module, `voice/recorder.py`: an `asyncio` task owns a queue; the hotkey thread pushes start/stop
events onto it with `call_soon_threadsafe` so no audio callback touches the event loop. Audio capture is
`sounddevice` (BSD-2, ships binary wheels) writing 16 kHz mono frames into a ring buffer capped by
`max_seconds`. Recognition runs on a worker thread: feed frames to the online recognizer, keep the last
partial text, and emit `{text, final}` through an async callback. Stop on key release, or on a VAD
silence threshold, or on `max_seconds`.

Speed budget, because the value of the feature is latency and the model is the risk:

- the model loads in the background at start when `voice.enabled` is true, and stays loaded;
- the sign is shown first, then the microphone opens, and it closes when the turn ends (never open
  while idle);
- targets measured by a test that prints both numbers: the start sign within **100 ms** of the press,
  and the final text within **1 s** of the end of a 5 s sentence.

A worker thread runs recognition so the event loop never waits on audio.

Failure paths, each with a visible outcome rather than a traceback over the layout (the TUI already
bridges stderr into the conversation, `tui/app.py:_install_log_handler`): no device found, no model,
permission denied, hotkey unavailable on Wayland.

## Insertion, one path

`_run_agent_work(text)` in `tui/app.py:239` is the single place a sentence becomes a turn. Voice inserts
by setting the `#input-bar` value and calling the same handler the Enter key triggers
(`handle_input`, `tui/app.py:232`), after clearing the field. That reuses the disabled-input guard, the
log line, and the Textual worker, so voice cannot bypass the pause/stop machinery.

Because AutoGUI is usually **not** the window in front, a global hotkey cannot be the only way in:
`POST /api/voice/toggle` (service key required) starts or stops a listening turn from whatever the
desktop's own shortcut mechanism calls. That is how a GNOME/KDE custom keyboard shortcut, an Automator
quick action, or an Apple Shortcut reaches it on Wayland and WSL, where no userspace global key exists.
The endpoint is idempotent by turn: a second call while listening stops it, exactly like a second press.

WSL specifics, to say plainly in the README: WSLg exposes the microphone to Linux apps, so recording
works; the Windows desktop owns global keys, so neither `keyboard` nor `pynput` can grab one inside WSL,
and the toggle endpoint is the supported path there.

For the REST surface this design calls for `POST /api/voice/transcribe` taking raw audio bytes and
returning `{text, final}`. That endpoint runs the same recorder/recognizer with the bytes as the buffer,
so the server can serve a client without a keyboard. It never submits a task itself: the caller posts the
text to `/api/task` exactly as a typed message does. Auth is the service key already required on
`/api/*`, so no new trust boundary. The endpoint caps input at 25 MB and 120 s, and refuses anything
larger with 413 rather than buffering it.

Privacy: audio never reaches disk and never appears in a log. Recording stays in the ring buffer, which
is dropped when the turn ends; only the transcribed text is kept, and only if the user sends it. No
waveform, no path, no raw bytes in an exception message. A test asserts that: run a turn with logging
captured and assert neither the buffer nor any byte of audio appears in the record.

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
README.md                the feature, both engine tradeoffs, hotkey table, Wayland/WSL/macOS limits,
                         the one line to enable it, and that voice.enabled stays false until set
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

`voice.enabled` stays `false`: nothing installs, downloads, records or registers a key until the user
turns it on. The README shows the single line (`"voice": {"enabled": true}`), and the setup wizard asks
the question when it walks a new user through tools and safety.

## Risks

- A global hotkey that fails to register must be loud, not silent: a missing mic or permission is the
  likeliest first-run failure.
- Model download on first use can be slow; it must show progress and be cancellable, never blocking the
  TUI event loop.
- Running recognition in a thread while Textual owns the UI means every insertion goes through
  `call_soon_threadsafe`; forgetting that is the classic way to corrupt a Textual layout.
- `sounddevice` can fail on a machine with no default input even when a mic exists; list devices and let
  the user pick one rather than assuming index 0.
