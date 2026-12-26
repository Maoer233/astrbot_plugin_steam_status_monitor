import unittest
from unittest.mock import AsyncMock, patch

import httpx

from src.domain.monitoring.presence import is_online
from src.infrastructure.clients.steam import SteamClientMixin


class FakeSteam(SteamClientMixin):
    def __init__(self):
        self.API_KEY = "k"
        self.RETRY_TIMES = 2
        self.proxy = None
        self.STEAM_API_BASE = "https://api.steampowered.com"
        self.single_calls = []

    async def fetch_player_status(self, steam_id, retry=None):
        self.single_calls.append((steam_id, retry))
        return {"name": steam_id}


class _FailingClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        raise httpx.ConnectError("boom")


class SteamBatchFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_connect_error_skips_serial_single_lookup(self):
        client = FakeSteam()
        with patch("src.infrastructure.clients.steam.httpx.AsyncClient", _FailingClient):
            with patch("src.infrastructure.clients.steam.asyncio.sleep", new=AsyncMock()):
                result = await client.fetch_player_statuses_batch(["s1", "s2"], retry=2)

        self.assertEqual(result, {})
        self.assertEqual(client.single_calls, [])

    async def test_single_and_batch_mapper_keep_unknown_distinct_from_explicit_offline(self):
        steam = FakeSteam()
        players = [
            {"steamid": "missing", "personaname": "Missing"},
            {"steamid": "invalid", "personastate": "0"},
            {"steamid": "offline", "personastate": 0},
            {"steamid": "playing", "gameid": "730", "personastate": 0},
            {"steamid": "online", "personastate": 6},
            {"personastate": 0},
        ]
        transport = AsyncMock(return_value=httpx.Response(200, json={"response": {"players": players}}))

        class FakeHTTP:
            def __init__(self, **kwargs):
                self.get = transport

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        with patch("src.infrastructure.clients.steam.httpx.AsyncClient", FakeHTTP):
            states = await steam.fetch_player_statuses_batch(["missing", "invalid", "offline", "playing", "online", "not-returned"])
            single = await SteamClientMixin.fetch_player_status(steam, "missing")
        self.assertNotIn("not-returned", states)
        self.assertNotIn("personastate", single)
        self.assertNotIn("personastate", states["invalid"])
        self.assertIsNone(is_online(states["missing"]))
        self.assertIsNone(is_online(states["invalid"]))
        self.assertEqual(0, states["offline"]["personastate"])
        self.assertIs(is_online(states["offline"]), False)
        self.assertTrue(is_online(states["playing"]))
        self.assertTrue(is_online(states["online"]))
