from __future__ import annotations

import asyncio
import logging
import types
import unittest
from datetime import datetime, timedelta, timezone

from tests import _bootstrap  # noqa: F401

from better_drops_miner.constants import CampaignOrder, GameSelection
from better_drops_miner.kick import (
    KickCampaign,
    KickChannelStatus,
    KickProgress,
    KickReward,
    KickStreamCandidate,
)
from better_drops_miner.settings import Settings
from better_drops_miner.twitch import Twitch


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
    return Twitch(Settings(args))


class KickSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = make_client()
        self.settings = self.client.settings
        self.settings.twitch_enabled = True
        self.kick = self.client.kick
        now = datetime.now(timezone.utc)

        def campaign(cid: str, game: str) -> KickCampaign:
            return KickCampaign(
                id=cid,
                name=f"Campaign {cid}",
                status="active",
                starts_at=now - timedelta(days=1),
                ends_at=now + timedelta(days=1),
                category_id=int(cid),
                category_name=game,
            )

        self.campaign = campaign
        self.kick._campaigns = [campaign("1", "Game A"), campaign("2", "GAME B")]

    async def asyncTearDown(self) -> None:
        self.client.gui.close_window()

    async def test_priority_order_and_exclude_ignore_case(self) -> None:
        self.settings.priority = ["game b", "game a"]
        self.settings.exclude = set()
        chosen = self.kick._choose_campaign()
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.id, "2")

        # the exclude list only applies when mining all games
        self.settings.exclude = {"Game b"}
        self.assertEqual(self.kick._choose_campaign().id, "2")
        self.settings.game_selection = GameSelection.ALL_EXCEPT_EXCLUDED
        self.settings.priority = []
        chosen = self.kick._choose_campaign()
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.id, "1")

    async def test_all_games_ordering(self) -> None:
        now = datetime.now(timezone.utc)
        self.settings.game_selection = GameSelection.ALL_EXCEPT_EXCLUDED
        self.settings.campaign_order = CampaignOrder.ENDING_SOONEST
        self.settings.priority = []
        self.settings.exclude = set()
        self.kick._campaigns[1].ends_at = now + timedelta(hours=1)
        self.assertEqual(self.kick._choose_campaign().id, "2")
        # low availability: less time left than watch time still needed
        self.settings.campaign_order = CampaignOrder.LOW_AVAILABILITY
        self.kick._campaigns[0].ends_at = now + timedelta(hours=3)
        self.kick._campaigns[0].rewards = [
            KickReward(id="r1", name="R1", required_units=240)
        ]
        self.kick._campaigns[1].rewards = [
            KickReward(id="r2", name="R2", required_units=30)
        ]
        self.assertEqual(self.kick._choose_campaign().id, "1")

    async def test_stale_twitch_targets_ignored_when_disabled(self) -> None:
        self.settings.priority = ["Game A"]
        self.settings.exclude = set()
        self.client.wanted_games.append(types.SimpleNamespace(name="game a"))
        self.assertIsNone(self.kick._choose_campaign())
        self.settings.twitch_enabled = False
        chosen = self.kick._choose_campaign()
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.id, "1")

    async def test_snapshot_state_flags(self) -> None:
        now = datetime.now(timezone.utc)
        active = self.campaign("1", "Game A")
        upcoming = self.campaign("2", "Game B")
        upcoming.status = "upcoming"
        upcoming.starts_at = now + timedelta(days=1)
        expired = self.campaign("3", "Game C")
        expired.ends_at = now - timedelta(minutes=1)
        progress = KickProgress(campaign_id="1", linked=False)

        snap = active.to_snapshot(progress)
        self.assertEqual(
            (snap["active"], snap["upcoming"], snap["expired"], snap["linked"]),
            (True, False, False, False),
        )
        snap = upcoming.to_snapshot(None)
        self.assertEqual(
            (snap["active"], snap["upcoming"], snap["expired"], snap["linked"]),
            (False, True, False, None),
        )
        snap = expired.to_snapshot(None)
        self.assertEqual(
            (snap["active"], snap["upcoming"], snap["expired"]), (False, False, True)
        )

    async def test_cycle_skips_candidates_without_ids(self) -> None:
        self.settings.kick_enabled = True
        self.settings.kick_session_token = "token"
        self.settings.priority = ["Game A"]
        self.settings.exclude = set()
        watched: list[str] = []

        async def fetch_campaigns() -> list[KickCampaign]:
            return [self.campaign("1", "Game A")]

        async def fetch_progress() -> dict:
            return {}

        async def candidates(campaign: KickCampaign, rules=None) -> list[KickStreamCandidate]:
            return [
                KickStreamCandidate(slug="no-ids"),
                KickStreamCandidate(slug="good", channel_id=5, livestream_id=6),
            ]

        async def channel_status(slug: str) -> KickChannelStatus | None:
            return None  # e.g. blocked by Cloudflare

        async def watch(campaign, candidate, channel_id, livestream_id, vod_id) -> None:
            watched.append(candidate.slug)

        self.kick._api.fetch_campaigns = fetch_campaigns  # type: ignore[method-assign]
        self.kick._api.fetch_progress = fetch_progress  # type: ignore[method-assign]
        self.kick._api.channel_status = channel_status  # type: ignore[method-assign]
        self.kick._candidates = candidates  # type: ignore[method-assign]
        self.kick._watch = watch  # type: ignore[method-assign]
        await asyncio.wait_for(self.kick._cycle(), timeout=5)
        self.assertEqual(watched, ["good"])


if __name__ == "__main__":
    unittest.main()
