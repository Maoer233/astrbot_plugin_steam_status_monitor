"""Exercise all push-time writers against one isolated, reloadable config."""

import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from src.plugin import runtime_config
from src.presentation.commands import ops
from src.presentation.web.admin_api import WebAdminAPI


HOUR, MINUTE = "rank_push_hour", "rank_push_minute"
WEB_WRITERS = ("_api_push_update", "_api_settings_update")


class FileConfig(dict):
    def __init__(self, path):
        self.path = path
        self.saves = 0
        super().__init__(self.read())

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def save_config(self):
        self.path.write_text(json.dumps(self), encoding="utf-8")
        self.saves += 1


def load(path):
    plugin = NS()
    runtime_config.apply_runtime_config(plugin, FileConfig(path))
    return plugin


@pytest.fixture
def api(tmp_path, monkeypatch):
    for name in ("configure_tls", "ITADClient", "register_sensitive_values", "ensure_socks_support"):
        monkeypatch.setattr(runtime_config, name, Mock())
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        HOUR: 8, MINUTE: 30, "fixed_poll_interval": 120,
        "smart_poll_intervals": "1,3,5,10,20,30", "notify_quiet_hours": "0,0",
    }), encoding="utf-8")
    return WebAdminAPI(load(path), admin_service=NS())


def snapshot(plugin):
    config = plugin.config
    return {
        "runtime": (plugin.rank_push_hour, plugin.rank_push_minute, plugin.fixed_poll_interval),
        "config": dict(config),
        "disk": config.read(),
        "saves": config.saves,
    }


async def post(api, writer, payload):
    return await getattr(api, writer)(NS(json=AsyncMock(return_value=payload)))


async def assert_consistent(api, hour, minute, interval=120):
    plugin = api.plugin
    reloaded = load(plugin.config.path)
    push = json.loads((await api._api_push_settings(NS())).body)
    settings = json.loads((await api._api_settings_get(NS())).body)
    for values in (plugin.config, plugin.config.read(), push, settings, reloaded.config):
        assert (values[HOUR], values[MINUTE]) == (hour, minute)
        assert type(values[HOUR]) is int and type(values[MINUTE]) is int
    for instance in (plugin, reloaded):
        assert (instance.rank_push_hour, instance.rank_push_minute) == (hour, minute)
        assert instance.fixed_poll_interval == instance.config["fixed_poll_interval"] == interval


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", WEB_WRITERS)
@pytest.mark.parametrize(("hour", "minute"), [
    (25, 60), (24, 0), (23, 60), (-1, 30), (8, -1), (True, 0), (8, 12.5),
])
async def test_web_rejects_invalid_time_without_partial_save(api, writer, hour, minute):
    before = snapshot(api.plugin)
    payload = {HOUR: hour, MINUTE: minute}
    if writer == "_api_settings_update":
        payload["fixed_poll_interval"] = 600
    response = await post(api, writer, payload)
    assert (response.status_code, snapshot(api.plugin)) == (400, before)


@pytest.mark.parametrize(("key", "value"), [
    (HOUR, "25"), (HOUR, "24"), (HOUR, "-1"), (MINUTE, "60"), (MINUTE, "-1"),
    (MINUTE, "12.5"),
])
def test_set_rejects_invalid_time_without_saving(api, key, value):
    before = snapshot(api.plugin)
    ok, message = runtime_config.apply_hot_update(api.plugin, key, value)
    assert (ok, snapshot(api.plugin)) == (False, before)
    assert message


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", WEB_WRITERS)
@pytest.mark.parametrize(("hour", "minute"), [(0, 0), (23, 59)])
async def test_web_accepts_boundaries_and_reloads(api, writer, hour, minute):
    response = await post(api, writer, {HOUR: hour, MINUTE: minute})
    assert response.status_code == 200
    assert api.plugin.config.saves == 1
    await assert_consistent(api, hour, minute)


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value", "expected"), [
    (HOUR, "0", (0, 30)), (MINUTE, "59", (8, 59)),
])
async def test_set_updates_poller_and_both_web_views_immediately(api, key, value, expected):
    event = NS(plain_result=lambda message: message)
    assert [reply async for reply in ops.set_config(api.plugin, event, key, value)]
    assert api.plugin.config.saves == 1
    await assert_consistent(api, *expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(("key", "value", "patch"), [
    (HOUR, "21", {MINUTE: 45}), (MINUTE, "45", {HOUR: 21}),
])
async def test_partial_push_update_keeps_previous_command_and_settings(api, key, value, patch):
    ok, _ = runtime_config.apply_hot_update(api.plugin, key, value)
    assert ok and api.plugin.config.read()[key] == int(value)
    settings = await post(api, "_api_settings_update", {"fixed_poll_interval": 600})
    assert settings.status_code == 200
    push = await post(api, "_api_push_update", patch)
    assert push.status_code == 200
    await assert_consistent(api, 21, 45, interval=600)


@pytest.mark.asyncio
async def test_unrelated_writes_preserve_daily_push_time(api):
    push = await post(api, "_api_push_update", {HOUR: 22, MINUTE: 15})
    assert push.status_code == 200
    settings = await post(api, "_api_settings_update", {"fixed_poll_interval": 600})
    assert settings.status_code == 200
    ok, _ = runtime_config.apply_hot_update(api.plugin, "fixed_poll_interval", "300")
    assert ok
    await assert_consistent(api, 22, 15, interval=300)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", [*WEB_WRITERS, "command"])
@pytest.mark.parametrize("failure", ["exception", "false"])
async def test_failed_save_keeps_previous_schedule(api, writer, failure):
    plugin = api.plugin
    before = snapshot(plugin)
    save = Mock(side_effect=OSError("disk full")) if failure == "exception" else Mock(return_value=False)
    plugin.config.save_config = save
    if writer == "command":
        ok, message = runtime_config.apply_hot_update(plugin, HOUR, "17")
        assert not ok and "保存失败" in message
    else:
        payload = {HOUR: 17, MINUTE: 50}
        if writer == "_api_settings_update":
            payload["fixed_poll_interval"] = 600
        response = await post(api, writer, payload)
        assert response.status_code == 500
    save.assert_called_once_with()
    assert snapshot(plugin) == before
    await assert_consistent(api, 8, 30)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", WEB_WRITERS)
async def test_partial_time_patch_uses_saved_sibling_not_stale_runtime(api, writer):
    api.plugin.rank_push_minute = 55
    response = await post(api, writer, {HOUR: 0})
    assert response.status_code == 200
    await assert_consistent(api, 0, 30)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [None, [], {}, {HOUR: 8, "fixed_poll_interval": 99}])
async def test_daily_push_rejects_malformed_or_unrelated_payloads(api, payload):
    before = snapshot(api.plugin)
    response = await post(api, "_api_push_update", payload)
    assert response.status_code == 400
    assert snapshot(api.plugin) == before


@pytest.mark.parametrize("value", [False, 10.5, "1.5", ""])
def test_command_does_not_coerce_non_integer_time(api, value):
    before = snapshot(api.plugin)
    ok, _ = runtime_config.apply_hot_update(api.plugin, HOUR, value)
    assert not ok
    assert snapshot(api.plugin) == before
