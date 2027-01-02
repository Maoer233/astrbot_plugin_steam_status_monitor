"""Live settings use AstrBot's shared config object, never a second plugin store."""
import json
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services.polling_tracking import PollingTrackingMixin
from src.application.services.rank_view import RankViewService
from src.plugin import runtime_config
from src.presentation.web.admin_api import WebAdminAPI


def request(**values):
    return NS(username="dashboard", json=AsyncMock(return_value=values), query=values)


async def get(api, method="_api_settings_get", **params):
    result = await getattr(api, method)(request(**params))
    assert result.status_code == 200
    return json.loads(result.body)


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    pytest.importorskip("astrbot")
    from astrbot.core.config.astrbot_config import AstrBotConfig
    host = pytest.importorskip("astrbot.dashboard.services.config_service", exc_type=ModuleNotFoundError)

    for name in ("configure_tls", "ITADClient", "register_sensitive_values", "ensure_socks_support"):
        monkeypatch.setattr(runtime_config, name, Mock())
    path = tmp_path / "config.json"
    metadata = NS(name="test", i18n={})
    monkeypatch.setattr(host, "star_registry", [metadata])
    plugin = NS(context=NS(get_config=lambda _: {"admins_id": [12345]}),
                rank_push_groups=["123"], rank_push_all=False)

    def reload_config(name):
        assert name == metadata.name
        metadata.config = AstrBotConfig(str(path), schema=runtime_config.SETTINGS_SCHEMA)
        runtime_config.apply_runtime_config(plugin, metadata.config)
        return True, ""

    reload_config("test")
    manager = NS(reload=AsyncMock(side_effect=reload_config))
    display = host.ConfigDisplayService.__new__(host.ConfigDisplayService)
    writer = host.ConfigFileService(NS(plugin_manager=manager))
    return WebAdminAPI(plugin, admin_service=NS()), display, writer, path


@pytest.mark.asyncio
async def test_host_and_webui_round_trip_and_stale_form(dashboard):
    api, display, writer, path = dashboard
    before = await get(api)
    push = await get(api, "_api_push_settings")
    config = dict(display.get_plugin_config("test")["config"])
    config.update(rank_push_enabled=False, rank_push_hour=0, rank_push_minute=7,
                  fixed_poll_interval=120, poll_alert_session="bot:FriendMessage:12345",
                  qq_menu_panel_id="panel-test")
    await writer.save_plugin_configs(config, "test")
    current = await get(api)
    assert current["config_revision"] != before["config_revision"]
    assert current["fixed_poll_interval"] == 120
    assert current["config_revision"] == (await get(api, "_api_settings_revision", scope="settings"))["config_revision"]
    assert "poll_alert_session" in current["configured_fields"]
    assert "FriendMessage" not in json.dumps(current)
    for values in (current, await get(api, "_api_push_settings")):
        assert values["rank_push_enabled"] is False
        assert (values["rank_push_hour"], values["rank_push_minute"]) == (0, 7)
    saved = path.read_bytes()
    for write, stale in [(api._api_settings_update, before), (api._api_push_update, push)]:
        response = await write(request(config_revision=stale["config_revision"], rank_push_hour=12))
        assert response.status_code == 409
        assert path.read_bytes() == saved
    response = await api._api_settings_update(request(config_revision=current["config_revision"],
                                                      rank_push_enabled=True, rank_push_minute=59))
    assert response.status_code == 200
    push = await get(api, "_api_push_settings")
    assert push["rank_push_enabled"] and push["rank_push_minute"] == 59
    response = await api._api_push_update(request(config_revision=push["config_revision"],
                                                  rank_push_hour=23, rank_push_enabled=False))
    assert response.status_code == 200
    for values in (display.get_plugin_config("test")["config"],
                   json.loads(path.read_text(encoding="utf-8-sig")), await get(api)):
        assert values["rank_push_enabled"] is False
        assert (values["rank_push_hour"], values["rank_push_minute"]) == (23, 59)
    assert api.plugin.rank_push_groups == ["123"]


@pytest.mark.asyncio
async def test_private_target_validation_is_atomic_and_does_not_change_other_scopes(dashboard):
    api, _, _, path = dashboard
    old = await get(api)
    push = await get(api, "_api_push_settings")
    saved = path.read_bytes()
    for invalid in ("bot:GroupMessage:12345", "bot:FriendMessage:10000"):
        response = await api._api_settings_update(request(poll_alert_session=invalid, rank_push_hour=1))
        assert response.status_code == 400
        assert path.read_bytes() == saved
    target = "bot:FriendMessage:12345"
    assert (await api._api_settings_update(request(poll_alert_session=target))).status_code == 200
    assert api.plugin.config["poll_alert_session"] == target
    current = await get(api)
    assert target not in json.dumps(current)
    assert current["config_revision"] != old["config_revision"]
    assert push["config_revision"] == (await get(api, "_api_push_settings"))["config_revision"]
    assert (await api._api_settings_update(request(poll_alert_session=""))).status_code == 200
    assert api.plugin.config["poll_alert_session"] == target
    assert (await api._api_settings_update(request(clear_fields=["poll_alert_session"]))).status_code == 200
    assert api.plugin.config["poll_alert_session"] == ""


def test_paused_rank_does_not_consume_date_or_subscriptions():
    plugin = NS(config={"rank_push_enabled": False}, ranking_service=Mock(),
                rank_push_groups=["123"], _last_rank_push_date="previous")
    PollingTrackingMixin._schedule_daily_rank(plugin, datetime(2026, 1, 2, 8, 30))
    plugin.ranking_service.day_key.assert_not_called()
    assert plugin._last_rank_push_date == "previous"
    assert plugin.rank_push_groups == ["123"]


@pytest.mark.asyncio
async def test_separate_editors_preserve_managed_fields_and_check_revision(dashboard):
    api, display, writer, path = dashboard
    before = await get(api, "_api_qq_official_settings_get")
    old_mapping = await get(api, "_api_settings_mapping")
    native = dict(display.get_plugin_config("test")["config"])
    native.update(qq_menu_panel_id="managed-id", qq_official_secret="private-fixture-value",
                  steam_group_mapping=["76561198000000001|123"])
    await writer.save_plugin_configs(native, "test")
    current = await get(api, "_api_qq_official_settings_get")
    assert current["qq_menu_panel_id"] == "managed-id"
    assert "private-fixture-value" not in json.dumps(current)
    assert {key for key in native if key.startswith("qq_")} <= current.keys()
    assert (await get(api, "_api_settings_mapping"))["steam_group_mapping"] == native["steam_group_mapping"]
    saved = path.read_bytes()
    stale = request(config_revision=before["config_revision"])
    assert (await api._api_qq_official_settings_reset(stale)).status_code == 409
    response = await api._api_settings_update(request(config_revision=old_mapping["config_revision"],
                                                      steam_group_mapping=[]))
    assert response.status_code == 409
    assert path.read_bytes() == saved
    update = request(config_revision=current["config_revision"], qq_official_appid="10001")
    assert (await api._api_qq_official_settings_update(update)).status_code == 200
    assert api.plugin.config["qq_menu_panel_id"] == "managed-id"
    assert api.plugin.config["qq_official_secret"] == native["qq_official_secret"]
    assert display.get_plugin_config("test")["config"]["qq_official_appid"] == "10001"


def test_rank_subscription_reports_paused_without_blocking_manual_test():
    plugin = NS(config={"rank_push_enabled": False}, rank_push_groups=[], rank_push_all=False,
                _save_rank_push_groups=Mock(return_value=True))
    view = RankViewService(plugin)
    assert "已暂停" in view.configure_push("", "123").message
    assert "已暂停" in view.configure_push("list").message
    assert view.configure_push("test", "123").should_push
    plugin.config["rank_push_enabled"] = True
    assert "已暂停" not in view.configure_push("list").message
    assert plugin.rank_push_groups == ["123"]
