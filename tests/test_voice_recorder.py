"""The recorder: ring buffer, silence and max cutoffs, cancellation, thread safety."""

import asyncio
import threading
import time

import pytest

from voice.recorder import RATE, Recorder, _peak, tone_frames


class FakeRecognizer:
    """Returns a scripted text; records how many chunks it was fed."""

    def __init__(self, texts=("",), raises=False):
        self.texts = list(texts)
        self.calls = 0
        self.raises = raises
        self.fed = 0

    def feed(self, frames):
        self.fed += len(frames)
        self.calls += 1
        if self.raises:
            raise RuntimeError("engine broke")

    def result(self, final):
        return self.texts[-1] if final else (self.texts[min(self.calls, len(self.texts)) - 1])


def loud(seconds=0.2, amplitude=0.5):
    count = int(RATE * seconds)
    return bytes([(int(32767 * amplitude) & 0xFF), (int(32767 * amplitude) >> 8) & 0xFF]) * count


def quiet(seconds=0.2):
    count = int(RATE * seconds)
    return b"\x00\x00" * count


def run_turn(recorder, silence=0.0, loud_after=0.05):
    """Start, feed, and await the turn in one event loop.

    The recorder's future is bound to the loop that starts the turn, so feeding has to happen inside
    that same loop.
    """
    async def _go():
        recorder.start()
        if loud_after:
            await asyncio.sleep(loud_after)
            recorder.push(loud(0.1))
        if silence:
            await asyncio.sleep(0.05)
            recorder.push(quiet(silence))
        return await asyncio.wait_for(recorder.done, 5)
    return asyncio.run(_go())


def test_a_turn_stops_on_the_caller_and_reports_the_text():
    rec = Recorder(FakeRecognizer(["hello there"]))
    async def _go():
        rec.start()
        await asyncio.sleep(0.05)
        rec.push(loud(0.2))
        await asyncio.sleep(0.1)
        rec.stop()
        return await rec.done
    turn = asyncio.run(_go())
    assert turn.text == "hello there"
    assert turn.reason == "stopped"
    assert 0.1 < turn.seconds < 0.4


def test_silence_ends_the_turn_without_a_second_press():
    rec = Recorder(FakeRecognizer(["said it"]), silence_seconds=0.2)
    turn = run_turn(rec, loud_after=0.02, silence=0.4)   # quiet longer than the window
    assert turn.reason == "silence"
    assert turn.text == "said it"


def test_max_seconds_cuts_a_long_talk_short():
    rec = Recorder(FakeRecognizer(["still going"]), max_seconds=0.3)
    async def _go():
        rec.start()
        for _ in range(20):
            rec.push(loud(0.05))
            await asyncio.sleep(0.02)
        return await asyncio.wait_for(rec.done, 2)
    turn = asyncio.run(_go())
    assert turn.reason == "max"
    assert turn.seconds <= 0.35


def test_cancel_sends_nothing_at_all():
    rec = Recorder(FakeRecognizer(["never heard"]))
    async def _go():
        rec.start()
        await asyncio.sleep(0.05)
        rec.push(loud(0.2))
        await asyncio.sleep(0.05)
        rec.cancel()
        return await rec.done
    turn = asyncio.run(_go())
    assert turn.reason == "cancelled"
    assert not rec._frames and rec._received == 0
    assert turn.text == ""


def test_a_broken_engine_is_an_empty_turn_not_a_crash():
    rec = Recorder(FakeRecognizer(raises=True))
    async def _go():
        rec.start()
        await asyncio.sleep(0.05)
        rec.push(loud(0.2))
        return await asyncio.wait_for(rec.done, 2)
    turn = asyncio.run(_go())
    assert turn.text == ""
    assert turn.reason == "error"


def test_partial_results_are_reported_as_they_arrive():
    seen = []
    rec = Recorder(FakeRecognizer(["hel", "hello", "hello world"]),
                   on_partial=seen.append)
    async def _go():
        rec.start()
        for _ in range(5):
            rec.push(loud(0.05))
            await asyncio.sleep(0.05)
        rec.stop()
        return await rec.done
    asyncio.run(_go())
    assert "hello" in seen


def test_state_signals_are_listening_then_idle():
    states = []
    rec = Recorder(FakeRecognizer(["ok"]), on_state=states.append, silence_seconds=0.2)
    turn = run_turn(rec, silence=0.4)
    assert turn.reason == "silence"
    assert states[0] == "listening"
    assert states[-1] == "idle"


def test_the_buffer_is_capped_so_a_long_talk_cannot_grow():
    rec = Recorder(FakeRecognizer(["x"]), max_seconds=0.5)
    asyncio.run(_push_lots(rec))
    assert rec._length() <= 0.51


async def _push_lots(rec):
    rec.start()
    for _ in range(50):
        rec.push(loud(0.05))
        await asyncio.sleep(0.005)
    rec.stop()
    await asyncio.wait_for(rec.done, 3)


def test_concurrent_push_and_read_do_not_lose_frames():
    rec = Recorder(FakeRecognizer(["concurrent"]), max_seconds=2)
    errors = []

    def produce():
        try:
            for _ in range(100):
                rec.push(loud(0.01))
                time.sleep(0.001)
        except Exception as error:      # noqa: BLE001
            errors.append(error)

    rec.start()
    thread = threading.Thread(target=produce)
    thread.start()
    deadline = time.time() + 2
    while time.time() < deadline:
        rec._take_new()
        time.sleep(0.002)
    thread.join()
    rec.stop()
    assert not errors
    assert rec._length() > 0


def test_peak_reads_a_sample_magnitude():
    assert _peak(b"\x00\x00") == 0.0
    assert _peak(bytes([0xFF, 0x7F])) > 0.99
    assert _peak(bytes([0x00, 0x80])) > 0.99      # negative full scale


def test_tone_has_the_expected_length():
    frames = tone_frames(0.02)
    assert len(frames) == int(RATE * 0.02) * 2


def test_no_audio_still_ends_at_the_wall_clock_limit():
    async def run():
        rec = Recorder(FakeRecognizer(), max_seconds=0.1)
        rec.start()
        try:
            return await asyncio.wait_for(rec.done, 1)
        finally:
            rec.cancel()

    turn = asyncio.run(run())
    assert turn.reason == "max"
    assert turn.seconds == 0


@pytest.mark.parametrize("cancel", [False, True])
def test_last_audio_is_drained_on_stop_and_discarded_on_cancel(cancel):
    polling = threading.Event()
    resume = threading.Event()

    class PausedRecognizer(FakeRecognizer):
        def result(self, final):
            if not final:
                polling.set()
                assert resume.wait(2)
            return ""

    async def run():
        engine = PausedRecognizer()
        rec = Recorder(engine)
        rec.start()
        assert await asyncio.to_thread(polling.wait, 1)
        frames = loud(0.02)
        rec.push(frames)
        if cancel:
            rec.cancel()
        else:
            rec.stop()
        resume.set()
        turn = await asyncio.wait_for(rec.done, 1)
        assert not rec._frames
        assert turn.reason == ("cancelled" if cancel else "stopped")
        assert engine.fed == (0 if cancel else len(frames))

    asyncio.run(run())


def test_engine_released_once_before_completion():
    class Engine:
        def __init__(self, outcome):
            self.outcome = outcome
            self.closed = 0

        def feed(self, frames):
            if self.outcome == "error":
                raise RuntimeError("decode failed")

        def result(self, final):
            return "hello"

        def close(self):
            self.closed += 1

    async def check(outcome):
        engine = Engine(outcome)
        recorder = Recorder(engine)
        recorder.start()
        recorder.push(loud(0.02))
        if outcome == "cancelled":
            recorder.cancel()
        else:
            recorder.stop()
        turn = await asyncio.wait_for(recorder.done, 2)
        assert turn.reason == outcome
        assert engine.closed == 1

    for outcome in ("stopped", "cancelled", "error"):
        asyncio.run(check(outcome))
