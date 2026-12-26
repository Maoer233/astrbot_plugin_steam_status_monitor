"""Verify settings disclosure and commit behavior with synthetic values only."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.core.config.astrbot_config import AstrBotConfig

from src.plugin.runtime_config import apply_hot_update, apply_runtime_config
from src.presentation.commands import ops
from src.presentation.web import admin_api
from src.shared.config_policy import presence_channels
from src.shared.network import get_ssl_ca_file


DEFAULTS = {
    "image_render_style": "glass",
    "notify_send_text": True,
    "notify_send_image": True,
    "enable_presence_image": True,
    "enable_proxy": False,
    "steam_api_key": "synthetic-steam-secret",
    "sgdb_api_key": "synthetic-sgdb-secret",
    "itad_api_key": "synthetic-itad-secret",
    "qq_official_secret": "synthetic-qq-secret",
    "proxy_url": "http://demo:synthetic-proxy-secret@proxy.invalid:8080",
    "qq_official_callback_url": "https://example.invalid/qq/synthetic-route-secret",
    "notify_sessions": {"group-demo": "test:GroupMessage:12345678"},
}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Assert directly on the data given to the SDK's response builder.
    monkeypatch.setattr(admin_api, "json_response", lambda data, status_code=200: (status_code, data))
    monkeypatch.setattr(admin_api, "error_response", lambda error, status_code=400: (status_code, {"error": error}))
    path = tmp_path / "settings.json"
    plugin = SimpleNamespace(config=AstrBotConfig(str(path), default_config=dict(DEFAULTS)), proxy=None)
    return admin_api.WebAdminAPI(plugin, admin_service=object()), plugin, path


def request(data):
    return SimpleNamespace(json=AsyncMock(return_value=data))


@pytest.mark.asyncio
async def test_settings_read_paths_hide_secret_and_session_values(settings):
    api, plugin, _ = settings
    event = SimpleNamespace(plain_result=lambda text: text)
    member, = [result async for result in ops.config(plugin, event)]
    _, general = await api._api_settings_get(None)
    _, qq = await api._api_qq_official_settings_get(None)
    combined = member + json.dumps([general, qq], ensure_ascii=False)
    assert "synthetic-" not in combined and "12345678" not in combined
    assert not (set(general) & {"steam_api_key", "sgdb_api_key", "itad_api_key", "qq_official_secret", "proxy_url", "notify_sessions"})
    assert qq["qq_official_secret"] == qq["qq_official_callback_url"] == "******"
    assert "steam_api_key" in general["configured_fields"]


@pytest.mark.asyncio
async def test_rejects_entire_invalid_patch_before_applying_or_saving(settings, tmp_path):
    api, plugin, path = settings
    invalid_pem = tmp_path / "synthetic-ca.pem"
    invalid_pem.write_text("not a PEM file", encoding="utf-8")
    prior = path.read_bytes(), dict(plugin.config), plugin.proxy, get_ssl_ca_file()
    for invalid in (
        {"steam_api_base": "https://"},
        {"ssl_ca_file": str(invalid_pem)},
        {"fixed_poll_interval": 1.5},
        {"notify_send_text": "probably"},
        {"notify_sessions": {"arbitrary": "not permitted"}},
    ):
        status, _ = await api._api_settings_update(request({
            "image_render_style": "classic", "enable_proxy": True, **invalid,
        }))
        assert status == 400
        assert (path.read_bytes(), dict(plugin.config), plugin.proxy, get_ssl_ca_file()) == prior


@pytest.mark.asyncio
async def test_sdk_save_failure_rolls_back_memory_and_disk(settings, monkeypatch):
    api, plugin, path = settings
    prior = path.read_bytes(), dict(plugin.config), plugin.proxy, get_ssl_ca_file()

    def fail_save(*args, **kwargs):
        raise OSError("synthetic-config-value-in-exception")

    with monkeypatch.context() as patch:
        patch.setattr(AstrBotConfig, "_write_config_snapshot", fail_save)
        status, body = await api._api_settings_update(request({
            "image_render_style": "classic", "enable_proxy": True, "fixed_poll_interval": 120,
        }))
        assert status == 500 and "synthetic-" not in str(body)
        assert not hasattr(plugin, "fixed_poll_interval")
        assert (path.read_bytes(), dict(plugin.config), plugin.proxy, get_ssl_ca_file()) == prior
        ok, _ = apply_hot_update(plugin, "image_render_style", "classic")
        assert not ok
        assert plugin.config["image_render_style"] == "glass"
        status, _ = await api._api_qq_official_settings_update(request({"qq_menu_enabled": True}))
        assert status == 500 and "qq_menu_enabled" not in plugin.config


@pytest.mark.asyncio
async def test_sdk_save_reload_and_classic_preserves_picture_preference(settings):
    api, plugin, path = settings
    status, _ = await api._api_settings_update(request({
        "notify_send_text": "false", "enable_presence_image": "开启", "steam_api_key": "******legacy",
    }))
    assert status == 200
    event = SimpleNamespace(plain_result=lambda text: text)
    switch, = [msg async for msg in ops.style(plugin, event, "经典")]
    assert "不推送" in switch
    reloaded = AstrBotConfig(str(path), default_config=dict(DEFAULTS))
    assert reloaded["image_render_style"] == "classic"
    assert reloaded["steam_api_key"] == DEFAULTS["steam_api_key"]
    assert reloaded["enable_presence_image"] is True
    assert presence_channels(reloaded) == (False, False)
    plugin.config = reloaded
    assert apply_hot_update(plugin, "image_render_style", "glass")[0]
    assert presence_channels(reloaded) == (False, True)
    assert (await api._api_settings_update(request({"clear_fields": ["steam_api_key"]})))[0] == 200
    assert AstrBotConfig(str(path), default_config=dict(DEFAULTS))["steam_api_key"] == ""


@pytest.mark.asyncio
async def test_qq_partial_patch_preserves_missing_and_masked_keys(settings):
    api, plugin, _ = settings
    assert (await api._api_qq_official_settings_update(request({"qq_menu_enabled": "yes"})))[0] == 200
    assert plugin.config["qq_official_callback_url"] == DEFAULTS["qq_official_callback_url"]
    assert (await api._api_qq_official_settings_update(request({"qq_official_secret": "******"})))[0] == 200
    assert plugin.config["qq_official_secret"] == DEFAULTS["qq_official_secret"]
    assert (await api._api_qq_official_settings_update(request({"clear_secret": True})))[0] == 200
    assert plugin.config["qq_official_secret"] == "" and plugin.config["qq_menu_enabled"] is True


def test_startup_and_cli_parse_false_and_schema_defaults(monkeypatch):
    monkeypatch.setattr("src.plugin.runtime_config.ITADClient", lambda *args, **kwargs: None)
    plugin = SimpleNamespace()
    apply_runtime_config(plugin, {
        "enable_presence_image": "false", "notify_send_text": "bad-token",
        "notify_send_image": "关闭", "image_render_style": " Classic ",
        "enable_user_online_notify": "on", "enable_proxy": "0",
    })
    assert plugin.config["image_render_style"] == "classic"
    assert presence_channels(plugin.config) == (True, False)
    assert plugin.config["enable_presence_image"] is False
    assert plugin.config["enable_user_online_notify"] is True
    assert plugin.proxy is None
    assert apply_hot_update(plugin, "enable_presence_image", "yes")[0]
    assert not apply_hot_update(plugin, "enable_presence_image", "invalid")[0]
    assert plugin.config["enable_presence_image"] is True
