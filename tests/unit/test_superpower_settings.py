"""超能力词条设置：默认全年龄健康词条、旧版显式可选、自定义与空值回退。"""

import builtins
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.plugin import runtime_config
from src.plugin.runtime_config import apply_hot_update, apply_runtime_config, validated_patch
from src.plugin.settings_update import parse_setting, web_settings_payload
from src.presentation.renderers.superpower import (
    DEFAULT_WORDLIST,
    SuperpowerPicker,
    normalize_custom_words,
    normalize_wordlist,
    split_custom_words,
)
from src.shared.paths import ABILITIES_LEGACY_PATH, ABILITIES_PATH

ROOT = Path(__file__).resolve().parents[2]
TODAY = "2026-12-31"


def test_schema_default_is_all_ages():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["superpower_wordlist"]["default"] == "all_ages"
    assert schema["superpower_wordlist"]["options"] == ["all_ages", "legacy", "custom"]
    assert schema["superpower_custom_words"]["default"] == ""
    assert DEFAULT_WORDLIST == "all_ages"


def test_default_asset_is_the_healthy_all_ages_list():
    words = [line.strip() for line in ABILITIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert words and len(words) >= 50
    for racy in ("胸部变成F杯", "唧唧变粗", "立即发情", "无限津液", "脑内高潮", "诱惑术"):
        assert racy not in words, f"默认词条不应包含旧版擦边词条：{racy}"
    assert "超音速飞行" in words
    # 旧版词条仍然单独保留，但不在默认文件里。
    legacy = [line.strip() for line in ABILITIES_LEGACY_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "唧唧变粗" in legacy
    assert "胸部变成F杯" in legacy


def test_unknown_or_empty_wordlist_falls_back_to_all_ages():
    assert normalize_wordlist("") == "all_ages"
    assert normalize_wordlist(None) == "all_ages"
    assert normalize_wordlist("  ALL_AGES ") == "all_ages"
    assert normalize_wordlist("legacy") == "legacy"
    assert normalize_wordlist("custom") == "custom"
    assert normalize_wordlist("bogus") == "all_ages"


def test_split_and_normalize_custom_words():
    assert split_custom_words(" 会飞 \n\n 会飞 \n 读心, 隐身、读心 ") == ["会飞", "读心", "隐身"]
    assert normalize_custom_words(" 会飞 \n 会飞 \n读心 ") == "会飞\n读心"
    assert normalize_custom_words("") == ""
    with pytest.raises(ValueError):
        normalize_custom_words("x" * 31)
    with pytest.raises(ValueError):
        normalize_custom_words("\n".join(f"词{i}" for i in range(201)))


def test_parse_setting_validates_wordlist_and_custom_words():
    assert parse_setting("superpower_wordlist", " ALL_AGES ") == "all_ages"
    with pytest.raises(ValueError):
        parse_setting("superpower_wordlist", "nope")
    assert parse_setting("superpower_custom_words", " 会飞 \n 读心 ") == "会飞\n读心"
    with pytest.raises(ValueError):
        parse_setting("superpower_custom_words", "x" * 31)
    with pytest.raises(ValueError):
        parse_setting("superpower_custom_words", None)


def test_validated_patch_accepts_wordlist_fields():
    patch_ = validated_patch({"superpower_wordlist": "custom", "superpower_custom_words": "会飞\n读心"})
    assert patch_ == {"superpower_wordlist": "custom", "superpower_custom_words": "会飞\n读心"}
    with pytest.raises(ValueError):
        validated_patch({"superpower_wordlist": "legacy-bogus"})


def test_web_settings_payload_returns_new_defaults():
    payload = web_settings_payload({})
    assert payload["superpower_wordlist"] == "all_ages"
    assert payload["superpower_custom_words"] == ""


def _picker(tmp_path):
    healthy = tmp_path / "healthy.txt"
    healthy.write_text("健康词甲\n健康词乙\n", encoding="utf-8")
    legacy = tmp_path / "legacy.txt"
    legacy.write_text("旧版词甲\n旧版词乙\n", encoding="utf-8")
    return SuperpowerPicker(healthy, legacy), healthy, legacy


def _apply(plugin, config):
    with patch("src.plugin.runtime_config.configure_tls"), patch(
        "src.plugin.runtime_config.ITADClient"
    ), patch("src.plugin.runtime_config.register_sensitive_values"):
        apply_runtime_config(plugin, config)


def test_picker_defaults_to_healthy_words(tmp_path):
    picker, _, _ = _picker(tmp_path)
    assert picker.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}
    picker.configure(wordlist="legacy")
    assert picker.get("sid-1", today=TODAY) in {"旧版词甲", "旧版词乙"}
    picker.configure(wordlist="custom", custom_words="自定义甲\n自定义乙")
    assert picker.get("sid-1", today=TODAY) in {"自定义甲", "自定义乙"}
    # 自定义为空、空值、未知值均回退全年龄健康词条
    for mode in ("custom", "", "bogus"):
        picker.configure(wordlist=mode, custom_words="   ")
        assert picker.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}


def test_apply_runtime_config_defaults_and_explicit_modes(tmp_path):
    plugin = SimpleNamespace(superpower=_picker(tmp_path)[0])
    _apply(plugin, {"superpower_wordlist": "", "superpower_custom_words": ""})
    assert plugin.config["superpower_wordlist"] == "all_ages"
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}

    _apply(plugin, {"superpower_wordlist": "custom", "superpower_custom_words": "  自定义甲  \n自定义乙"})
    assert plugin.config["superpower_custom_words"] == "自定义甲\n自定义乙"
    assert plugin.superpower.get("sid-1", today=TODAY) in {"自定义甲", "自定义乙"}

    _apply(plugin, {"superpower_wordlist": "custom", "superpower_custom_words": ""})
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}

    _apply(plugin, {"superpower_wordlist": "legacy"})
    assert plugin.superpower.get("sid-1", today=TODAY) in {"旧版词甲", "旧版词乙"}


def test_hot_update_switches_wordlist_immediately(tmp_path):
    plugin = SimpleNamespace(superpower=_picker(tmp_path)[0])
    _apply(plugin, {})
    with patch("src.plugin.runtime_config.register_sensitive_values"):
        ok, _message = apply_hot_update(plugin, "superpower_wordlist", "legacy")
    assert ok
    assert plugin.config["superpower_wordlist"] == "legacy"
    assert plugin.superpower.get("sid-1", today=TODAY) in {"旧版词甲", "旧版词乙"}
    with patch("src.plugin.runtime_config.register_sensitive_values"):
        ok, _message = apply_hot_update(plugin, "superpower_wordlist", "all_ages")
    assert ok
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}


def test_socks_support_only_warns_and_never_installs(monkeypatch):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "socksio":
            raise ImportError("synthetic missing socksio")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with patch.object(runtime_config.logger, "warning") as warning:
        runtime_config.ensure_socks_support("socks5://127.0.0.1:1080")
    warning.assert_called_once()
    assert "pip install httpx[socks]" in str(warning.call_args)
    source = Path(runtime_config.__file__).read_text(encoding="utf-8")
    assert "import subprocess" not in source
    assert "check_call" not in source
    assert "import sys" not in source


def test_socks_support_ignores_non_socks_proxy():
    with patch.object(runtime_config.logger, "warning") as warning:
        runtime_config.ensure_socks_support("http://127.0.0.1:7890")
        runtime_config.ensure_socks_support(None)
    warning.assert_not_called()
