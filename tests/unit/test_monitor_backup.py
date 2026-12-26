"""Pure v1 codec checks. No plugin, files, live directory or clock required."""

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.application.services import monitor_backup as backup


A, B, OTHER = "76561198000000001", "76561198000000002", "76561198000000003"
OPEN = "open_group_ABC-123"
STAMP = "2026-01-02T03:04:05Z"
PRIVATE = "private-fixture-only"


@pytest.fixture
def plugin():
    return SimpleNamespace(
        monitor_state=SimpleNamespace(
            group_steam_ids={"123": [B, A], "456": []}, playing_sessions={A: PRIVATE},
        ),
        push_groups={A: [OPEN, "456"], B: [OPEN]},
        notify_sessions={"123": "bot:GroupMessage:42_123", OPEN: "qq:GroupMessage:" + OPEN,
                         "999": PRIVATE},
        group_monitor_enabled={"123": False, "999": True},
        group_achievement_enabled={OPEN: True, "456": False, "999": False},
        _bind_data={
            "account_01": {"sid": A, "nickname": "中文备注", "token": PRIVATE},
            "__remark:" + B: {"sid": B, "nickname": "乙"},
            "unrelated": {"sid": OTHER, "nickname": PRIVATE},
        },
        max_group_size=2, config={"steam_api_key": PRIVATE}, API_KEY=PRIVATE,
        _presence_online_since={A: PRIVATE}, achievement_snapshots={B: PRIVATE},
    )


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def signed(payload, **changes):
    """Build an independent checksum, including for deliberately invalid payloads."""
    body = {"format": "steam-monitor-relations", "version": 1, "created_at": STAMP,
            "payload": payload, **changes}
    return canonical({**body, "sha256": hashlib.sha256(canonical(body)).hexdigest()})


def decode(raw):
    return backup.decode_backup(raw, max_group_size=2)


def test_projection_and_canonical_round_trip(plugin):
    before = deepcopy(plugin)
    payload = backup.project_monitor_payload(plugin)
    assert payload == {
        "groups": {"123": [B, A], "456": []},
        "routes": {A: [OPEN, "456"], B: [OPEN]},
        "sessions": {"123": "bot:GroupMessage:42_123", OPEN: "qq:GroupMessage:" + OPEN},
        "switches": {"monitor": {"123": False}, "achievement": {OPEN: True, "456": False}},
        "bindings": {"account_01": {"sid": A, "nickname": "中文备注"},
                     "__remark:" + B: {"sid": B, "nickname": "乙"}},
    }
    raw = backup.encode_backup(payload, created_at=STAMP, max_group_size=2)
    assert raw == signed(payload)
    assert PRIVATE.encode() not in raw and "中文备注".encode() in raw
    assert decode(raw) == json.loads(raw)
    assert backup.encode_backup(decode(raw)["payload"], created_at=STAMP, max_group_size=2) == raw
    payload["groups"]["123"].clear()
    payload["routes"][A].reverse()
    payload["sessions"].clear()
    payload["switches"]["monitor"]["123"] = True
    payload["bindings"]["account_01"]["nickname"] = "changed"
    assert plugin == before


def test_baseline_ignores_time_and_map_order_but_not_array_order(plugin):
    data = backup.project_monitor_payload(plugin)
    expected = hashlib.sha256(canonical(data)).hexdigest()
    data["groups"] = dict(reversed(list(data["groups"].items())))
    later = decode(signed(data, created_at="2026-01-02T03:04:06Z"))
    assert later["sha256"] != decode(signed(data))["sha256"]
    assert backup.payload_digest(later["payload"], max_group_size=2) == expected
    data["routes"][A].reverse()
    assert backup.payload_digest(data, max_group_size=2) != expected


def test_empty_snapshot_does_not_capture_unrelated_records(plugin):
    plugin.monitor_state.group_steam_ids.clear()
    plugin.push_groups.clear()
    payload = backup.project_monitor_payload(plugin)
    assert decode(signed(payload))["payload"] == {
        "groups": {}, "routes": {}, "sessions": {}, "bindings": {},
        "switches": {"monitor": {}, "achievement": {}},
    }


def test_projection_rejects_partial_or_pending_state(plugin):
    plugin._monitor_batch = object()
    with pytest.raises(backup.MonitorBackupError):
        backup.project_monitor_payload(plugin)
    del plugin._monitor_batch
    plugin.monitor_state.group_steam_ids["123"].append(A)
    with pytest.raises(backup.MonitorBackupError):
        backup.project_monitor_payload(plugin)
    plugin.monitor_state.group_steam_ids["123"].pop()
    del plugin._bind_data
    with pytest.raises(backup.MonitorBackupError):
        backup.project_monitor_payload(plugin)


@pytest.mark.parametrize("change", [
    {"version": True}, {"version": 2}, {"version": 1.0}, {"version": "1"},
    {"format": "other"}, {"created_at": "2026-02-30T12:00:00Z"},
    {"created_at": "2026-01-01T12:00:00+00:00"}, {"created_at": "2026-01-01T12:00:00.1Z"},
    {"config": PRIVATE},
])
def test_invalid_envelope_even_with_correct_digest(plugin, change):
    with pytest.raises(backup.MonitorBackupError) as err:
        decode(signed(backup.project_monitor_payload(plugin), **change))
    assert PRIVATE not in str(err.value)


@pytest.mark.parametrize("path,value", [
    (("groups",), {"123": [A, A]}),
    (("groups", "456"), [A]),
    (("groups", "123"), [A, B, OTHER]),
    (("groups", "123"), [A, int(B)]),
    (("groups", "456"), ["１" * 17]),
    (("groups", "456"), "not-a-list"),
    (("groups", " 456"), []),
    (("groups", "../x"), []),
    (("routes", OTHER), ["456"]),
    (("routes", OTHER), []),
    (("routes", A), [OPEN, OPEN]),
    (("routes", A), ["123"]),
    (("routes", A), [456]),
    (("routes", A), ["default"]),
    (("sessions", "123"), "bot:GroupMessage:0_456"),
    (("sessions", "123"), ":GroupMessage:0_123"),
    (("sessions", "123"), "bot:FriendMessage:0_123"),
    (("sessions", "999"), "bot:GroupMessage:0_999"),
    (("switches", "monitor", "123"), 1),
    (("switches", "achievement", "999"), True),
    (("switches", "extra"), {}),
    (("bindings", "account_01", "sid"), OTHER),
    (("bindings", "__remark:" + B, "sid"), A),
    (("bindings", "account_01", "nickname"), None),
    (("bindings", "account_01", "token"), PRIVATE),
    (("bindings", ""), {"sid": B, "nickname": "*"}),
    (("config",), {"key": PRIVATE}),
])
def test_reject_invalid_relations_on_export_and_import(plugin, path, value):
    payload = backup.project_monitor_payload(plugin)
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(backup.MonitorBackupError):
        backup.encode_backup(payload, created_at=STAMP, max_group_size=2)
    with pytest.raises(backup.MonitorBackupError) as err:
        decode(signed(payload))
    assert PRIVATE not in str(err.value)


def test_required_fields_and_current_capacity(plugin):
    payload = backup.project_monitor_payload(plugin)
    for key in payload:
        with pytest.raises(backup.MonitorBackupError):
            decode(signed({k: v for k, v in payload.items() if k != key}))
    raw = signed(payload)
    for limit in (1, True, 0, None):
        with pytest.raises(backup.MonitorBackupError):
            backup.decode_backup(raw, max_group_size=limit)


def test_integrity_covers_time_payload_and_digest(plugin):
    body = json.loads(signed(backup.project_monitor_payload(plugin)))
    for change in ({"created_at": "2026-01-03T03:04:05Z"}, {"sha256": "0" * 64},
                   {"sha256": body["sha256"].upper()}, {"sha256": None}):
        with pytest.raises(backup.MonitorBackupError, match="完整性"):
            decode(canonical({**body, **change}))
    body["payload"]["switches"]["monitor"]["123"] = True
    with pytest.raises(backup.MonitorBackupError, match="完整性"):
        decode(canonical(body))


def test_ambiguous_json_and_bad_encoding(plugin):
    raw = signed(backup.project_monitor_payload(plugin))
    duplicate = raw.replace(b'"monitor":{', b'"monitor":{},"monitor":{', 1)
    with pytest.raises(backup.MonitorBackupError, match="重复"):
        decode(duplicate)
    for bad in (b"\xff", b"\xef\xbb\xbf" + raw, raw[:-1], raw + raw, b"[]", b"[" * 2000,
                raw.replace(b'"version":1', b'"version":NaN'),
                raw.replace(b'"version":1', b'"version":Infinity'),
                raw.replace("中文备注".encode(), b'"' + PRIVATE.encode())):
        with pytest.raises(backup.MonitorBackupError) as err:
            decode(bad)
        assert PRIVATE not in str(err.value)


def test_size_limit_applies_to_whole_document_before_parse(plugin, monkeypatch):
    payload = backup.project_monitor_payload(plugin)
    raw = signed(payload)
    monkeypatch.setattr(backup, "MAX_BACKUP_BYTES", len(raw))
    assert decode(raw)["payload"] == payload
    with pytest.raises(backup.MonitorBackupError, match="超过"):
        decode(raw + b"!")
    monkeypatch.setattr(backup, "MAX_BACKUP_BYTES", len(raw) - 1)
    with pytest.raises(backup.MonitorBackupError, match="超过"):
        backup.encode_backup(payload, created_at=STAMP, max_group_size=2)
