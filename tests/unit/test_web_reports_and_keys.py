"""WebUI regression fixtures: no network or live player data."""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from src.presentation.web.admin_api import WebAdminAPI
from src.presentation.web.statistics import build_heatmap_data, build_report_window

SID = "76561198000000001"


@pytest.mark.asyncio
@pytest.mark.parametrize("session_day", [None, 0, 1])
async def test_daily_and_timed_records_count_once_per_player_day(tmp_path, session_day):
    now = datetime.now()
    start, _ = build_report_window(now, 7, 0)
    dates = [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(2)]
    records = {day: {SID: {"42": {"name": "Game", "minutes": mins}}}
               for day, mins in zip(dates, [30, 60])}
    sessions = []
    if session_day is not None:
        t = (start + timedelta(days=session_day, hours=5)).timestamp()
        minutes = [30, 60][session_day]
        sessions.append(dict(date=dates[session_day], gameid="42", game_name="Game",
                             duration_min=minutes, start_time=t, end_time=t+60*minutes))
    p = NS(data_dir=tmp_path, group_steam_ids={"123": [SID]}, push_groups={},
           group_last_states={}, play_records=records, session_records={SID: sessions})
    api = NS(plugin=p)
    req = NS(query={"days": "7", "period": "7"}, match_info={"steamid": SID})
    response = await WebAdminAPI._api_gantt_data(api, req)
    bars = json.loads(response.body)["players"][0]["sessions"]
    assert sum(row["duration_min"] for row in bars) == 90
    assert sum(row.get("estimated", False) for row in bars) == 2-len(sessions)
    response = await WebAdminAPI._api_heatmap_player(api, req)
    personal = json.loads(response.body)
    team = build_heatmap_data(p, 7, now)
    assert len(personal["heatmap_daily"]) == 7
    assert personal["heatmap_daily"] == team["heatmap_data"]
    assert personal["total_minutes"] == personal["top_games"][0]["minutes"] == 90
    assert personal["days_played"] == 2
    assert len(personal["heatmap_hourly"]) == len(sessions)
    info = await WebAdminAPI._api_player_info(api, req)
    assert json.loads(info.body)["total_minutes"] == 90


def test_masked_key_slots_are_versioned_and_preserve_unedited_keys():
    from src.presentation.web.admin_api import apply_key_edits
    plugin = NS(config={"steam_api_key": "first,second,third"},
                steam_api_keys=["first", "second", "third"], _status_key_revision="v1")
    request = {"revision": "v1", "slots": {"2": None, "1": "new"}, "add": "extra"}
    assert apply_key_edits(plugin, {"key_edits": request, "retry_times": 1}) == {
        "steam_api_key": ["new", "third", "extra"], "retry_times": 1}
    for patch in ({"revision": "old"}, {"slots": {"0": None}}, {"add": "third"},
                  {"slots": {"2": "two,three"}}, {"slots": {"1": "******"}},
                  {"slots": {"1": None, "2": None, "3": None}, "add": ""}):
        with pytest.raises(ValueError):
            apply_key_edits(plugin, {"key_edits": {**request, **patch}})
    assert plugin.steam_api_keys == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_key_slot_write_reuses_runtime_and_rejects_stale_revision():
    from unittest.mock import AsyncMock, Mock
    from src.plugin.runtime_config import sync_keys

    class Config(dict):
        save_config = Mock()

    api = WebAdminAPI.__new__(WebAdminAPI)
    p = api.plugin = NS(config=Config(steam_api_key="first,second"), proxy=None, SSL_CA_FILE="")
    sync_keys(p)
    original = p._status_keys[1]
    request = NS(json=AsyncMock(return_value={"key_edits": {
        "revision": p._status_key_revision, "slots": {"1": None}, "add": "new"}}))
    result = await api._api_settings_update(request)
    assert json.loads(result.body)["ok"]
    assert p.steam_api_keys == ["second", "new"] and p._status_keys[0] is original
    assert p.config["steam_api_key"] == "second,new"
    stale = await api._api_settings_update(request)
    assert stale.status_code == 400 and json.loads(stale.body)["status"] == "error"
    p.config.save_config.assert_called_once()
    masked = await api._api_settings_get(None)
    # main 的严格脱敏边界：GET 不回传 write-only 键值（连掩码都不回填），只用 configured_fields 标明状态。
    payload = json.loads(masked.body)
    assert "steam_api_key" not in payload
    assert "steam_api_key" in payload["configured_fields"]
    for response in [result, stale, masked]:
        assert b"second" not in response.body


@pytest.mark.asyncio
async def test_same_name_players_and_report_boundary(tmp_path):
    from src.presentation.web.statistics import build_dashboard_stats
    other = "76561198000000002"
    now = datetime(2026, 1, 2, 3, 59)
    start, end = build_report_window(now, 1, 0)
    assert start == datetime(2026, 1, 1, 4) and end == datetime(2026, 1, 2, 4)
    day = build_report_window(datetime.now(), 1, 0)[0].date().isoformat()
    states = {SID: {"name": "same", "personastate": 1}, other: {"name": "same"}}
    p = NS(data_dir=tmp_path, group_steam_ids={"123": list(states)}, push_groups={},
           group_last_states={"123": states}, session_records={},
           play_records={day: {sid: {"42": {"minutes": 25, "name": "X"}} for sid in states}})
    stats = build_dashboard_stats(p, day, "")
    assert stats["online_players"] == 1 and stats["today_active_players"] == 2
    bars = await WebAdminAPI._api_gantt_data(NS(plugin=p), NS(query={}))
    assert len(json.loads(bars.body)["game_details"]["42"]["players"]) == 2
