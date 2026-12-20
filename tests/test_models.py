from __future__ import annotations

import asyncio
import logging
import types
import unittest
from datetime import datetime, timedelta, timezone

from tests import _bootstrap

from better_drops_miner.channel import Channel, Stream
from better_drops_miner.constants import CampaignOrder, GameSelection
from better_drops_miner.inventory import DropsCampaign
from better_drops_miner.settings import Settings
from better_drops_miner.twitch import Twitch


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ModelSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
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
        self.settings = Settings(args)
        self.settings.game_selection = GameSelection.SELECTED
        self.settings.campaign_order = CampaignOrder.AS_LISTED
        self.settings.enable_badges_emotes = True
        self.client = Twitch(self.settings)
        self.gui = self.client.gui

    async def asyncTearDown(self) -> None:
        await self.gui.stop_server()
        self.gui.close_window()

    async def test_inventory_channel_progress_snapshot(self) -> None:
        now = datetime.now(timezone.utc)
        game = {
            "id": "123",
            "name": "Cool Game",
            "displayName": "Cool Game",
            "slug": "cool-game",
            "boxArtURL": "https://example.com/game-285x380.jpg",
        }
        channel_data = {"id": "999", "name": "streamer", "displayName": "Streamer"}
        campaign_data = {
            "id": "camp1",
            "name": "Cool Campaign",
            "game": game,
            "status": "ACTIVE",
            "startAt": iso(now - timedelta(days=1)),
            "endAt": iso(now + timedelta(days=2)),
            "self": {"isAccountConnected": True},
            "accountLinkURL": "https://twitch.tv/link",
            "allow": {"isEnabled": True, "channels": [channel_data]},
            "timeBasedDrops": [
                {
                    "id": "drop1",
                    "name": "Drop One",
                    "startAt": iso(now - timedelta(hours=1)),
                    "endAt": iso(now + timedelta(hours=3)),
                    "requiredMinutesWatched": 60,
                    "self": {
                        "currentMinutesWatched": 30,
                        "dropInstanceID": None,
                        "isClaimed": False,
                    },
                    "preconditionDrops": [],
                    "benefitEdges": [
                        {
                            "benefit": {
                                "id": "ben1",
                                "name": "Awesome Reward",
                                "distributionType": "DIRECT_ENTITLEMENT",
                                "imageAssetURL": "https://example.com/reward.png",
                            }
                        }
                    ],
                },
                {
                    "id": "drop2",
                    "name": "Drop Two",
                    "startAt": iso(now - timedelta(hours=1)),
                    "endAt": iso(now + timedelta(hours=3)),
                    "requiredMinutesWatched": 120,
                    "self": {
                        "currentMinutesWatched": 0,
                        "dropInstanceID": None,
                        "isClaimed": False,
                    },
                    "preconditionDrops": [{"id": "drop1"}],
                    "benefitEdges": [
                        {
                            "benefit": {
                                "id": "ben2",
                                "name": "Another Reward",
                                "distributionType": "BADGE",
                                "imageAssetURL": "https://example.com/badge.png",
                            }
                        }
                    ],
                },
            ],
        }
        campaign = DropsCampaign(self.client, campaign_data, {})
        await self.gui.inv.add_campaign(campaign)
        channel = Channel(
            self.client, id=999, login="streamer", display_name="Streamer", acl_based=True
        )
        channel._stream = Stream(
            channel, id=555, game=game, viewers=321, title="Testing"
        )
        self.gui.channels.display(channel, add=True)
        self.gui.channels.set_watching(channel)
        self.gui.channels.select(channel.iid)
        drop = campaign.timed_drops["drop1"]
        self.gui.status.update("Watching Streamer")
        self.gui.display_drop(drop)
        await asyncio.sleep(0.05)

        state = self.gui.full_state()
        self.assertTrue(state["progress"]["active"])
        self.assertEqual(state["progress"]["drop"]["rewards"], "Awesome Reward")
        self.assertEqual(state["progress"]["campaign"]["game"], "Cool Game")
        self.assertEqual(len(state["inventory"]), 1)
        inventory = state["inventory"][0]
        self.assertEqual(inventory["status"], "active")
        self.assertTrue(inventory["eligible"])
        self.assertEqual(inventory["allowed_channels"], ["Streamer"])
        self.assertEqual(inventory["drops"][0]["progress_code"], "in_progress")
        self.assertEqual(inventory["drops"][0]["rewards_text"], "Awesome Reward")
        self.assertEqual(
            inventory["drops"][0]["benefits"][0]["image_url"],
            "https://example.com/reward.png",
        )
        self.assertFalse(inventory["drops"][1]["can_earn"])
        self.assertEqual(state["channels"]["count"], 1)
        self.assertTrue(state["channels"]["list"][0]["watching"])
        self.assertEqual(state["channels"]["list"][0]["status"], "online")

        drop.update_minutes(60)
        self.assertEqual(drop.current_minutes, 60)
        drop.update_minutes(-5)
        self.assertEqual(drop.current_minutes, 0)

        self.gui.clear_drop()
        self.assertFalse(self.gui.full_state()["progress"]["active"])
        self.gui.inv.clear()
        self.assertEqual(self.gui.full_state()["inventory"], [])

    async def test_channel_external_update(self) -> None:
        channel = Channel(
            self.client, id=42, login="streamer", display_name="Streamer"
        )
        self.assertFalse(channel.online)
        channel.external_update(
            {
                "stream": {"id": "12345", "viewersCount": 100},
                "broadcastSettings": {
                    "title": "Hi",
                    "game": {"id": "1", "name": "Game"},
                },
            },
            [],
        )
        self.assertTrue(channel.online)
        self.assertEqual(channel.viewers, 100)
        self.assertIsNotNone(channel.game)
        assert channel.game is not None
        self.assertEqual(channel.game.name, "Game")
        self.assertTrue(channel.drops_enabled)
        channel.external_update({"stream": None}, [])
        self.assertFalse(channel.online)


if __name__ == "__main__":
    unittest.main()
