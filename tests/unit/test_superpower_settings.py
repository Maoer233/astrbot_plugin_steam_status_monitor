"""超能力词条设置：默认全年龄词条、旧安装继承过渡、下载旧版、自定义与空值回退。"""

import builtins
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.infrastructure.clients import legacy_wordlist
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
from src.shared.paths import ABILITIES_PATH, OLD_ABILITIES_PATH

ROOT = Path(__file__).resolve().parents[2]
TODAY = "2026-12-31"
OLD_SAMPLE = "旧版词甲\n旧版词乙\n".encode("utf-8")
HEALTHY_SAMPLE = "健康词甲\n健康词乙\n"


def test_schema_default_is_all_ages():
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["superpower_wordlist"]["default"] == "all_ages"
    assert schema["superpower_wordlist"]["options"] == ["all_ages", "legacy", "custom"]
    assert schema["superpower_custom_words"]["default"] == ""
    assert DEFAULT_WORDLIST == "all_ages"


def test_default_asset_is_the_only_all_ages_list_in_package():
    assert ABILITIES_PATH.name == "abilities_all_ages.txt"
    words = [line.strip() for line in ABILITIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(words) == 81 and "超音速飞行" in words
    # 用规范化文本的 SHA-256 锁定全年龄词条集内容（不在测试中写入旧词条原文）。
    normalized = ("\n".join(words) + "\n").encode("utf-8")
    assert hashlib.sha256(normalized).hexdigest() == "b8cb05fd0d0c4356c40ff19a8dce8b70e08583820811ccd063dcbffab7729c2c"
    # 旧版词条与 v5.0.2 的临时文件都不得再随仓库/发布包分发。
    assert not Path(OLD_ABILITIES_PATH).exists()
    assert not (ROOT / "assets" / "abilities_legacy.txt").exists()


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
    healthy.write_text(HEALTHY_SAMPLE, encoding="utf-8")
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
    # 自定义为空、空值、未知值均回退全年龄词条
    for mode in ("custom", "", "bogus"):
        picker.configure(wordlist=mode, custom_words="   ")
        assert picker.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}


def test_missing_legacy_file_falls_back_to_healthy(tmp_path):
    healthy = tmp_path / "healthy.txt"
    healthy.write_text(HEALTHY_SAMPLE, encoding="utf-8")
    picker = SuperpowerPicker(healthy, tmp_path / "not-downloaded.txt")
    picker.configure(wordlist="legacy")
    assert picker.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}
    assert not picker.legacy_available()


def test_apply_runtime_config_defaults_and_explicit_modes(tmp_path):
    healthy, _, legacy = _picker(tmp_path)
    plugin = SimpleNamespace(superpower=healthy)
    _apply(plugin, {"superpower_wordlist": "", "superpower_custom_words": ""})
    assert plugin.config["superpower_wordlist"] == "all_ages"
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}

    _apply(plugin, {"superpower_wordlist": "legacy"})
    assert plugin.superpower.get("sid-1", today=TODAY) in {"旧版词甲", "旧版词乙"}

    _apply(plugin, {"superpower_wordlist": "custom", "superpower_custom_words": "  自定义甲  \n自定义乙"})
    assert plugin.config["superpower_custom_words"] == "自定义甲\n自定义乙"
    assert plugin.superpower.get("sid-1", today=TODAY) in {"自定义甲", "自定义乙"}

    _apply(plugin, {"superpower_wordlist": "custom", "superpower_custom_words": ""})
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}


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


def _fake_old_install(monkeypatch, tmp_path, raw=OLD_SAMPLE):
    """模拟旧安装遗留的 assets/abilities.txt（旧版哈希）。"""
    old = tmp_path / "old_install_abilities.txt"
    old.write_bytes(raw)
    monkeypatch.setattr(legacy_wordlist, "OLD_ABILITIES_PATH", old)
    monkeypatch.setattr(legacy_wordlist, "LEGACY_WORDLIST_SHA256", hashlib.sha256(OLD_SAMPLE).hexdigest())
    monkeypatch.setattr(legacy_wordlist, "LEGACY_WORDLIST_SHA256_CRLF", hashlib.sha256(OLD_SAMPLE).hexdigest())
    return old


def _legacy_plugin(tmp_path, data_dir):
    healthy = tmp_path / "healthy.txt"
    healthy.write_text(HEALTHY_SAMPLE, encoding="utf-8")
    return SimpleNamespace(
        data_dir=str(data_dir),
        superpower=SuperpowerPicker(healthy, legacy_wordlist.legacy_wordlist_path(data_dir)),
    )


def test_old_installation_inherits_legacy_wordlist_once(tmp_path, monkeypatch):
    old = _fake_old_install(monkeypatch, tmp_path)
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    plugin = _legacy_plugin(tmp_path, data_dir)
    _apply(plugin, {})
    # 旧用户升级过渡：自动继续用旧版词条（不是替换成全年龄），原旧文件保留不动。
    assert plugin.config["superpower_wordlist"] == "legacy"
    assert (data_dir / "abilities_legacy.txt").read_bytes() == OLD_SAMPLE
    assert old.exists() and old.read_bytes() == OLD_SAMPLE
    assert plugin.superpower.get("sid-1", today=TODAY) in {"旧版词甲", "旧版词乙"}

    # 用户之后主动改回全年龄，重启后不会被过渡逻辑重置。
    plugin.config["superpower_wordlist"] = "all_ages"
    again = _legacy_plugin(tmp_path, data_dir)
    _apply(again, plugin.config)
    assert again.config["superpower_wordlist"] == "all_ages"
    assert again.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}
    assert old.exists()


def test_new_install_keeps_all_ages_and_does_not_inherit(tmp_path, monkeypatch):
    monkeypatch.setattr(legacy_wordlist, "OLD_ABILITIES_PATH", tmp_path / "absent_abilities.txt")
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    plugin = _legacy_plugin(tmp_path, data_dir)
    _apply(plugin, {})
    assert plugin.config["superpower_wordlist"] == "all_ages"
    assert not (data_dir / "abilities_legacy.txt").exists()
    assert plugin.superpower.get("sid-1", today=TODAY) in {"健康词甲", "健康词乙"}


def test_healthy_leftover_abilities_txt_is_not_treated_as_old(tmp_path, monkeypatch):
    # 如果某处残留的是全年龄内容（不是旧版哈希），不得被误认成旧词条去继承。
    old = _fake_old_install(monkeypatch, tmp_path, raw=(HEALTHY_SAMPLE).encode("utf-8"))
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir()
    plugin = _legacy_plugin(tmp_path, data_dir)
    _apply(plugin, {})
    assert plugin.config["superpower_wordlist"] == "all_ages"
    assert not (data_dir / "abilities_legacy.txt").exists()
    assert old.read_bytes() == HEALTHY_SAMPLE.encode("utf-8")


def test_validate_legacy_wordlist_shape():
    assert legacy_wordlist.validate_legacy_wordlist(b" a \n\n b\n") == ["a", "b"]
    with pytest.raises(legacy_wordlist.LegacyWordlistError):
        legacy_wordlist.validate_legacy_wordlist(b"")
    with pytest.raises(legacy_wordlist.LegacyWordlistError):
        legacy_wordlist.validate_legacy_wordlist(("x" * 31).encode("utf-8"))
    assert legacy_wordlist.LEGACY_WORDLIST_TAG == "wordlist-legacy-v1"
    assert "releases/download/wordlist-legacy-v1/" in legacy_wordlist.LEGACY_WORDLIST_URL


@pytest.mark.asyncio
async def test_download_legacy_wordlist_validates_and_saves(tmp_path, monkeypatch):
    payload = OLD_SAMPLE
    seen = {}

    class Response:
        status_code = 200
        content = payload

    class Client:
        def __init__(self, *args, **kwargs):
            seen["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            seen["url"] = url
            return Response()

    monkeypatch.setattr(legacy_wordlist.httpx, "AsyncClient", Client)
    count = await legacy_wordlist.download_legacy_wordlist(
        tmp_path, expected_sha256=hashlib.sha256(payload).hexdigest(),
    )
    assert count == 2
    assert legacy_wordlist.legacy_wordlist_path(tmp_path).endswith("abilities_legacy.txt")
    assert Path(legacy_wordlist.legacy_wordlist_path(tmp_path)).read_bytes() == payload
    assert seen["url"] == legacy_wordlist.LEGACY_WORDLIST_URL
    assert seen["kwargs"]["follow_redirects"] is True


@pytest.mark.asyncio
async def test_download_rejects_wrong_hash_and_leaves_no_file(tmp_path, monkeypatch):
    class Response:
        status_code = 200
        content = b"not-the-old-list\n"

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            return Response()

    monkeypatch.setattr(legacy_wordlist.httpx, "AsyncClient", Client)
    with pytest.raises(legacy_wordlist.LegacyWordlistError):
        await legacy_wordlist.download_legacy_wordlist(tmp_path)
    assert not Path(legacy_wordlist.legacy_wordlist_path(tmp_path)).exists()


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
