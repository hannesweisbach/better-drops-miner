from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
import types
import unittest
from typing import Any
from unittest import mock

from tests import _bootstrap  # noqa: F401

from better_drops_miner import main
from better_drops_miner.tray import ServerController, TrayApp, make_icon
from better_drops_miner.webgui import Tray


def fake_client(closed: asyncio.Event) -> Any:
    tray = types.SimpleNamespace(icon_state="idle", title="Title", listener=None)
    gui = types.SimpleNamespace(close=closed.set, url=lambda: "http://127.0.0.1:1", tray=tray)
    return types.SimpleNamespace(gui=gui)


def runner(gate: threading.Event | None = None, status: int = 0):
    """A stand-in for one server lifetime: runs until gui.close() is called."""

    def run(on_started) -> int:
        async def serve() -> int:
            if gate is not None:
                await asyncio.get_running_loop().run_in_executor(None, gate.wait)
            closed = asyncio.Event()
            on_started(fake_client(closed), asyncio.get_running_loop())
            await closed.wait()
            return status

        return asyncio.run(serve())

    return run


def wait_for(predicate, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class ServerControllerTests(unittest.TestCase):
    def test_start_stop_restart(self) -> None:
        changes: list[int] = []
        controller = ServerController(runner(status=3), lambda: changes.append(1))
        self.assertTrue(controller.start())
        self.assertTrue(wait_for(lambda: controller.url is not None))
        self.assertFalse(controller.start())  # already running
        controller.stop()
        self.assertTrue(controller.join(5))
        self.assertIsNone(controller.url)
        self.assertEqual(controller.exit_status, 3)
        self.assertTrue(controller.start())
        self.assertTrue(wait_for(lambda: controller.url is not None))
        controller.stop()
        self.assertTrue(controller.join(5))
        self.assertGreaterEqual(len(changes), 4)

    def test_stop_while_starting(self) -> None:
        gate = threading.Event()
        controller = ServerController(runner(gate), lambda: None)
        controller.start()
        controller.stop()  # before the server is up
        gate.set()
        self.assertTrue(controller.join(5))

    def test_runner_error_counts_as_stopped(self) -> None:
        def broken(on_started) -> int:
            raise RuntimeError("boom")

        controller = ServerController(broken, lambda: None)
        with self.assertLogs("TwitchDrops", "ERROR"):
            controller.start()
            self.assertTrue(controller.join(5))
        self.assertEqual(controller.exit_status, 1)


class TrayAppTests(unittest.TestCase):
    def test_state_title_and_menu_actions(self) -> None:
        opened: list[str] = []
        app = TrayApp(runner(), open_url=opened.append)
        self.assertEqual(app._state(), "stopped")
        app.open_web_ui()  # nothing to open yet
        self.assertEqual(opened, [])
        app.toggle_server()
        self.assertTrue(wait_for(lambda: app.controller.url is not None))
        self.assertEqual(app._state(), "idle")
        self.assertEqual(app._title(), "Title")
        app.open_web_ui()
        self.assertEqual(opened, ["http://127.0.0.1:1"])
        app.toggle_server()
        self.assertTrue(app.controller.join(5))
        self.assertEqual(app._state(), "stopped")
        self.assertTrue(app._title().endswith(": stopped"))


class TrayListenerTests(unittest.TestCase):
    def test_listener_sees_state_and_notifications(self) -> None:
        gui = types.SimpleNamespace(
            queue_snapshot=lambda kind: None,
            publish_now=lambda kind, entry: None,
            _twitch=types.SimpleNamespace(
                settings=types.SimpleNamespace(claim_notifications=True)
            ),
        )
        tray = Tray(gui)  # type: ignore[arg-type]
        events: list[tuple[str, Any]] = []
        tray.listener = lambda kind, entry: events.append((kind, entry))
        tray.change_icon("active")
        tray.update_title(None)
        tray.notify("Claimed", "Drop")
        self.assertEqual([kind for kind, _ in events], ["state", "state", "notification"])
        self.assertEqual(events[-1][1]["message"], "Claimed")

        # a failing listener never breaks the miner
        tray.listener = mock.Mock(side_effect=RuntimeError)
        with self.assertLogs("TwitchDrops", "DEBUG"):
            tray.change_icon("idle")


class TrayFlagTests(unittest.TestCase):
    def test_tray_flag(self) -> None:
        parser = main.build_parser()
        self.assertIsNone(parser.parse_args([]).tray)  # resolved in main()
        self.assertTrue(parser.parse_args(["--tray"]).tray)
        self.assertFalse(parser.parse_args(["--no-tray"]).tray)

    def test_frozen_detection(self) -> None:
        self.assertFalse(main._is_frozen())
        with mock.patch("sys.frozen", True, create=True):
            self.assertTrue(main._is_frozen())


@unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow is not installed")
class IconTests(unittest.TestCase):
    def test_icons(self) -> None:
        for state in ("pickaxe", "active", "idle", "maint", "error", "stopped"):
            image = make_icon(state, 32)
            self.assertEqual(image.size, (32, 32))
            self.assertEqual(image.mode, "RGBA")


if __name__ == "__main__":
    unittest.main()
