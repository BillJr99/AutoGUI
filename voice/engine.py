"""Build a local recognizer on demand. Tests can inject a scripted recognizer."""

from __future__ import annotations

from functools import partial


class RepeatingRecognizer:
    """Return a scripted final result for tests."""

    def __init__(self, final_text: str = "") -> None:
        self._final_text = final_text

    def feed(self, frames: bytes) -> None:
        # A real engine consumes the frames here; a stand-in only needs to accept them.
        return None

    def result(self, final: bool) -> str:
        return self._final_text if final else ""


def load_engine(engine: str, model_dir: str | None):
    """Keep one local model and create a separate decoder stream for each turn."""
    from voice.adapters import SherpaRecognizer, VoskRecognizer

    if engine == "sherpa-onnx":
        return partial(SherpaRecognizer, model=SherpaRecognizer.load_model(model_dir))
    if engine == "vosk":
        return partial(VoskRecognizer, model=VoskRecognizer.load_model(model_dir))
    raise ValueError(f"unknown voice engine {engine!r}")
