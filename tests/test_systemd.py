from __future__ import annotations

import asyncio
import os
import socket
import tempfile
import types
import unittest
from pathlib import Path

from tests import _bootstrap  # noqa: F401

from better_drops_miner import systemd


def make_gui(
    *,
    status: str = "",
    title: str = "Better Drops Miner",
    phase: str = "logged_in",
    device_code: dict | None = None,
    awaiting: bool = False,
) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        status=types.SimpleNamespace(text=status),
        tray=types.SimpleNamespace(title=title),
        login=types.SimpleNamespace(phase=phase, device_code=device_code, awaiting=awaiting),
    )


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "needs unix sockets")
class NotifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name, "notify"))
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.server.bind(self.path)
        self.server.settimeout(2)

    def tearDown(self) -> None:
        self.server.close()
        self.tmp.cleanup()

    def test_sends_fields_to_the_socket(self) -> None:
        notifier = systemd.Notifier.from_env({"NOTIFY_SOCKET": self.path})
        self.assertIsNotNone(notifier)
        try:
            self.assertTrue(notifier.send(READY="1", STATUS="Idle"))
            self.assertEqual(self.server.recv(4096), b"READY=1\nSTATUS=Idle")
        finally:
            notifier.close()

    def test_abstract_socket(self) -> None:
        name = f"better-drops-miner-test-{os.getpid()}"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            server.bind("\0" + name)
        except OSError:
            server.close()
            self.skipTest("no abstract sockets on this platform")
        server.settimeout(2)
        notifier = systemd.Notifier.from_env({"NOTIFY_SOCKET": "@" + name})
        try:
            notifier.send(STOPPING="1")
            self.assertEqual(server.recv(4096), b"STOPPING=1")
        finally:
            notifier.close()
            server.close()

    def test_no_notifier_outside_systemd(self) -> None:
        self.assertIsNone(systemd.Notifier.from_env({}))
        self.assertIsNone(systemd.Notifier.from_env({"NOTIFY_SOCKET": ""}))
        self.assertIsNone(systemd.Notifier.from_env({"NOTIFY_SOCKET": "vsock:2:1234"}))

    def test_a_lost_socket_never_raises(self) -> None:
        notifier = systemd.Notifier.from_env({"NOTIFY_SOCKET": self.path + "-gone"})
        try:
            self.assertFalse(notifier.send(STATUS="x"))
        finally:
            notifier.close()

    def test_report_status_sends_only_changes(self) -> None:
        gui = make_gui(status="Idle")
        notifier = systemd.Notifier.from_env({"NOTIFY_SOCKET": self.path})

        async def run() -> None:
            task = asyncio.ensure_future(systemd.report_status(gui, notifier, interval=0.01))
            await asyncio.sleep(0.05)
            gui.status.text = "Watching: someone"
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        try:
            asyncio.run(run())
            self.server.settimeout(0.1)
            received = []
            while True:
                try:
                    received.append(self.server.recv(4096))
                except socket.timeout:
                    break
            self.assertEqual(received, [b"STATUS=Idle", b"STATUS=Watching: someone"])
        finally:
            notifier.close()


class StatusTextTests(unittest.TestCase):
    def test_status_bar_and_drop_progress(self) -> None:
        gui = make_gui(
            status="Watching: someone",
            title="Better Drops Miner\nSome Game\nA hat 42.0% (1/3)",
        )
        self.assertEqual(
            systemd.status_text(gui), "Watching: someone | Some Game | A hat 42.0% (1/3)"
        )

    def test_multi_line_status_fits_one_line(self) -> None:
        gui = make_gui(status="\nApplication Terminated.\nClose the window.")
        self.assertEqual(systemd.status_text(gui), "Application Terminated. Close the window.")

    def test_nothing_to_report(self) -> None:
        self.assertEqual(systemd.status_text(make_gui()), "Running")

    def test_pending_device_login_shows_the_code(self) -> None:
        gui = make_gui(
            status="Idle",
            phase="device_code",
            device_code={"user_code": "ABCD1234", "verification_uri": "https://twitch.tv/activate"},
        )
        self.assertEqual(
            systemd.status_text(gui),
            "Login required: enter ABCD1234 at https://twitch.tv/activate",
        )
        gui = make_gui(phase="redirect_url", awaiting=True)
        self.assertIn("web UI", systemd.status_text(gui))

    def test_long_status_is_cut(self) -> None:
        text = systemd.status_text(make_gui(status="x" * 500))
        self.assertEqual(len(text), 200)
        self.assertTrue(text.endswith("..."))


class JournalStreamTests(unittest.TestCase):
    def test_matches_the_stream_device_and_inode(self) -> None:
        with tempfile.TemporaryFile("w") as stream:
            stat = os.fstat(stream.fileno())
            value = f"{stat.st_dev}:{stat.st_ino}"
            self.assertTrue(systemd.journal_stream(stream, {"JOURNAL_STREAM": value}))
            other = f"{stat.st_dev}:{stat.st_ino + 1}"
            self.assertFalse(systemd.journal_stream(stream, {"JOURNAL_STREAM": other}))
            self.assertFalse(systemd.journal_stream(stream, {}))
            self.assertFalse(systemd.journal_stream(stream, {"JOURNAL_STREAM": "junk"}))

    def test_stream_without_a_file_descriptor(self) -> None:
        import io

        self.assertFalse(systemd.journal_stream(io.StringIO(), {"JOURNAL_STREAM": "1:2"}))


if __name__ == "__main__":
    unittest.main()
