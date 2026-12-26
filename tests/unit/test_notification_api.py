"""隔离测试 Plugin Pages 注册的通知偏好接口，不启动 Dashboard 或机器人。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlencode

import pytest

from src.infrastructure.persistence.monitor_write import NOTIFICATION_OVERRIDES_FILE
from src.presentation.web import admin_api
from tests.unit.test_monitor_backup_api import request_route
from tests.unit.test_notification_overrides import OTHER, PUSH, SID, Plugin


PATH = f"/{admin_api.PLUGIN_NAME}/groups/notifications"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def page(tmp_path, monkeypatch):
    log = Mock()
    monkeypatch.setattr(admin_api, "logger", log)

    def load():
        plugin = Plugin(tmp_path)
        plugin.config = {"steam_api_key": "private-key", "notify_quiet_hours": "23,8"}
        plugin.group_achievement_enabled[PUSH] = False
        context = SimpleNamespace(register_web_api=Mock())
        api = admin_api.WebAdminAPI(plugin)
        api.register_routes(context)
        routes = [c.args for c in context.register_web_api.call_args_list if c.args[0] == PATH]
        assert sorted(r[2] for r in routes) == [["GET"], ["POST"]]
        handlers = {r[2][0]: r[1] for r in routes}

        async def dispatch(method="GET", body=b"{}", *, gid=PUSH, username="private-admin", expected=200):
            query = {"username": "admin"}
            if method == "GET" and gid is not None:
                query["group_id"] = gid
            response = await request_route(
                handlers[method], method, PATH, username=username, body=body,
                query_string=urlencode(query).encode(),
            )
            assert response.status_code == expected
            assert response.headers["cache-control"] == "no-store"
            data = json.loads(response.body)
            output = json.dumps(data) + repr(log.mock_calls)
            for hidden in ("private", "GroupMessage", "steam_api_key", tmp_path.name):
                assert hidden not in output
            return data

        return SimpleNamespace(plugin=plugin, api=api, send=dispatch, reload=load)

    return load()


def draft(view, settings):
    return {"group_id": view["group_id"], "revision": view["revision"], "settings": settings}


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_requires_bound_dashboard_identity_before_reading_or_writing(page, method, tmp_path):
    with patch.object(page.api, "_notification_view") as read:
        for username in (None, False, "", "  "):
            await page.send(method, {"username": "admin"}, username=username, expected=401)
        read.assert_not_called()
    assert not list(tmp_path.iterdir())


async def test_defaults_scope_and_invalid_group(page, tmp_path):
    view = await page.send()
    assert view["players"] == [SID] and view["group_id"] == PUSH
    assert not view["rank_subscribed"] and not view["readonly"] and view["settings"] == {}
    assert view["defaults"]["notify_quiet_hours"] == "23,8"
    assert not view["defaults"]["types"]["achievement"]
    assert (await page.send(gid="111"))["defaults"]["types"]["achievement"]
    assert (await page.send(gid="222"))["players"] == [OTHER]
    rank = await page.send(gid="333")
    assert rank["rank_subscribed"] and rank["players"] == []
    for gid in (None, "", "default", " 111", "1" * 129):
        await page.send(gid=gid, expected=400)
    await page.send(gid="999", expected=404)
    assert not list(tmp_path.iterdir())


async def test_save_reload_reset_and_cross_group_isolation(page):
    view = await page.send()
    primary = await page.send(gid="111")
    prefs = {"notify_quiet_hours": [22, 7], "types": {"end": False},
             "players": {SID: {"types": {"end": True}, "notify_quiet_hours": "0,0"}}}
    saved = await page.send("POST", draft(view, prefs))
    assert saved["ok"] and saved["changed"] and saved["revision"] != view["revision"]
    assert saved["settings"] == dict(prefs, notify_quiet_hours="22,7")
    assert await page.send(gid="111") == primary
    fresh = page.reload()
    assert fresh.plugin.policy().enabled and fresh.plugin.policy().quiet_hours is None
    assert not fresh.plugin.policy(sid=None).enabled
    assert {**await fresh.send(), "ok": True, "changed": True} == saved
    with patch("os.replace") as replace:
        assert not (await fresh.send("POST", draft(saved, prefs)))["changed"]
        replace.assert_not_called()
    reset = await fresh.send("POST", draft(saved, {}))
    assert reset["ok"] and reset["settings"] == {}
    assert await fresh.reload().send() == view


async def test_reject_invalid_or_foreign_fields_without_mutation(page, tmp_path):
    view = await page.send()
    body = draft(view, {})
    for bad in (b"invalid", b"[]", {}, dict(body, username="admin"), dict(body, settings=None),
                dict(body, revision=False), dict(body, group_id=111), dict(body, token="private")):
        await page.send("POST", bad, expected=400)
    for bad in ({"types": {"owned": 1}}, {"players": []}, {"notify_quiet_hours": "23,24"},
                {"players": {OTHER: {"types": {"end": True}}}},
                {"players": {SID: {"types": {"rank": True}}}}, {"steam_api_key": "private"}):
        await page.send("POST", draft(view, bad), expected=400)
    await page.send("POST", dict(body, group_id="111"), expected=409)
    assert await page.send() == view and not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", ["preferences", "membership", "defaults", "removed", "subscription"])
async def test_stale_draft_rejected_without_replacing_newer_state(page, change):
    view = await page.send()
    p = page.plugin
    if change == "preferences":
        await page.send("POST", draft(view, {"types": {"online": True}}), username="second")
    elif change == "membership":
        p.push_groups[OTHER] = [PUSH]
    elif change == "defaults":
        p.config["notify_quiet_hours"] = "20,6"
    elif change == "removed":
        p.push_groups.clear()
    else:
        p.rank_push_groups.append(PUSH)
    with patch.object(page.api.admin, "set_notification_overrides") as save:
        await page.send("POST", draft(view, {}), expected=409)
        save.assert_not_called()
    if change == "preferences":
        assert (await page.reload().send())["settings"] == {"types": {"online": True}}


async def test_hidden_players_are_not_disclosed_or_cleared(page):
    p = page.plugin
    p.push_groups[OTHER] = [PUSH]
    hidden = {"types": {"offline": True}}
    prefs = {"types": {"online": True}, "players": {OTHER: hidden}}
    await page.send("POST", draft(await page.send(), prefs))
    del p.push_groups[OTHER]
    view = await page.send()
    assert OTHER not in json.dumps(view)
    result = await page.send("POST", draft(view, {}))
    assert result["settings"] == {} and OTHER not in json.dumps(result)
    assert page.reload().plugin.notification_overrides[PUSH] == {"players": {OTHER: hidden}}


async def test_write_failure_rolls_back_and_does_not_retry(page, tmp_path):
    saved = await page.send("POST", draft(await page.send(), {"types": {"end": False}}))
    path = tmp_path / NOTIFICATION_OVERRIDES_FILE
    original = path.read_bytes()
    with patch("os.replace", side_effect=PermissionError("private")) as replace:
        error = await page.send("POST", draft(saved, {}), expected=500)
        replace.assert_called_once()
    assert "权限" in error["message"] and path.read_bytes() == original
    assert (await page.send())["revision"] == saved["revision"]
    assert (await page.reload().send())["revision"] == saved["revision"]


async def test_readonly_file_and_unexpected_exception_are_protected(page, tmp_path):
    path = tmp_path / NOTIFICATION_OVERRIDES_FILE
    path.write_bytes(b"private")
    fresh = page.reload()
    view = await fresh.send()
    assert view["readonly"]
    await fresh.send("POST", draft(view, {"types": {"start": False}}), expected=409)
    assert path.read_bytes() == b"private"
    with patch.object(page.api.admin, "set_notification_overrides", side_effect=RuntimeError("private")):
        error = await page.send("POST", draft(await page.send(), {}), expected=500)
    assert "核实" in error["message"]
