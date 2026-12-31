"""The engine adapters against fake sherpa-onnx and vosk modules.

No test here touches a microphone, downloads a model, or loads a real engine: sys.modules
carries scripted fakes and tmp_path carries the model folders. A test that needs the real
packages is out of scope on purpose (the md says so).
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from voice.adapters import SherpaRecognizer, VoiceEngineError, VoskRecognizer
from voice.engine import load_engine
from voice.recorder import RATE


class FakeStream:
    def __init__(self):
        self.fed = []
        self.finished = False
        self.decode_calls = 0
        self.text = ""

    def accept_waveform(self, sample_rate, samples):
        assert sample_rate == RATE
        self.fed.append(bytes(samples))

    def input_finished(self):
        self.finished = True


class FakeOnlineRecognizer:
    fail_make = False
    fail_decode = False

    def __init__(self):
        self.stream = FakeStream()
        self._ready = 0

    @classmethod
    def from_transducer(cls, **kwargs):
        cls.last_kwargs = dict(kwargs)
        if cls.fail_make:
            raise RuntimeError("bad model bundle")
        return cls()

    def create_stream(self):
        self.stream = FakeStream()
        return self.stream

    def is_ready(self, stream):
        if self._ready > 0:
            self._ready -= 1
            return True
        return False

    def decode_stream(self, stream):
        stream.decode_calls += 1
        if type(self).fail_decode:
            raise RuntimeError("decode broke")

    def get_result(self, stream):
        return stream.text


def install_sherpa(monkeypatch, **kwargs):
    module = types.ModuleType("sherpa_onnx")
    FakeOnlineRecognizer.fail_make = kwargs.get("fail_make", False)
    FakeOnlineRecognizer.fail_decode = kwargs.get("fail_decode", False)
    module.OnlineRecognizer = FakeOnlineRecognizer
    monkeypatch.setitem(sys.modules, "sherpa_onnx", module)
    return module


def sherpa_dir(tmp_path, missing=()):
    folder = tmp_path / "sherpa"
    folder.mkdir()
    for name in ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx"):
        if name not in missing:
            (folder / name).write_bytes(b"fake")
    return str(folder)


class FakeKaldiRecognizer:
    def __init__(self, model, sample_rate):
        assert sample_rate == RATE
        self.model = model
        self.chunks = []
        self.accept_script = []
        self.result_texts = []
        self.partial_text = ""
        self.final_text = ""

    def AcceptWaveform(self, data):
        self.chunks.append(bytes(data))
        return self.accept_script.pop(0) if self.accept_script else False

    def Result(self):
        if self.result_texts:
            return json.dumps({"text": self.result_texts.pop(0)})
        return json.dumps({"text": self.final_text})

    def PartialResult(self):
        return json.dumps({"partial": self.partial_text})

    def FinalResult(self):
        return json.dumps({"text": self.final_text})


class FakeModel:
    fail = False
    seen: list[str] = []

    def __init__(self, path):
        type(self).seen.append(path)
        if type(self).fail:
            raise RuntimeError("no model files there")


def install_vosk(monkeypatch, **kwargs):
    module = types.ModuleType("vosk")
    FakeModel.fail = kwargs.get("fail_make", False)
    module.Model = FakeModel
    module.KaldiRecognizer = FakeKaldiRecognizer
    monkeypatch.setitem(sys.modules, "vosk", module)
    return module


def test_sherpa_partial_then_final(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    rec = SherpaRecognizer(model_dir=sherpa_dir(tmp_path))
    rec.feed(b"\x01\x00" * 800)
    rec._stream.text = "hel"
    assert rec.result(False) == "hel"
    rec.feed(b"\x02\x00" * 800)
    rec._stream.text = "hello"
    assert rec.result(False) == "hello"
    assert rec.result(True) == "hello"


def test_sherpa_end_of_speech(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    rec = SherpaRecognizer(model_dir=sherpa_dir(tmp_path))
    rec.feed(b"\x01\x00" * 800)
    rec._stream.text = "done talking"
    assert rec.result(True) == "done talking"
    assert rec._stream.finished
    rec.close()


def test_vosk_partial_then_final(monkeypatch, tmp_path):
    install_vosk(monkeypatch)
    folder = tmp_path / "vosk"
    folder.mkdir()
    rec = VoskRecognizer(model_dir=str(folder))
    inner = rec._recognizer
    inner.accept_script = [False]
    inner.partial_text = "hel"
    rec.feed(b"\x01\x00" * 800)
    assert rec.result(False) == "hel"
    inner.accept_script = [True]
    inner.result_texts = ["hello"]
    rec.feed(b"\x02\x00" * 800)
    assert rec.result(True) == "hello"


def test_empty_audio_gives_no_text(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    folder = tmp_path / "vosk"
    folder.mkdir()
    install_vosk(monkeypatch)
    for rec in (SherpaRecognizer(model_dir=sherpa_dir(tmp_path)), VoskRecognizer(model_dir=str(folder))):
        rec.feed(b"")
        assert rec.result(False) == ""
        assert rec.result(True) == ""
        rec.close()


def test_missing_package(monkeypatch, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    with pytest.raises(VoiceEngineError, match="sherpa-onnx"):
        SherpaRecognizer(model_dir=str(folder))
    monkeypatch.setitem(sys.modules, "vosk", None)
    with pytest.raises(VoiceEngineError, match="vosk"):
        VoskRecognizer(model_dir=str(folder))


def test_missing_model_dir():
    with pytest.raises(VoiceEngineError, match="model_dir"):
        SherpaRecognizer(model_dir=None)
    with pytest.raises(VoiceEngineError, match="not found"):
        VoskRecognizer(model_dir="/no/such/voice/model")


def test_sherpa_missing_model_file(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    with pytest.raises(VoiceEngineError, match="tokens.txt"):
        SherpaRecognizer(model_dir=sherpa_dir(tmp_path, missing=("tokens.txt",)))


def test_vosk_unreadable_model(monkeypatch, tmp_path):
    install_vosk(monkeypatch, fail_make=True)
    folder = tmp_path / "vosk"
    folder.mkdir()
    with pytest.raises(VoiceEngineError, match="cannot load"):
        VoskRecognizer(model_dir=str(folder))


def test_decode_error_closes_once_and_raises(monkeypatch, tmp_path):
    install_sherpa(monkeypatch, fail_decode=True)
    rec = SherpaRecognizer(model_dir=sherpa_dir(tmp_path))
    rec._recognizer._ready = 1
    stream = rec._stream
    with pytest.raises(VoiceEngineError, match="decode broke"):
        rec.feed(b"\x01\x00" * 800)
    assert stream.decode_calls == 1
    with pytest.raises(VoiceEngineError, match="closed"):
        rec.feed(b"\x01\x00" * 800)
    assert stream.decode_calls == 1


def test_vosk_two_segments_then_empty_final(monkeypatch, tmp_path):
    install_vosk(monkeypatch)
    folder = tmp_path / "vosk"
    folder.mkdir()
    rec = VoskRecognizer(model_dir=str(folder))
    inner = rec._recognizer
    inner.accept_script = [True, True]
    inner.result_texts = ["hello", "world"]
    inner.final_text = ""
    rec.feed(b"\x01\x00" * 800)
    rec.feed(b"\x02\x00" * 800)
    assert rec.result(False) == "hello world"
    assert rec.result(True) == "hello world"


def test_vosk_empty_last_chunk_keeps_text(monkeypatch, tmp_path):
    install_vosk(monkeypatch)
    folder = tmp_path / "vosk"
    folder.mkdir()
    rec = VoskRecognizer(model_dir=str(folder))
    inner = rec._recognizer
    inner.accept_script = [True, True]
    inner.result_texts = ["hello", ""]
    inner.final_text = ""
    rec.feed(b"\x01\x00" * 800)
    rec.feed(b"\x02\x00" * 800)
    assert rec.result(True) == "hello"


def test_close_called_once(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    rec = SherpaRecognizer(model_dir=sherpa_dir(tmp_path))
    rec.close()
    rec.close()
    with pytest.raises(VoiceEngineError, match="closed"):
        rec.feed(b"\x01\x00")


def test_factory_builds_each_engine(monkeypatch, tmp_path):
    install_sherpa(monkeypatch)
    install_vosk(monkeypatch)
    folder = tmp_path / "vosk"
    folder.mkdir()
    sherpa = load_engine("sherpa-onnx", sherpa_dir(tmp_path))
    first = sherpa()
    model, stream = first._recognizer, first._stream
    stream.text = "first turn"
    first.close()
    second = sherpa()
    assert second._recognizer is model
    assert second._stream is not stream
    assert second.result(False) == ""
    vosk = load_engine("vosk", str(folder))
    first = vosk()
    model, decoder = first._model, first._recognizer
    first.close()
    second = vosk()
    assert second._model is model
    assert second._recognizer is not decoder
    assert FakeModel.seen.count(str(folder)) == 1
    with pytest.raises(ValueError, match="unknown voice engine"):
        load_engine("whisper", None)


@pytest.mark.parametrize("tail", ["go", "ago", "again"])
def test_vosk_keeps_repeated_words_after_pause(monkeypatch, tmp_path, tail):
    install_vosk(monkeypatch)
    rec = VoskRecognizer(str(tmp_path))
    inner = rec._recognizer
    inner.accept_script = [True, False]
    inner.result_texts = ["ago"]
    inner.partial_text = tail
    inner.final_text = tail
    rec.feed(bytes(32))
    rec.feed(bytes(32))
    assert rec.result(False) == "ago " + tail
    assert rec.result(True) == "ago " + tail


def test_vosk_final_error_releases_engine(monkeypatch, tmp_path):
    install_vosk(monkeypatch)
    rec = VoskRecognizer(str(tmp_path))

    def fail():
        raise RuntimeError("final decode failed")

    monkeypatch.setattr(rec._recognizer, "FinalResult", fail)
    with pytest.raises(VoiceEngineError, match="final decode failed"):
        rec.result(True)
    assert rec._recognizer is None and rec._model is None
    with pytest.raises(VoiceEngineError, match="closed"):
        rec.result(True)
    rec.close()
