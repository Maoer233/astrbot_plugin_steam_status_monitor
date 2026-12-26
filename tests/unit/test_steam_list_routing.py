import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageFont

from src.application.services import steam_list as list_service
from src.application.services.player_status_view import PlayerStatusViewService
from src.application.services.steam_list import handle_steam_list
from src.presentation.renderers import steam_list as list_renderer


class _SessionService:
    def started_at(self, group_id, sid, gameid):
        if group_id == "primary" and sid == "sid-primary" and str(gameid) == "730":
            return 100
        return None


class ListMonitor:
    group_steam_ids = {"primary": ["sid-primary"], "push": []}
    push_groups = {"sid-primary": ["push"]}
    session_service = _SessionService()

    async def fetch_player_statuses_batch(self, steam_ids):
        return {
            sid: {
                "name": "Player",
                "gameid": "730",
                "gameextrainfo": "Counter-Strike 2",
                "avatarfull": "",
                "personastate": 1,
            }
            for sid in steam_ids
        }

    async def get_chinese_game_name(self, gameid, game):
        return game

    def _resolve_bind_name(self, sid, name):
        return name

    @property
    def player_status_view(self):
        return PlayerStatusViewService(self)


def test_push_group_uses_primary_group_play_time_cache(monkeypatch):
    captured = {}

    async def fake_render(plugin, event, user_list, **kwargs):
        captured["user_list"] = user_list
        return b"PNG"

    monkeypatch.setattr(list_service, "render_user_list_bytes", fake_render)

    class Event:
        def get_group_id(self):
            return "push"

        def chain_result(self, components):
            return ("image", components[0].file)

    async def run():
        result = [item async for item in handle_steam_list(ListMonitor(), Event())]
        assert result == [("image", "base64://UE5H")]

    asyncio.run(run())
    assert captured["user_list"][0]["status"] == "playing"
    assert captured["user_list"][0]["play_str"] != "获取失败"


def test_handle_steam_list_uses_passed_group_id(monkeypatch):
    captured = {}

    async def fake_render(plugin, event, user_list, **kwargs):
        captured["user_list"] = user_list
        return b"PNG"

    monkeypatch.setattr(list_service, "render_user_list_bytes", fake_render)

    class Event:
        def get_group_id(self):
            return None

        def chain_result(self, components):
            return ("image", components[0].file)

    async def run():
        result = [
            item
            async for item in handle_steam_list(
                ListMonitor(),
                Event(),
                group_id="push",
            )
        ]
        assert result == [("image", "base64://UE5H")]

    asyncio.run(run())
    assert captured["user_list"][0]["sid"] == "sid-primary"


class _StatusMonitor:
    def __init__(self, personastate, gameid=None):
        self.config = {}
        self.data_dir = "tmp"
        self.group_steam_ids = {"primary": ["sid1"]}
        self.push_groups = {}
        self.session_service = _SessionService()
        self.proxy = None
        self._personastate = personastate
        self._gameid = gameid

    async def fetch_player_statuses_batch(self, steam_ids):
        return {
            sid: {
                "name": "Player",
                "gameid": self._gameid,
                "gameextrainfo": "SomeGame",
                "avatarfull": "",
                "personastate": self._personastate,
            }
            for sid in steam_ids
        }

    async def get_chinese_game_name(self, gameid, game):
        return game

    def _resolve_bind_name(self, sid, name):
        return name

    @property
    def player_status_view(self):
        return PlayerStatusViewService(self)


@pytest.mark.parametrize("personastate,expected", [
    (2, "busy"),
    (3, "away"),
    (4, "snooze"),
])
def test_list_maps_persona_state(monkeypatch, personastate, expected):
    captured = {}

    async def fake_render(data_dir, user_list, **kwargs):
        captured["user_list"] = user_list
        return b"PNG"

    async def fake_frame(*args, **kwargs):
        return None

    monkeypatch.setattr("src.application.services.steam_list.render_steam_list_image", fake_render)
    monkeypatch.setattr("src.application.services.steam_list.get_avatar_frame_path", fake_frame)
    monkeypatch.setattr("src.application.services.steam_list.get_avatar_frame_url", fake_frame)

    class Event:
        def get_group_id(self):
            return "primary"

        def chain_result(self, components):
            return ("image", components[0].file)

        def plain_result(self, text):
            return ("plain", text)

    async def run():
        list([x async for x in handle_steam_list(_StatusMonitor(personastate), Event())])

    asyncio.run(run())
    assert [u["status"] for u in captured["user_list"]] == [expected]


@pytest.mark.asyncio
async def test_legacy_tenth_positional_steam_style_preserves_classic_layouts(monkeypatch, tmp_path):
    font = ImageFont.load_default()
    monkeypatch.setattr(list_renderer, "load_font", lambda *args, **kwargs: font)
    monkeypatch.setattr(list_renderer, "load_truetype", lambda *args, **kwargs: font)
    monkeypatch.setattr(list_renderer, "_load_image", lambda *args, **kwargs: None)
    parent_lookup = AsyncMock(return_value=Image.new("RGBA", (48, 48), (33, 155, 22, 255)))
    monkeypatch.setattr(list_renderer, "fetch_parent_avatar", parent_lookup)
    url = "https://example.invalid/parent.png"
    args = (str(tmp_path), [], None, None, None, None, "Requester", None, url)

    v3 = await list_renderer.render_steam_list_image(*args, False)
    with Image.open(io.BytesIO(v3)) as card:
        assert card.width == 600
    parent_lookup.assert_not_awaited()

    friends = await list_renderer.render_steam_list_image(*args, True)
    with Image.open(io.BytesIO(friends)) as card:
        assert card.width == 400
        assert card.getpixel((30, 80)) == (33, 155, 22)
    parent_lookup.assert_awaited_once()
    assert parent_lookup.await_args.args[0] == url

    with pytest.raises(TypeError):
        await list_renderer.render_steam_list_image(*args, True, "glass")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config, override, expected_style, lookup",
    [
        ({}, None, "classic", None),
        ({"image_render_style": "glass"}, None, "glass", "steam"),
        ({"image_render_style": "classic", "enable_steam_style": True}, None, "classic", "qq"),
        ({"image_render_style": "classic", "enable_steam_style": False}, None, "classic", None),
        ({"image_render_style": "classic", "enable_steam_style": True}, "glass", "glass", "steam"),
    ],
)
async def test_list_only_resolves_the_parent_for_the_chosen_layout(monkeypatch, tmp_path, config, override, expected_style, lookup):
    render = AsyncMock(return_value=b"PNG")
    monkeypatch.setattr(list_service, "render_steam_list_image", render)
    steam_avatar = "https://example.invalid/bound-steam.jpg"
    sid = "76561198000000001"
    plugin = SimpleNamespace(
        config=config,
        data_dir=str(tmp_path),
        proxy=None,
        _bind_data={"12345": {"sid": sid}},
        fetch_player_status=AsyncMock(return_value={"avatarfull": steam_avatar}),
    )
    event = SimpleNamespace(get_sender_id=Mock(return_value="12345"), get_sender_name=Mock(return_value="Requester"))

    await list_service.render_user_list_bytes(plugin, event, [], style=override)
    kwargs = render.await_args.kwargs
    assert kwargs["style"] == expected_style
    assert kwargs["steam_style"] is config.get("enable_steam_style", False)
    qq_avatar = "https://q1.qlogo.cn/g?b=qq&nk=12345&s=640"
    assert kwargs["parent_name"] == ("Requester" if lookup else None)
    assert kwargs["parent_avatar_url"] == {"steam": steam_avatar, "qq": qq_avatar, None: None}[lookup]
    assert kwargs["parent_avatar_sid"] == (sid if lookup == "steam" else None)
    assert kwargs["parent_fallback_url"] == (qq_avatar if lookup == "steam" else None)
    if lookup == "steam":
        plugin.fetch_player_status.assert_awaited_once_with(sid)
    else:
        plugin.fetch_player_status.assert_not_awaited()
    if lookup is None:
        event.get_sender_id.assert_not_called()
        event.get_sender_name.assert_not_called()
