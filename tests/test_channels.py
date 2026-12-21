from __future__ import annotations

import asyncio
import logging
import types
import unittest
from datetime import datetime, timedelta, timezone

from tests import _bootstrap  # noqa: F401

from better_drops_miner.channel import Channel, Stream
from better_drops_miner.constants import ChannelOrder, GameSelection
from better_drops_miner.kick import (
    KickCampaign,
    KickChannelStatus,
    KickStreamCandidate,
)
from better_drops_miner.selection import ChannelRules, channel_key
from better_drops_miner.settings import Settings
from better_drops_miner.twitch import Twitch
from better_drops_miner.utils import Game


def make_client() -> Twitch:
    args = types.SimpleNamespace(
        logging_level=logging.ERROR,
        debug_ws=0,
        debug_gql=0,
        log=False,
        tray=False,
        dump=False,
        web_host="127.0.0.1",
        web_port=0,
    )
    client = Twitch(Settings(args))
    settings = client.settings
    settings.favourite_channels = []
    settings.blocked_channels = set()
    settings.favourites_only = False
    settings.channel_order = ChannelOrder.MOST_VIEWERS
    return client


def rules(**values: object) -> ChannelRules:
    defaults: dict[str, object] = {
        "favourite_channels": [],
        "blocked_channels": set(),
        "favourites_only": False,
        "channel_order": ChannelOrder.MOST_VIEWERS,
    }
    defaults.update(values)
    return ChannelRules(types.SimpleNamespace(**defaults))  # type: ignore[arg-type]


class ChannelRulesTests(unittest.TestCase):
    def test_channel_key_normalizes_names(self) -> None:
        self.assertEqual(channel_key(" @SomeOne "), "someone")
        self.assertEqual(channel_key("https://www.twitch.tv/SomeOne/"), "someone")
        self.assertEqual(channel_key("kick.com/some-one"), "some-one")
        self.assertEqual(channel_key(""), "")

    def test_favourites_first_then_viewers(self) -> None:
        r = rules(favourite_channels=["Small", "other"])
        keys = {
            "big": r.sort_key("big", viewers=1000),
            "small": r.sort_key("small", "Small Streamer", viewers=3),
            "other": r.sort_key("OTHER", viewers=50),
            "mid": r.sort_key("mid", viewers=200),
            "offline": r.sort_key("offline", viewers=None),
        }
        self.assertEqual(
            sorted(keys, key=keys.__getitem__), ["small", "other", "big", "mid", "offline"]
        )

    def test_fewest_viewers_keeps_offline_last(self) -> None:
        r = rules(channel_order=ChannelOrder.FEWEST_VIEWERS)
        keys = {
            "big": r.sort_key("big", viewers=1000),
            "tiny": r.sort_key("tiny", viewers=0),
            "offline": r.sort_key("offline", viewers=None),
        }
        self.assertEqual(sorted(keys, key=keys.__getitem__), ["tiny", "big", "offline"])

    def test_blocked_and_favourites_only(self) -> None:
        r = rules(favourite_channels=["fav"], blocked_channels={"Bad"})
        self.assertTrue(r.allows("anyone"))
        self.assertFalse(r.allows("x", "bad"))
        only = rules(favourite_channels=["fav"], favourites_only=True)
        self.assertTrue(only.allows("FAV"))
        self.assertFalse(only.allows("anyone"))
        # blocked wins over favourite
        both = rules(favourite_channels=["fav"], blocked_channels={"fav"})
        self.assertFalse(both.allows("fav"))


class TwitchChannelOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = make_client()
        self.game = Game({"id": 1, "name": "Game A"})
        self.client.wanted_games[:] = [self.game]

    async def asyncTearDown(self) -> None:
        self.client.gui.close_window()

    def channel(self, cid: int, login: str, viewers: int | None, *, acl: bool = False) -> Channel:
        channel = Channel(self.client, id=cid, login=login, display_name=login.title(), acl_based=acl)
        if viewers is not None:
            channel._stream = Stream(
                channel, id=cid, game={"id": 1, "name": "Game A"}, viewers=viewers, title=""
            )
        return channel

    def ordered(self, channels: list[Channel]) -> list[str]:
        self.client.channel_rules = ChannelRules(self.client.settings)
        return [ch._login for ch in sorted(channels, key=self.client.channel_sort_key)]

    async def test_sort_order(self) -> None:
        channels = [
            self.channel(1, "big", 5000),
            self.channel(2, "small", 10),
            self.channel(3, "acl", 100, acl=True),
            self.channel(4, "offline", None),
            self.channel(5, "fav", 20),
        ]
        self.assertEqual(self.ordered(channels), ["acl", "big", "fav", "small", "offline"])
        self.client.settings.favourite_channels = ["Fav"]
        self.assertEqual(self.ordered(channels), ["acl", "fav", "big", "small", "offline"])
        self.client.settings.channel_order = ChannelOrder.FEWEST_VIEWERS
        self.assertEqual(self.ordered(channels), ["acl", "fav", "small", "big", "offline"])

    async def test_switch_to_favourite_but_not_for_viewers(self) -> None:
        self.client.settings.favourite_channels = ["fav"]
        self.client.channel_rules = ChannelRules(self.client.settings)
        # can_watch needs a campaign the channel can progress
        campaign = types.SimpleNamespace(
            can_earn=lambda channel=None: True,
            game=types.SimpleNamespace(is_special=lambda: False),
        )
        self.client.inventory[:] = [campaign]  # type: ignore[list-item]
        big = self.channel(1, "big", 5000)
        bigger = self.channel(2, "bigger", 9000)
        fav = self.channel(3, "fav", 5)
        self.client.watching_channel.set(big)
        self.assertFalse(self.client.should_switch(bigger))
        self.assertTrue(self.client.should_switch(fav))
        self.client.watching_channel.set(fav)
        self.assertFalse(self.client.should_switch(big))

    async def test_blocked_channels_are_not_watched(self) -> None:
        campaign = types.SimpleNamespace(
            can_earn=lambda channel=None: True,
            game=types.SimpleNamespace(is_special=lambda: False),
        )
        self.client.inventory[:] = [campaign]  # type: ignore[list-item]
        channel = self.channel(1, "bad", 100)
        self.client.channel_rules = ChannelRules(self.client.settings)
        self.assertTrue(self.client.can_watch(channel))
        # matched by display name too
        self.client.settings.blocked_channels = {"BAD"}
        self.client.channel_rules = ChannelRules(self.client.settings)
        self.assertFalse(self.client.can_watch(channel))


class KickChannelOrderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = make_client()
        settings = self.client.settings
        settings.twitch_enabled = False
        settings.kick_enabled = True
        settings.kick_session_token = "token"
        settings.game_selection = GameSelection.SELECTED
        settings.priority = ["Game A"]
        self.kick = self.client.kick
        now = datetime.now(timezone.utc)
        self.campaign = KickCampaign(
            id="1",
            name="Campaign",
            status="active",
            starts_at=now - timedelta(days=1),
            ends_at=now + timedelta(days=1),
            category_id=7,
            category_name="Game A",
        )
        self.statuses: dict[str, KickChannelStatus] = {}
        self.watched: list[str] = []

        async def fetch_campaigns() -> list[KickCampaign]:
            return [self.campaign]

        async def fetch_progress() -> dict:
            return {}

        async def live_streams(category_id: int, *, limit: int = 24) -> list[KickStreamCandidate]:
            return [
                KickStreamCandidate(slug="big", viewer_count=900, category_id=7),
                KickStreamCandidate(slug="mid", viewer_count=300, category_id=7),
                KickStreamCandidate(slug="small", viewer_count=12, category_id=7),
            ]

        async def channel_status(slug: str) -> KickChannelStatus | None:
            return self.statuses.get(slug)

        async def watch(campaign, candidate, channel_id, livestream_id, vod_id) -> None:
            self.watched.append(candidate.slug)

        self.kick._api.fetch_campaigns = fetch_campaigns  # type: ignore[method-assign]
        self.kick._api.fetch_progress = fetch_progress  # type: ignore[method-assign]
        self.kick._api.live_streams = live_streams  # type: ignore[method-assign]
        self.kick._api.channel_status = channel_status  # type: ignore[method-assign]
        self.kick._watch = watch  # type: ignore[method-assign]

        async def no_idle(timeout: float) -> bool:
            return False

        self.kick._sleep = no_idle  # type: ignore[method-assign]

    async def asyncTearDown(self) -> None:
        self.client.gui.close_window()

    def live(self, slug: str, viewers: int, category: int = 7) -> None:
        self.statuses[slug] = KickChannelStatus(
            slug=slug,
            is_live=True,
            category_ids=[category],
            viewer_count=viewers,
            channel_id=hash(slug) % 1000 + 1,
            livestream_id=2,
        )

    async def cycle(self) -> list[str]:
        self.watched.clear()
        await asyncio.wait_for(self.kick._cycle(), timeout=5)
        return self.watched

    async def test_most_viewers_by_default(self) -> None:
        for slug, viewers in (("big", 900), ("mid", 300), ("small", 12)):
            self.live(slug, viewers)
        self.assertEqual(await self.cycle(), ["big"])
        self.client.settings.channel_order = ChannelOrder.FEWEST_VIEWERS
        self.assertEqual(await self.cycle(), ["small"])

    async def test_favourite_outside_the_listing_is_checked(self) -> None:
        for slug, viewers in (("big", 900), ("mid", 300), ("small", 12)):
            self.live(slug, viewers)
        self.live("myfav", 3)
        self.client.settings.favourite_channels = ["MyFav"]
        self.assertEqual(await self.cycle(), ["myfav"])
        snapshot = self.kick.snapshot()
        self.assertIn("myfav", [ch["login"] for ch in snapshot["channels"]])
        # a favourite streaming something else is skipped
        self.live("myfav", 3, category=99)
        self.assertEqual(await self.cycle(), ["big"])

    async def test_blocked_and_favourites_only(self) -> None:
        for slug, viewers in (("big", 900), ("mid", 300), ("small", 12)):
            self.live(slug, viewers)
        self.client.settings.blocked_channels = {"big"}
        self.assertEqual(await self.cycle(), ["mid"])
        self.client.settings.favourites_only = True
        self.assertEqual(await self.cycle(), [])
        self.assertIn("favourite", self.kick.snapshot()["status"])
        self.client.settings.favourite_channels = ["small"]
        self.assertEqual(await self.cycle(), ["small"])

    async def test_unknown_favourite_is_ignored(self) -> None:
        self.live("big", 900)
        self.client.settings.favourite_channels = ["twitch_only_name"]
        self.assertEqual(await self.cycle(), ["big"])
        logins = [ch["login"] for ch in self.kick.snapshot()["channels"]]
        self.assertNotIn("twitch_only_name", logins)

    async def test_better_favourite(self) -> None:
        self.client.settings.favourite_channels = ["first", "second"]
        rules = ChannelRules(self.client.settings)
        second = KickStreamCandidate(slug="second", username="second")
        self.assertIsNone(await self.kick._better_favourite(self.campaign, second, rules))
        self.live("first", 1)
        self.assertEqual(
            await self.kick._better_favourite(self.campaign, second, rules), "first"
        )


class ChannelSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = make_client()
        self.gui = self.client.gui

    async def asyncTearDown(self) -> None:
        self.gui.close_window()

    async def test_update_channel_settings(self) -> None:
        snapshot = self.gui.update_settings(
            {
                "favourite_channels": ["@Foo", "https://kick.com/bar/", "foo", " "],
                "blocked_channels": ["Baz"],
                "favourites_only": True,
                "channel_order": "fewest_viewers",
            }
        )
        self.assertEqual(snapshot["favourite_channels"], ["foo", "bar"])
        self.assertEqual(snapshot["blocked_channels"], ["baz"])
        self.assertTrue(snapshot["favourites_only"])
        self.assertEqual(snapshot["channel_order"], "fewest_viewers")
        with self.assertRaises(ValueError):
            self.gui.update_settings({"favourite_channels": "foo"})
        with self.assertRaises(ValueError):
            self.gui.update_settings({"blocked_channels": ["two words"]})
        with self.assertRaises(ValueError):
            self.gui.update_settings({"channel_order": "random"})
        self.gui.update_settings(
            {
                "favourite_channels": [],
                "blocked_channels": [],
                "favourites_only": False,
                "channel_order": "most_viewers",
            }
        )


if __name__ == "__main__":
    unittest.main()
