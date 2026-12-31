"""Streaming engine adapters behind the Recognizer interface in voice.engine.

sherpa-onnx and Vosk stay optional: each package imports only inside the factory that needs
it, so a machine without either still runs everything else. Every setup failure raises
VoiceEngineError before a single frame is recorded: a missing package, a missing model_dir, a
missing model file. No download, no default folder, no network. Sample rate and frame format
are the recorder's: 16 kHz mono 16-bit PCM (voice.recorder.RATE).
"""

from __future__ import annotations

import array
import json
import os
import threading

from voice.recorder import RATE


class VoiceEngineError(RuntimeError):
    """One clear error for every engine setup failure: nothing was recorded."""


def _need_model_dir(engine: str, model_dir: str | None) -> str:
    if not model_dir:
        raise VoiceEngineError(
            f"voice engine {engine!r} needs voice.model_dir set to a local model folder; "
            "a model is never downloaded for you"
        )
    if not os.path.isdir(model_dir):
        raise VoiceEngineError(
            f"voice engine {engine!r}: model folder not found: {model_dir}"
        )
    return model_dir


def _s16_to_f32(frames: bytes) -> array.array:
    """Little-endian int16 mono bytes to float32 in [-1, 1); a trailing byte is dropped."""
    out = array.array("f")
    for offset in range(0, len(frames) - 1, 2):
        out.append(int.from_bytes(frames[offset:offset + 2], "little", signed=True) / 32768.0)
    return out


class SherpaRecognizer:
    """OnlineRecognizer with one stream: partial text while feeding, final text at the end."""

    _FILES = ("tokens.txt", "encoder.onnx", "decoder.onnx", "joiner.onnx")

    @classmethod
    def load_model(cls, model_dir: str | None):
        folder = _need_model_dir("sherpa-onnx", model_dir)
        try:
            import sherpa_onnx
        except ImportError:
            raise VoiceEngineError(
                "voice engine 'sherpa-onnx' needs the sherpa-onnx package "
                "(pip install sherpa-onnx) and a local model folder"
            ) from None
        for name in cls._FILES:
            path = os.path.join(folder, name)
            if not os.path.isfile(path):
                raise VoiceEngineError(
                    f"voice engine 'sherpa-onnx': model file missing: {path}"
                )
        try:
            return sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=os.path.join(folder, "tokens.txt"),
                encoder=os.path.join(folder, "encoder.onnx"),
                decoder=os.path.join(folder, "decoder.onnx"),
                joiner=os.path.join(folder, "joiner.onnx"),
                enable_endpoint_detection=True,
            )
        except Exception as error:
            raise VoiceEngineError(f"voice engine 'sherpa-onnx' failed to start: {error}") from None

    def __init__(self, model_dir: str | None = None, *, model=None) -> None:
        self._recognizer = model if model is not None else self.load_model(model_dir)
        try:
            self._stream = self._recognizer.create_stream()
            self._stream.accept_waveform(RATE, _s16_to_f32(b""))
        except Exception as error:
            raise VoiceEngineError(
                f"voice engine 'sherpa-onnx' failed to start: {error}"
            ) from None
        self._lock = threading.RLock()
        self._finished = False
        self._closed = False

    def _check_open(self) -> None:
        if self._closed:
            raise VoiceEngineError("voice engine 'sherpa-onnx' is closed")

    def feed(self, frames: bytes) -> None:
        with self._lock:
            self._check_open()
            if not frames:
                return
            try:
                self._stream.accept_waveform(RATE, _s16_to_f32(frames))
                while self._recognizer.is_ready(self._stream):
                    self._recognizer.decode_stream(self._stream)
            except Exception as error:
                self.close()
                raise VoiceEngineError(
                    f"voice engine 'sherpa-onnx' failed while feeding audio: {error}"
                ) from None

    def result(self, final: bool) -> str:
        with self._lock:
            self._check_open()
            if final and not self._finished:
                self._stream.input_finished()
                while self._recognizer.is_ready(self._stream):
                    self._recognizer.decode_stream(self._stream)
                self._finished = True
            return self._recognizer.get_result(self._stream).strip()

    def close(self) -> None:
        """Detach from the engine; a second call does nothing."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stream = None
            self._recognizer = None


def _json_text(payload: str, key: str) -> str:
    try:
        value = json.loads(payload).get(key, "")
    except (ValueError, AttributeError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


class VoskRecognizer:
    """KaldiRecognizer on raw bytes: partial text per chunk, final text at the end."""

    @classmethod
    def load_model(cls, model_dir: str | None):
        folder = _need_model_dir("vosk", model_dir)
        try:
            import vosk
        except ImportError:
            raise VoiceEngineError(
                "voice engine 'vosk' needs the vosk package "
                "(pip install vosk) and a local model folder"
            ) from None
        try:
            return vosk.Model(folder)
        except Exception as error:
            raise VoiceEngineError(
                f"voice engine 'vosk': cannot load a model from {folder}: {error}"
            ) from None

    def __init__(self, model_dir: str | None = None, *, model=None) -> None:
        self._model = model if model is not None else self.load_model(model_dir)
        try:
            import vosk
            self._recognizer = vosk.KaldiRecognizer(self._model, RATE)
        except Exception as error:
            raise VoiceEngineError(f"voice engine 'vosk' failed to start: {error}") from None
        self._lock = threading.RLock()
        self._partial = ""
        self._final = ""
        self._closed = False

    def _check_open(self) -> None:
        if self._closed:
            raise VoiceEngineError("voice engine 'vosk' is closed")

    def feed(self, frames: bytes) -> None:
        with self._lock:
            self._check_open()
            if not frames:
                return
            try:
                if self._recognizer.AcceptWaveform(frames):
                    self._append_final(_json_text(self._recognizer.Result(), "text"))
                else:
                    self._partial = _json_text(self._recognizer.PartialResult(), "partial")
            except Exception as error:
                self.close()
                raise VoiceEngineError(
                    f"voice engine 'vosk' failed while feeding audio: {error}"
                ) from None

    def _append_final(self, text: str) -> None:
        """Keep completed phrases in order, including repetitions."""
        self._partial = ""
        text = text.strip()
        if text:
            self._final = text if not self._final else self._final + " " + text

    def result(self, final: bool) -> str:
        with self._lock:
            self._check_open()
            if final:
                try:
                    self._append_final(_json_text(self._recognizer.FinalResult(), "text"))
                except Exception as error:
                    self.close()
                    raise VoiceEngineError(
                        f"voice engine 'vosk' failed to finish recognition: {error}"
                    ) from None
                return self._final
            return " ".join(filter(None, (self._final, self._partial)))

    def close(self) -> None:
        """Detach from the engine; a second call does nothing."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._recognizer = None
            self._model = None
