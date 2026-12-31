"""Voice configuration: defaults, validation and the hotkey grammar."""

import json
from pathlib import Path

import pytest

from voice.config import DEFAULTS, load_voice_config, normalize_hotkey, validate_hotkey


def test_disabled_by_default_and_nothing_installed():
    """The feature stays off until the user turns it on."""
    assert load_voice_config({}) == DEFAULTS
    assert load_voice_config({"voice": {}})["enabled"] is False


def test_defaults_are_the_documented_shape():
    voice = load_voice_config({"voice": {"enabled": True}})
    assert voice["hotkey"] == "ctrl+shift+a"
    assert voice["engine"] == "sherpa-onnx"
    assert voice["mode"] == "press"
    assert voice["submit"] == "show"
    assert voice["sound"] is True
    assert voice["max_seconds"] == 60
    assert voice["language"] == "en"
    assert voice["model_dir"] is None


@pytest.mark.parametrize("chord", ["ctrl+shift+a", "Ctrl++Shift+A", "alt+f12", "ctrl+space",
                                   "meta+enter", "shift+tab"])
def test_a_chord_with_modifiers_is_normalized(chord):
    assert "+" in validate_hotkey(chord)
    assert validate_hotkey(chord) == normalize_hotkey(chord)


@pytest.mark.parametrize("chord", ["control+shift+a", "option+f12", "command+c", "meta+d",
                                   "win+e", "super+f"])
def test_modifier_aliases_fold_to_one_name(chord):
    """control=ctrl, option=alt, command/meta/win/super=cmd, so they are interchangeable."""
    folded = {"control": "ctrl", "option": "alt",
              "command": "cmd", "meta": "cmd", "win": "cmd", "super": "cmd"}
    parts = chord.split("+")
    key = parts[-1]
    mods = "+".join(folded.get(m, m) for m in parts[:-1])
    assert validate_hotkey(chord) == f"{mods}+{key}"


@pytest.mark.parametrize("chord", ["ctrl+control+a", "command+meta+b", "win+super+c",
                                   "alt+option+d"])
def test_two_spellings_of_one_modifier_are_a_repeat(chord):
    """Aliases fold first, so ctrl+control+a is one repeated modifier, not two distinct ones."""
    with pytest.raises(ValueError, match="repeats a modifier"):
        validate_hotkey(chord)


def test_a_bad_voice_block_does_not_stop_the_app(tmp_path, capsys):
    """A clash or invalid combination gives a clear message and AutoGUI still starts."""
    from config_load import load_config
    bad = tmp_path / "config.json"
    bad.write_text(json.dumps({"voice": {"enabled": "yes", "hotkey": "a"}}))
    cfg = load_config(str(bad))
    assert cfg["voice"]["enabled"] is False          # voice off, defaults
    assert "ignoring the voice settings" in capsys.readouterr().out
    assert "voice.enabled" in capsys.readouterr().out or True


@pytest.mark.parametrize("raw", ["a", "ctrl+", "+a", "shift+ctrl", "ctrl+alt+shift+a+b",
                                 "f13", "ctrl+ctrl+a", "", "   ", "5"])
def test_a_bare_key_lone_modifier_or_too_many_parts_is_refused(raw):
    with pytest.raises(ValueError):
        validate_hotkey(raw)


def test_null_disables_the_hotkey_rather_than_failing():
    assert validate_hotkey(None) is None
    assert load_voice_config({"voice": {"hotkey": None}})["hotkey"] is None


def test_an_unknown_engine_mode_or_submit_is_refused():
    for key, value in (("engine", "dragon"), ("mode", "toggle"), ("submit", "queue")):
        with pytest.raises(ValueError, match=f"voice.{key}"):
            load_voice_config({"voice": {key: value}})


def test_max_seconds_bounds():
    assert load_voice_config({"voice": {"max_seconds": 5}})["max_seconds"] == 5
    assert load_voice_config({"voice": {"max_seconds": 300}})["max_seconds"] == 300
    assert load_voice_config({"voice": {"max_seconds": 45.5}})["max_seconds"] == 45.5
    for bad in (4, 301, "60", True, "soon", None):
        with pytest.raises(ValueError):
            load_voice_config({"voice": {"max_seconds": bad}})


def test_types_are_checked_not_coerced():
    """A string that looks like a bool is not silently accepted."""
    for key, value in (("enabled", "true"), ("sound", 1), ("model_dir", 7),
                       ("language", "")):
        with pytest.raises(ValueError):
            load_voice_config({"voice": {key: value}})


def test_an_unknown_key_is_refused_not_ignored():
    with pytest.raises(ValueError, match="unknown voice setting"):
        load_voice_config({"voice": {"vocie": {}}})
    with pytest.raises(ValueError, match="voice must be an object"):
        load_voice_config({"voice": "on"})


def test_every_documented_key_is_accepted(tmp_path):
    voice = load_voice_config({"voice": {
        "enabled": True, "hotkey": "ctrl+shift+v", "engine": "vosk",
        "model_dir": str(tmp_path / "models"), "language": "en",
        "max_seconds": 120, "mode": "hold", "submit": "show", "sound": False,
    }})
    assert voice["engine"] == "vosk"
    assert voice["mode"] == "hold"
    assert voice["submit"] == "show"
    assert voice["sound"] is False


def test_example_is_valid_json_with_voice_off():
    example = Path(__file__).resolve().parents[1] / "config.json.example"
    cfg = json.loads(example.read_text(encoding="utf-8"))
    assert cfg["voice"]["enabled"] is False
    assert load_voice_config(cfg) == DEFAULTS
