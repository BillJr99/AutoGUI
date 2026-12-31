# Try voice input with a microphone

Start with AutoGUI's terminal interface, a working microphone and a desktop that allows global
shortcuts. On Linux, use X11. The shortcut does not register on Wayland.

## Install a local speech model

Choose one engine. Install its packages in the same Python environment as AutoGUI.

| Engine | Install | Model folder |
| --- | --- | --- |
| Sherpa-ONNX | `python -m pip install pynput sounddevice sherpa-onnx` | Unpack a streaming transducer model. The folder needs `tokens.txt`, `encoder.onnx`, `decoder.onnx` and `joiner.onnx`. Copy or link files with longer names to these names. |
| Vosk | `python -m pip install pynput sounddevice vosk` | Unpack a model for your language from [Vosk models](https://alphacephei.com/vosk/models). Use the unpacked folder itself. |

AutoGUI keeps microphone audio in memory and transcribes it locally. When you send text,
the configured agent receives it. The same history settings apply as for typed messages.

## Review a transcript before sending

1. In the `voice` section of `config.json`, set `enabled` to `true`, `engine` to
   `"sherpa-onnx"` or `"vosk"`, `model_dir` to the local model folder and leave `submit` at its default of `"show"`.
   Leave `mode` at `"press"`. Start AutoGUI with `python main.py`.
2. Press **Ctrl+Shift+A**. Wait for **Listening**. Say "blue lantern" and press the shortcut again.
   Check that the input box contains the words and the agent has received nothing.
3. Leave the text in the box. Start another recording and press **Escape** while listening.
   Check that the original draft remains unchanged.
4. Try a phrase with a short pause and a repeated word. Check that the transcript keeps both
   parts and the repeated word. A longer pause ends the recording automatically.
5. Edit the draft. Press **Enter** only if you want to send it. To test hold mode, set
   `mode` to `"hold"`, restart and hold the shortcut while speaking. Release to stop.

## Troubleshooting

| Status | Check |
| --- | --- |
| Voice shortcut unavailable | Check keyboard permissions, desktop session and `pynput`. The foreground window may also receive the shortcut. |
| Voice unavailable | Check the engine package, model folder and file names. |
| Microphone unavailable | Check device permissions, the default input device and `sounddevice`. |

For a bug report, include the AutoGUI version, operating system, session type, engine and
the step that failed. Leave out recordings, private text and personal paths.
