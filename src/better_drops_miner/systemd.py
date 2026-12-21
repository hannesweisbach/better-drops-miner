"""Run as a systemd service: readiness and status through sd_notify, journal output.

This needs no library. sd_notify is a datagram to the socket that systemd names in
$NOTIFY_SOCKET, and the journal names its stream in $JOURNAL_STREAM. When the
variables are not set (not under systemd), everything here does nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
from collections.abc import Mapping
from typing import Any, TextIO

logger = logging.getLogger("TwitchDrops")

# systemd shows STATUS= on one line in `systemctl status`
_STATUS_SEP = " | "
_STATUS_MAX = 200


class Notifier:
    """Sends sd_notify messages to the socket systemd gave the service."""

    def __init__(self, address: str) -> None:
        if address.startswith("@"):
            # abstract socket namespace
            address = "\0" + address[1:]
        self._address = address
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Notifier | None:
        """The notifier for $NOTIFY_SOCKET, or None when systemd did not set it."""
        if environ is None:
            environ = os.environ
        address = environ.get("NOTIFY_SOCKET", "")
        if not address.startswith(("/", "@")) or not hasattr(socket, "AF_UNIX"):
            # not set, or a kind of socket we do not speak (vsock)
            return None
        try:
            return cls(address)
        except OSError:
            logger.debug("Cannot open the systemd notify socket", exc_info=True)
            return None

    def send(self, **fields: str) -> bool:
        """Send `KEY=value` lines, e.g. send(READY="1", STATUS="Idle")."""
        message = "\n".join(f"{key}={value}" for key, value in fields.items())
        try:
            self._sock.sendto(message.encode("utf8"), self._address)
        except OSError:
            # a lost status message must never stop the miner
            logger.debug("sd_notify failed", exc_info=True)
            return False
        return True

    def close(self) -> None:
        self._sock.close()


def status_text(gui: Any) -> str:
    """One line for `systemctl status`: a pending login, the drop, or the status bar."""
    login = gui.login
    if login.phase == "device_code" and login.device_code:
        code = login.device_code
        text = f"Login required: enter {code['user_code']} at {code['verification_uri']}"
    elif login.phase == "redirect_url" and login.awaiting:
        text = "Login required: open the web UI to finish the login"
    else:
        parts = [line.strip() for line in gui.tray.title.splitlines()[1:]]
        status = " ".join(gui.status.text.split())
        if status:
            parts.insert(0, status)
        text = _STATUS_SEP.join(part for part in parts if part) or "Running"
    if len(text) > _STATUS_MAX:
        text = text[: _STATUS_MAX - 3] + "..."
    return text


async def report_status(gui: Any, notifier: Notifier, interval: float = 5.0) -> None:
    """Keep STATUS= up to date until cancelled; sends only when the text changes."""
    last = None
    while True:
        try:
            text = status_text(gui)
        except Exception:
            logger.debug("Cannot build the systemd status", exc_info=True)
        else:
            if text != last and notifier.send(STATUS=text):
                last = text
        await asyncio.sleep(interval)


def journal_stream(stream: TextIO | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """True when the stream (stdout by default) is connected to the systemd journal.

    The journal adds its own timestamp to every line, so the miner can leave its out.
    """
    if environ is None:
        environ = os.environ
    if stream is None:
        stream = sys.stdout
    value = environ.get("JOURNAL_STREAM", "")
    device, _, inode = value.partition(":")
    if not device.isdigit() or not inode.isdigit() or stream is None:
        return False
    try:
        stat = os.fstat(stream.fileno())
    except (OSError, ValueError, AttributeError):
        return False
    return stat.st_dev == int(device) and stat.st_ino == int(inode)
