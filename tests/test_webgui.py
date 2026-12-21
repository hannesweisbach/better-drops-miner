from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import types
import unittest

import aiohttp
from yarl import URL

from tests import _bootstrap

from better_drops_miner.constants import CampaignOrder, GameSelection
from better_drops_miner.settings import Settings
from better_drops_miner.twitch import Twitch


def make_args(**overrides: object) -> types.SimpleNamespace:
    values = {
        "logging_level": logging.ERROR,
        "debug_ws": 0,
        "debug_gql": 0,
        "log": False,
        "tray": False,
        "dump": False,
        "web_host": "127.0.0.1",
        "web_port": 0,
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


class SettingsAndLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_settings_validation_and_updates(self) -> None:
        args = make_args()
        settings = Settings(args)
        client = Twitch(settings)
        gui = client.gui
        try:
            with self.assertRaises(ValueError):
                gui.update_settings({"proxy": "not a proxy"})
            with self.assertRaises(ValueError):
                gui.update_settings({"game_selection": "nonsense"})
            with self.assertRaises(ValueError):
                gui.update_settings({"campaign_order": "nonsense"})
            with self.assertRaises(ValueError):
                gui.update_settings({"language": "Klingon"})

            snapshot = gui.update_settings(
                {
                    "dark_mode": True,
                    "priority": ["Game A", "Game B"],
                    "exclude": ["Game C"],
                    "game_selection": GameSelection.ALL_EXCEPT_EXCLUDED.value,
                    "campaign_order": CampaignOrder.LOW_AVAILABILITY.value,
                    "claim_notifications": False,
                }
            )
            self.assertTrue(snapshot["dark_mode"])
            self.assertEqual(snapshot["priority"], ["Game A", "Game B"])
            self.assertEqual(snapshot["exclude"], ["Game C"])
            self.assertEqual(snapshot["game_selection"], "all_except_excluded")
            self.assertEqual(snapshot["campaign_order"], "low_availability")
            self.assertFalse(snapshot["claim_notifications"])
            self.assertIs(settings.campaign_order, CampaignOrder.LOW_AVAILABILITY)

            # "As listed" has no list to follow when mining all games
            snapshot = gui.update_settings({"campaign_order": "as_listed"})
            self.assertEqual(snapshot["campaign_order"], "ending_soonest")
            snapshot = gui.update_settings(
                {"game_selection": "selected", "campaign_order": "as_listed"}
            )
            self.assertEqual(snapshot["game_selection"], "selected")
            self.assertEqual(snapshot["campaign_order"], "as_listed")
            # enum names are accepted, too
            snapshot = gui.update_settings({"campaign_order": "ENDING_SOONEST"})
            self.assertEqual(snapshot["campaign_order"], "ending_soonest")
        finally:
            await gui.stop_server()
            gui.close_window()

    async def test_redirect_url_login_flow(self) -> None:
        args = make_args()
        settings = Settings(args)
        client = Twitch(settings)
        gui = client.gui
        login = gui.login
        try:
            self.assertFalse(login.submit_redirect_url("https://example.com/"))
            page_url = URL("https://id.twitch.tv/oauth2/authorize").with_query(
                client_id="test-client",
                redirect_uri="https://www.twitch.tv/",
                response_type="token",
                scope="",
            )
            task = asyncio.create_task(login.ask_redirect_url(page_url))
            await asyncio.sleep(0)
            snapshot = login.snapshot()
            self.assertEqual(snapshot["phase"], "redirect_url")
            self.assertEqual(snapshot["mode"], "redirect_url")
            self.assertTrue(snapshot["awaiting"])
            self.assertEqual(snapshot["authorization"]["authorize_url"], str(page_url))

            self.assertTrue(login.submit_redirect_url("https://example.com/"))
            await asyncio.sleep(0.01)
            snapshot = login.snapshot()
            self.assertTrue(snapshot["awaiting"])
            self.assertIn("No access token", snapshot["error"] or "")

            redirect = "https://www.twitch.tv/#access_token=abc123&scope=&token_type=bearer"
            self.assertTrue(login.submit_redirect_url(redirect))
            result = await asyncio.wait_for(task, timeout=2)
            self.assertEqual(result, redirect)
            snapshot = login.snapshot()
            self.assertEqual(snapshot["phase"], "checking")
            self.assertFalse(snapshot["awaiting"])
            self.assertIsNone(snapshot["error"])
        finally:
            if "task" in locals() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await gui.stop_server()
            gui.close_window()

    async def test_http_server_endpoints(self) -> None:
        args = make_args()
        settings = Settings(args)
        client = Twitch(settings)
        gui = client.gui
        try:
            await gui.ensure_started()
            base = gui.url()
            async with aiohttp.ClientSession() as session:
                async with session.get(base + "/") as response:
                    self.assertEqual(response.status, 200)
                    html = await response.text()
                self.assertIn("authorization-box", html)
                self.assertIn("redirect-form", html)

                async with session.get(base + "/static/app.js") as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("redirect-url-input", await response.text())

                async with session.get(base + "/api/state") as response:
                    self.assertEqual(response.status, 200)
                    state = await response.json()
                self.assertEqual(state["version"], "0.1")
                self.assertIn("login", state)
                self.assertIn("settings", state)

                async with session.post(
                    base + "/api/settings", json={"dark_mode": True}
                ) as response:
                    self.assertEqual(response.status, 200)
                    payload = await response.json()
                self.assertTrue(payload["dark_mode"])

                async with session.post(
                    base + "/api/settings", json={"proxy": "invalid"}
                ) as response:
                    self.assertEqual(response.status, 400)

                async with session.post(
                    base + "/api/login", json={"redirect_url": "https://example.com/"}
                ) as response:
                    self.assertEqual(response.status, 409)

                async with session.post(
                    base + "/api/channels/select", json={"channel_id": "missing"}
                ) as response:
                    self.assertEqual(response.status, 404)

                # cross-site POSTs are refused before they reach a handler
                async with session.post(
                    base + "/api/close", headers={"Origin": "https://evil.example"}
                ) as response:
                    self.assertEqual(response.status, 403)
                self.assertFalse(gui.close_requested)
                async with session.post(
                    base + "/api/settings",
                    json={"dark_mode": False},
                    headers={"Origin": "null"},
                ) as response:
                    self.assertEqual(response.status, 403)
                self.assertTrue(settings.dark_mode)
                # the UI's own same-origin requests still work
                async with session.post(
                    base + "/api/settings",
                    json={"dark_mode": False},
                    headers={"Origin": base},
                ) as response:
                    self.assertEqual(response.status, 200)
                self.assertFalse(settings.dark_mode)
        finally:
            await gui.stop_server()
            gui.close_window()


class ConsoleOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_output_echoes_to_stdout(self) -> None:
        client = Twitch(Settings(make_args()))
        gui = client.gui
        try:
            output = gui.output
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                output.print("not echoed")
                output.echo = True
                output.print("hello")
                # log records are already printed by the logging handlers
                output.print("a log record", echo=False)
            lines = buffer.getvalue().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].endswith(": hello"))
            self.assertEqual(output.snapshot()[-1]["text"].split(": ", 1)[1], "a log record")
        finally:
            gui.close_window()

    async def test_echo_without_timestamps_for_the_journal(self) -> None:
        client = Twitch(Settings(make_args()))
        gui = client.gui
        try:
            output = gui.output
            output.echo = True
            output.echo_timestamps = False
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                output.print("first\nsecond")
            self.assertEqual(buffer.getvalue(), "first\nsecond\n")
            # the web UI keeps its timestamps
            self.assertRegex(output.snapshot()[-1]["text"], r"^\S+: first\n\S+: second$")
        finally:
            gui.close_window()


class DumpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = Twitch(Settings(make_args()))
        self.gui = self.client.gui

    async def asyncTearDown(self) -> None:
        self.gui.close_window()

    async def test_dump_without_twitch_writes_kick_data(self) -> None:
        from better_drops_miner.constants import DUMP_PATH

        self.client.settings.twitch_enabled = False
        self.client.kick._api.last_payloads = {
            "campaigns": {"data": [{"id": "c1"}]},
            "progress": {"data": [{"id": "c1", "rewards": [{"id": "r", "claim_id": "secret"}]}]},
        }
        self.assertFalse(self.client.request_dump())
        text = DUMP_PATH.read_text(encoding="utf8")
        self.assertIn('"c1"', text)
        self.assertNotIn("secret", text)
        snapshot = self.gui._process_snapshot()["dump"]
        self.assertFalse(snapshot["pending"])
        self.assertIsNotNone(snapshot["written_at"])
        self.assertEqual(snapshot["size"], len(text.encode("utf8")))

    async def test_dump_with_twitch_waits_for_the_inventory_fetch(self) -> None:
        self.client.settings.twitch_enabled = True
        self.client._auth_state._logged_in.set()
        self.assertTrue(self.client.request_dump())
        self.assertTrue(self.gui._process_snapshot()["dump"]["pending"])
        self.assertTrue(self.client._dump_requested)


if __name__ == "__main__":
    unittest.main()
