"""test_voice_tui.py -- voice insertion goes through the same path as typing.

Slice 2's contract: a completed listening turn must reach ``AgentTUI.handle_input`` exactly as typed
text does, so the send button, the busy guard and the worker are shared. The engine is the stand-in
(``voice.engine.RepeatingRecognizer``), which lets the test say the words without a model or a mic.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, RichLog  # noqa: E402

from tests.test_voice_hotkey import FakeListener, press_chord, release_chord
from tests.test_voice_hotkey import keyboard as keyboard
from tui import AgentTUI  # noqa: E402
from voice.engine import RepeatingRecognizer  # noqa: E402
from voice.recorder import tone_frames  # noqa: E402


class FakeClient:
    """Enough of APIClient for the TUI; records nothing."""

    def __init__(self) -> None:
        self.calls = 0

    async def chat(self, *a, **k):
        raise AssertionError("the TUI must not call the client directly")


class FakeAgent:
    """The two attributes the TUI reads: history length and the vision flag.

    A real Agent needs a live model, so the stand-in supplies exactly what the status bar watches and an
    async run() that yields nothing (the test asserts on the submission path, not on a turn).
    """

    def __init__(self) -> None:
        self.history: list = []
        self._vision_screenshots = False

    async def run(self, text):
        if False:                       # pragma: no cover - keep this an async generator
            yield {}
        return


def _app(monkeypatch) -> tuple[AgentTUI, list[str]]:
    """Observe submitted text while a mounted app handles a turn."""
    cfg = {"tui": {"history_file": "/tmp/autogui-voice-test-history.jsonl"}}
    app = AgentTUI(agent=FakeAgent(), client=FakeClient(), cfg=cfg, tool_names=[], config_path="/tmp/x.json")
    seen: list[str] = []
    original = app.handle_input

    def spy(event):
        seen.append(getattr(event, "value", None))
        return original(event)

    monkeypatch.setattr(app, "handle_input", spy)
    return app, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("message", ["hello from voice", "[bold]hello[/bold]"])
async def test_a_voice_turn_is_submitted_through_handle_input(monkeypatch, message):
    """The turn's text arrives at handle_input, not at some separate voice-only entry point.

    The app is mounted under Textual's pilot because handle_input touches the widgets (the input pane,
    the conversation pane, the worker). Frames a real mic would deliver are pushed by hand: a burst of
    speech, then silence, which is what ends the turn.
    """
    cfg = {"voice": {"submit": "send"}, "tui": {"history_file": "/tmp/autogui-voice-test-history.jsonl"}}
    app = AgentTUI(agent=FakeAgent(), client=FakeClient(), cfg=cfg, tool_names=[], config_path="/tmp/x.json")
    seen: list[str] = []
    original = app.handle_input

    def spy(event):
        seen.append(getattr(event, "value", None))
        return original(event)

    monkeypatch.setattr(app, "handle_input", spy)
    recognizer = RepeatingRecognizer(final_text=message)

    async with app.run_test() as pilot:
        app.start_voice_turn(recognizer, silence_seconds=0.1)
        for _ in range(4):
            app._voice_recorder.push(tone_frames(0.02))
            await asyncio.sleep(0.01)
        await pilot.pause()
        await asyncio.sleep(0.4)          # past the 0.1 s silence cutoff
        await pilot.pause()
        # handle_input must have done its work, not merely been called: the pane shows the prompt and the
        # input bar is cleared back to empty. Queried inside the pilot, while the screen is mounted.
        assert any(message in line.text for line in app.query_one("#conversation", RichLog).lines)
        assert app.query_one("#input-bar", Input).value == ""

    assert seen == [message]


@pytest.mark.asyncio
async def test_a_cancelled_turn_reaches_handle_input_never(monkeypatch):
    """Escape mid-turn must not submit anything, even though the engine has text ready."""
    app, seen = _app(monkeypatch)
    async with app.run_test() as pilot:
        app.start_voice_turn(RepeatingRecognizer("never sent"))
        await pilot.press("escape")
        await asyncio.wait_for(app._voice_done, 2)
        assert app.status_text == "Voice input cancelled."
        assert seen == []


@pytest.mark.asyncio
async def test_the_tui_shows_listening_while_the_turn_runs(monkeypatch):
    """State reaches the status line, so the user can see the turn is live."""
    app, _ = _app(monkeypatch)
    async with app.run_test():
        app.start_voice_turn(RepeatingRecognizer("status"))
        assert app._voice_state == "listening"
        assert app.status_text.startswith("Listening")
        app.cancel_voice_turn()
        await asyncio.wait_for(app._voice_done, 2)


def turn_done(app: AgentTUI):
    """Wait until the app's current turn future resolves."""
    recorder = app._voice_recorder
    if recorder is None:
        raise AssertionError("no turn was started")
    return recorder.done


@pytest.mark.asyncio
@pytest.mark.parametrize("submit,draft", [(None, ""), ("show", ""), ("show", "draft "), ("send", "draft ")])
async def test_transcript_stays_editable(monkeypatch, tmp_path, submit, draft):
    cfg = {"voice": {"submit": submit} if submit else {}, "tui": {"history_file": str(tmp_path / "history.jsonl")}}
    app = AgentTUI(agent=FakeAgent(), client=FakeClient(), cfg=cfg, tool_names=[], config_path=str(tmp_path / "config.json"))
    seen = []

    # Textual dispatches Enter through the registered class handler.
    # Observe the shared delivery path for both Enter and direct submission.
    monkeypatch.setattr(app, "_run_agent_work", seen.append)
    async with app.run_test() as pilot:
        bar = app.query_one("#input-bar", Input)
        bar.value = draft
        app.start_voice_turn(RepeatingRecognizer(final_text="hello"))
        app._voice_recorder.push(tone_frames(0.02))
        app._voice_recorder.stop()
        await asyncio.wait_for(app._voice_done, 3)
        await pilot.pause()
        assert seen == []
        assert bar.value == draft + "hello"
        await pilot.press("x")
        assert bar.value == draft + "hellox"
        assert seen == []
        await pilot.press("enter")
        assert seen == [draft + "hellox"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,outcome", [
    ("press", "send"), ("hold", "send"), ("press", "escape"),
    ("hold", "denied"), ("hold", "shutdown"), ("press", "disabled"),
])
@pytest.mark.usefixtures("keyboard")
async def test_voice_shortcut_lifecycle(monkeypatch, tmp_path, mode, outcome):
    from tests.test_voice_engines import FakeModel, install_vosk
    from tests.test_voice_microphone import FakeStream, install_sounddevice
    from voice.config import load_voice_config

    install_sounddevice(monkeypatch, fail_start=outcome == "denied")
    install_vosk(monkeypatch)
    cfg = {"tui": {"log_dir": str(tmp_path), "history_file": str(tmp_path / "history.jsonl")}}
    cfg["voice"] = load_voice_config({"voice": {"enabled": outcome != "disabled", "hotkey": "ctrl+space", "mode": mode,
                                        "engine": "vosk", "submit": "send", "model_dir": str(tmp_path)}})
    app = AgentTUI(agent=FakeAgent(), client=FakeClient(), cfg=cfg, tool_names=[], config_path=str(tmp_path / "config.json"))
    seen = []
    monkeypatch.setattr(app, "_run_agent_work", seen.append)
    async with app.run_test() as pilot:
        if outcome == "disabled":
            assert not FakeListener.instances and not FakeStream.instances
            return
        await asyncio.wait_for(app._voice_engine, 3)
        assert FakeModel.seen.count(str(tmp_path)) == 1
        assert not FakeStream.instances
        listener, = FakeListener.instances
        press_chord(listener, "ctrl+space")
        if mode == "press":
            release_chord(listener, "ctrl+space")
        await asyncio.sleep(0)
        await asyncio.wait_for(app._voice_loading, 3)
        stream, = FakeStream.instances
        if outcome != "denied":
            decoder = app._voice_recorder._recognizer._recognizer
            decoder.final_text = "hello"
            audio = tone_frames(0.02)
            stream.callback(audio, len(audio) // 2, None, None)
        if outcome == "send":
            if mode == "press":
                press_chord(listener, "ctrl+space")
            release_chord(listener, "ctrl+space")
        elif outcome == "escape":
            await pilot.press("escape")
        elif outcome == "denied":
            assert "Microphone unavailable" in app.status_text
            assert "no input device" not in app.status_text
        if outcome != "shutdown":
            await asyncio.wait_for(app._voice_done, 3)
    assert seen == (["hello"] if outcome == "send" else [])
    assert stream.closed == 1
    assert stream.stopped == (0 if outcome == "denied" else 1)
    if outcome == "send":
        assert decoder.chunks == [audio]
    assert listener.stopped

@pytest.mark.asyncio
@pytest.mark.usefixtures("keyboard")
async def test_two_turns_share_only_the_model(monkeypatch, tmp_path):
    from tests.test_voice_engines import FakeModel, install_vosk
    from tests.test_voice_microphone import install_sounddevice
    from voice.config import load_voice_config

    install_vosk(monkeypatch)
    install_sounddevice(monkeypatch)
    cfg = {"voice": load_voice_config({"voice": {"enabled": True, "engine": "vosk",
           "model_dir": str(tmp_path), "hotkey": "ctrl+space"}}),
           "tui": {"log_dir": str(tmp_path), "history_file": str(tmp_path / "history.jsonl")}}
    app = AgentTUI(agent=FakeAgent(), client=FakeClient(), cfg=cfg, tool_names=[], config_path=str(tmp_path / "config.json"))
    seen = []
    monkeypatch.setattr(app, "_run_agent_work", seen.append)
    async with app.run_test():
        for text in ("one", "two"):
            app._voice_press()
            await asyncio.wait_for(app._voice_loading, 3)
            app._voice_recorder._recognizer._recognizer.final_text = text
            app._voice_recorder.push(tone_frames(0.02))
            app._voice_release()
            await asyncio.wait_for(app._voice_done, 3)
        assert FakeModel.seen.count(str(tmp_path)) == 1
        assert seen == []
        assert app.query_one("#input-bar", Input).value == "one two"
    assert app._voice_engine is None
