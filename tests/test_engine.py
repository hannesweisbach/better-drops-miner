from __future__ import annotations

import asyncio
import logging
import types
import unittest

from aiohttp import web

from tests import _bootstrap  # noqa: F401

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


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.hits = 0

        async def handler(request: web.Request) -> web.Response:
            self.hits += 1
            return web.Response(text="ok")

        app = web.Application()
        app.router.add_get("/", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.url = f"http://127.0.0.1:{port}/"
        self.client = make_client()

    async def asyncTearDown(self) -> None:
        if self.client._session is not None:
            await self.client._session.close()
        self.client.gui.close_window()
        await self.runner.cleanup()

    async def test_body_exception_propagates_without_retry(self) -> None:
        # A timeout raised by the caller's own code must not be mistaken for a
        # request failure (that used to retry and yield a second time).
        with self.assertRaises(asyncio.TimeoutError):
            async with self.client.request("GET", self.url) as response:
                self.assertEqual(await response.text(), "ok")
                raise asyncio.TimeoutError()
        self.assertEqual(self.hits, 1)

    async def test_successful_request(self) -> None:
        async with self.client.request("GET", self.url) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.text(), "ok")
        self.assertEqual(self.hits, 1)


if __name__ == "__main__":
    unittest.main()
