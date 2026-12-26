"""No network, live tokens, chat platform, or filesystem delivery."""
import json
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from src.application.services.rank_view import RankViewService
from src.presentation.commands import ops
from src.presentation.web.admin_api import WebAdminAPI
from src.shared.utils import notify_session as routes


class Config(dict):
    def save_config(self):
        return not getattr(self, "fail", False)


def fixture(adapter="aiocqhttp"):
    p = NS(config=Config(proxy_url="http://user:PRIVATE@example.invalid",
                         qq_official_callback_url="https://example.invalid/?token=PRIVATE",
                         qq_official_secret="PRIVATE", steam_api_key="PRIVATE",
                         qq_menu_group_openids=["PRIVATE_GROUP"],
                         steam_group_mapping=["76561198000000001|12345"],
                         unknown_plugin_field="PRIVATE", fixed_poll_interval=60),
           rank_push_groups=["12345"], rank_push_all=False,
           notify_sessions={"12345": "account:GroupMessage:0_12345"},
           _rank_push_allowed=lambda *_: True, proxy=None, SSL_CA_FILE="")
    p.context = NS(send_message=AsyncMock(return_value=True),
                   get_platform_inst=lambda pid: NS(meta=lambda: NS(name=adapter)))
    api = WebAdminAPI.__new__(WebAdminAPI)
    api.plugin = p
    return api, p


def req(data=None, user="operator"):
    return NS(username=user, json=AsyncMock(return_value=data or {}))


@pytest.mark.asyncio
async def test_public_and_admin_settings_do_not_echo_credentials():
    api, p = fixture()
    value = await anext(ops.config(p, NS(plain_result=str)))
    assert "PRIVATE" not in value
    public = (await api._api_settings_get(req())).body
    assert b"PRIVATE" not in public and b"steam_group_mapping" not in public
    assert "PRIVATE" not in str(api._qq_official_settings_payload().get("qq_official_callback_url"))
    assert (await api._api_settings_mapping(req(user=""))).status_code == 401
    result = await api._api_settings_mapping(req())
    assert json.loads(result.body)["steam_group_mapping"] == p.config["steam_group_mapping"]
    assert result.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_masked_blank_and_explicit_clear_and_rollback():
    api, p = fixture()
    before = dict(p.config)
    response = await api._api_settings_update(req({"proxy_url":"******", "steam_api_key":""}))
    assert response.status_code == 200 and p.config == before
    assert (await api._api_settings_update(req({"clear_fields":["fixed_poll_interval"]}))).status_code == 400
    result = await api._api_settings_update(req({"clear_fields":["proxy_url"]}))
    assert result.status_code == 200 and not p.config["proxy_url"]
    p.config.fail = True
    before = dict(p.config)
    result = await api._api_qq_official_settings_reset(req())
    assert result.status_code == 500 and p.config == before


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["mismatch","unsubscribe","rebind","platform","sdk"])
async def test_manual_rank_rechecks_target_after_render(reason, monkeypatch):
    from src.application.services import rank_view
    api, p = fixture("qq_official" if reason == "sdk" else "aiocqhttp")
    if reason == "mismatch":
        p.notify_sessions["12345"] = "account:GroupMessage:0_98765"
    if reason == "sdk":
        monkeypatch.setitem(routes.sys.modules, "astrbot.core.config.default", NS(VERSION="4.30.5"))
        p.rank_push_groups = ["official_12345"]
        p.notify_sessions = {"official_12345":"account:GroupMessage:official_12345"}
    if reason == "platform":
        p.context.send_message.return_value = False
    async def generate(**kwargs):
        if reason == "unsubscribe":
            p.rank_push_groups.clear()
        if reason == "rebind":
            p.notify_sessions["12345"] = "other:GroupMessage:0_12345"
        return "mock-only.png"
    monkeypatch.setattr(rank_view, "os", NS(unlink=Mock()))
    monkeypatch.setattr(rank_view, "logger", Mock())
    service = RankViewService(p)
    service.render_aggregated = generate
    await service.push_daily()
    assert p.context.send_message.await_count == int(reason == "platform")
    assert "已推送" not in str(rank_view.logger.info.call_args_list)


@pytest.mark.parametrize("version", ["4.29.4", "4.30.5", None])
def test_adapter_aware_delivery_with_custom_instance(monkeypatch, version):
    monkeypatch.setitem(routes.sys.modules, "astrbot.core.config.default", NS(VERSION=version))
    api, p = fixture("qq_official")
    session = "account:GroupMessage:12345_67890"
    assert routes.extract_group_session_id(session, adapter="qq_official") == "12345_67890"
    assert routes.extract_group_session_id(session, adapter="aiocqhttp") == "67890"
    assert routes.delivery_block_reason(p, session, "12345_67890")
    assert not routes.delivery_block_reason(p, "account:GroupMessage:official12345", "official12345")


@pytest.mark.asyncio
async def test_alias_and_group_switch_reuse_persistence_and_graph_guard(tmp_path):
    from tests.unit.test_shell_import import Plugin, SID, SESSION
    from src.application.services.monitor_control import MonitorControlService
    from src.presentation.web.maintenance import graph_revision

    p = Plugin(tmp_path)
    p._load_group_switches()
    p.monitor_control = MonitorControlService(p)
    p.group_steam_ids["123"] = [SID]
    p.notify_sessions["123"] = SESSION
    p.API_KEY = "fixture"
    p.next_poll_time = {}
    p.running_groups.add("123")
    p.group_last_states = {}
    p.fetch_player_statuses_batch = AsyncMock(return_value={})
    api = WebAdminAPI(p)
    args = {"group_id": "123", "graph_revision": graph_revision(p)}
    alias = {**args, "alias": "测试 群", "previous": ""}
    assert (await api._api_group_options(req(alias, user=""))).status_code == 401
    assert (await api._api_group_options(req(alias))).status_code == 200
    assert (await api._api_group_options(req(alias))).status_code == 409
    assert p.group_aliases["123"] == "测试 群"
    result = await api._api_group_options(req({**args, "enabled":False}))
    assert result.status_code == 200
    assert "123" not in p.running_groups and p.group_steam_ids["123"] == [SID]
    p._load_group_switches()
    assert p.group_aliases["123"] == "测试 群" and not p.group_monitor_enabled["123"]
    assert (await api._api_group_options(req({**args, "enabled":True}))).status_code == 409
    args["graph_revision"] = graph_revision(p)
    result = await api._api_group_options(req({**args, "enabled":True}))
    assert result.status_code == 200 and "123" in p.running_groups
    assert p.notify_sessions["123"] == SESSION
    assert (await api._api_group_options(req({**args, "graph_revision":graph_revision(p),
                                             "previous":"测试 群", "alias":""}))).status_code == 200
    assert not p.group_aliases


@pytest.mark.asyncio
async def test_no_partial_qq_secret_disclosure_or_overwrite():
    api,p = fixture()
    p.config["qq_official_secret"] = "a-test-secret"
    old = dict(p.config)
    result = await api._api_qq_official_settings_update(req({
        "qq_official_secret":"******","qq_official_callback_url":"",
        "qq_menu_enabled":False}))
    assert result.status_code == 200
    for key in ("qq_official_secret", "qq_official_callback_url"):
        assert p.config[key] == old[key]
        assert json.loads(result.body)["settings"][key] == "******"
    result = await api._api_qq_official_settings_update(req({"clear_fields":["qq_official_callback_url"]}))
    assert result.status_code == 200 and p.config["qq_official_callback_url"] == ""


@pytest.mark.asyncio
async def test_config_route_auth_and_url_rejection(monkeypatch):
    from src.presentation.web import admin_api
    api,p = fixture()
    monkeypatch.setattr(admin_api, "request", NS(username=None))
    wrapper = admin_api.safe_api(api._api_settings_get, require_login=True)
    assert (await wrapper()).status_code == 401
    for url in ("http://user:PRIVATE@invalid:0", "https://bad url", "not-a-url"):
        result = await api._api_settings_update(req({"proxy_url":url}))
        assert result.status_code == 400 and b"PRIVATE" not in result.body
    assert "PRIVATE" in p.config["proxy_url"]


@pytest.mark.asyncio
async def test_rank_failure_and_delivery_diagnostics_are_redacted(monkeypatch):
    _,p = fixture()
    p.context.send_message.return_value=False
    service=RankViewService(p)
    assert not await service.send_rank_image(p.notify_sessions["12345"], "mock.png")
    assert p._last_delivery["result"] == "rejected"
    assert set(p._last_delivery) == {"at","result"}
    p.context.send_message.side_effect=RuntimeError("PRIVATE")
    with pytest.raises(RuntimeError):
        await service.send_rank_image(p.notify_sessions["12345"], "mock.png")
    assert p._last_delivery["result"] == "failed"
    assert "PRIVATE" not in str(p._last_delivery)


@pytest.mark.parametrize("version", ["4.24.2", "4.27.5"])
@pytest.mark.asyncio
async def test_verified_legacy_qq_keeps_openid(monkeypatch, version):
    monkeypatch.setitem(routes.sys.modules, "astrbot.core.config.default", NS(VERSION=version))
    _, plugin = fixture("qq_official")
    session = "account:GroupMessage:12345_67890"
    assert not routes.delivery_block_reason(plugin, session, "12345_67890")
    assert await routes.send_group_message(plugin, session, "test")
    plugin.context.send_message.assert_awaited_once_with(session, "test")


@pytest.mark.asyncio
async def test_qq_requires_durable_config():
    api, plugin = fixture()
    plugin.config = dict(plugin.config)
    result = await api._api_qq_official_settings_update(req({"qq_official_secret": "new-test-secret"}))
    assert result.status_code == 500
    assert plugin.config["qq_official_secret"] == "PRIVATE"
    assert (await api._api_settings_update(req({"fixed_poll_interval": 90}))).status_code == 500
    assert plugin.config["fixed_poll_interval"] == 60
    assert (await api._api_push_update(req({"rank_push_hour": 7}))).status_code == 500
    assert "rank_push_hour" not in plugin.config


@pytest.mark.parametrize(("adapter", "group"), [("aiocqhttp", "67890"), ("qq_official", "12345_67890")])
def test_import_and_web_share_target_resolution(adapter, group):
    from src.plugin.shell_import import mapping
    _, plugin = fixture(adapter)
    session = "account:GroupMessage:12345_67890"
    assert routes.parse_group_target(plugin, session) == (group, session)
    assert mapping("76561198000000001|" + session, plugin)[1:] == (group, session)
    assert routes.parse_group_target(plugin, "account:FriendMessage:67890") == ("", "")


@pytest.mark.asyncio
async def test_chat_renderer_error_does_not_echo_url(monkeypatch):
    from src.presentation.commands import rank
    monkeypatch.setattr(rank, "logger", Mock())
    _, plugin = fixture()
    plugin.rank_view = NS(render_aggregated=AsyncMock(side_effect=RuntimeError(plugin.config["proxy_url"])))
    reply = await anext(rank.render_and_send(plugin, NS(plain_result=str), "12345", 1, "昨天"))
    assert "RuntimeError" in reply
    assert "PRIVATE" not in reply + str(rank.logger.error.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("pool", ["fixture,******abcd", "******abcd，fixture", ["fixture", "******"]])
async def test_mixed_mask_and_key_cannot_replace_saved_credentials(pool):
    api, plugin = fixture()
    before = dict(plugin.config)
    result = await api._api_settings_update(req({"steam_api_key": pool, "fixed_poll_interval": 75}))
    assert result.status_code == 400
    assert plugin.config == before
    assert b"fixture" not in result.body


def test_partial_theme_schema_does_not_load_unavailable_renderers(monkeypatch):
    from src.plugin import runtime_config, web_fields
    monkeypatch.setattr(web_fields, "_policy", None)
    monkeypatch.setitem(runtime_config.SETTINGS_SCHEMA, "enable_presence_image", {})
    monkeypatch.setitem(runtime_config.SETTINGS_SCHEMA, "image_render_style", {})
    cfg = {"enable_presence_image": True, "image_render_style": "glass"}
    assert web_fields.renderer_options(NS(config=cfg)) == {}
    assert web_fields.presence_options(cfg) == (True, False)
    assert "image_render_style" not in web_fields.web_settings_payload(cfg)


@pytest.mark.asyncio
async def test_qq_clear_controls_are_explicit_and_do_not_erase_other_fields():
    api, plugin = fixture()
    plugin.config["qq_official_secret"] = "fixture-only"
    result = await api._api_qq_official_settings_update(req({
        "qq_menu_enabled": "yes", "qq_official_secret": "******old", "clear_callback": True,
    }))
    assert result.status_code == 200
    assert plugin.config["qq_official_secret"] == "fixture-only"
    assert not plugin.config["qq_official_callback_url"]
    before = dict(plugin.config)
    for patch in ({"clear_secret": "invalid"}, {"clear_secret": True, "qq_official_secret": "other-value"},
                  {"clear_secret": False, "unknown": True}):
        assert (await api._api_qq_official_settings_update(req(patch))).status_code == 400
        assert plugin.config == before
    assert (await api._api_qq_official_settings_update(req({"clear_secret": True}))).status_code == 200
    assert plugin.config["qq_official_secret"] == ""
    assert plugin.config["qq_menu_enabled"] is True
