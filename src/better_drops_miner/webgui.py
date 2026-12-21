from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
import traceback
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, TYPE_CHECKING

from aiohttp import web
from yarl import URL

from .constants import (
    DUMP_PATH,
    MAX_WEBSOCKETS,
    WS_TOPICS_LIMIT,
    OUTPUT_FORMATTER,
    WINDOW_TITLE,
    CampaignOrder,
    ChannelOrder,
    GameSelection,
    State,
    WEB_DIR,
)
from .exceptions import ExitRequest
from .kick import KickApiError, import_session_token_from_browsers
from .selection import channel_key
from .translate import _
from .utils import task_wrapper

if TYPE_CHECKING:
    from collections import abc

    from .channel import Channel
    from .inventory import DropsCampaign, TimedDrop
    from .twitch import Twitch

logger = logging.getLogger("TwitchDrops")


def _local_time_str(dt: datetime) -> str:
    return str(dt.astimezone().replace(microsecond=0, tzinfo=None))


def _ts(dt: datetime) -> float:
    return dt.timestamp()


def _json_response(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


@dataclass
class LoginData:
    username: str
    password: str
    token: str


class StatusBar:
    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self.text: str = ""

    def update(self, text: str) -> None:
        self.text = text
        self._gui.queue_snapshot("status")

    def clear(self) -> None:
        self.update("")


class WebsocketStatus:
    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self.items: dict[int, dict[str, Any]] = {}

    def update(
        self, idx: int, status: str | None = None, topics: int | None = None
    ) -> None:
        if status is None and topics is None:
            raise TypeError("You need to provide at least one of: status, topics")
        entry = self.items.get(idx)
        if entry is None:
            entry = self.items[idx] = {
                "status": _("gui", "websocket", "disconnected"),
                "topics": 0,
            }
        if status is not None:
            entry["status"] = status
        if topics is not None:
            entry["topics"] = topics
        self._gui.queue_snapshot("websockets")

    def remove(self, idx: int) -> None:
        if idx in self.items:
            del self.items[idx]
            self._gui.queue_snapshot("websockets")

    def snapshot(self) -> list[dict[str, Any] | None]:
        result: list[dict[str, Any] | None] = []
        for idx in range(MAX_WEBSOCKETS):
            item = self.items.get(idx)
            if item is None:
                result.append(None)
            else:
                result.append(
                    {
                        "idx": idx,
                        "status": item["status"],
                        "topics": item["topics"],
                        "limit": WS_TOPICS_LIMIT,
                    }
                )
        return result


class LoginFlow:
    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self._confirm = asyncio.Event()
        self._submitted: LoginData | None = None
        self.status: str = _("gui", "login", "logged_out")
        self.user_id: int | None = None
        self.phase: str = "logged_out"
        self.mode: str | None = None
        self.awaiting: bool = False
        self.invalidate_enabled: bool = False
        self.fields: dict[str, str] = {"username": "", "password": "", "token": ""}
        self.error: str | None = None
        self.device_code: dict[str, Any] | None = None
        self.authorization: dict[str, Any] | None = None
        self._redirect_url: str | None = None

    def _publish(self) -> None:
        self._gui.queue_snapshot("login")

    def snapshot(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "user_id": self.user_id,
            "phase": self.phase,
            "mode": self.mode,
            "awaiting": self.awaiting,
            "invalidate_enabled": self.invalidate_enabled,
            "fields": dict(self.fields),
            "error": self.error,
            "device_code": self.device_code,
            "authorization": self.authorization,
        }

    def update(self, status: str, user_id: int | None) -> None:
        self.status = status
        self.user_id = user_id
        if user_id is not None:
            self.phase = "logged_in"
            self.mode = None
            self.awaiting = False
            self.error = None
            self.device_code = None
            self.authorization = None
        elif self.phase not in ("credentials", "redirect_url", "device_code"):
            self.phase = "checking"
        self._publish()

    def clear(self, login: bool = False, password: bool = False, token: bool = False) -> None:
        clear_all = not login and not password and not token
        if login or clear_all:
            self.fields["username"] = ""
        if password or clear_all:
            self.fields["password"] = ""
        if token or clear_all:
            self.fields["token"] = ""
        self._publish()

    def set_error(self, message: str | None) -> None:
        self.error = message
        self._publish()

    def set_invalidate_enabled(self, enabled: bool) -> None:
        if self.invalidate_enabled != enabled:
            self.invalidate_enabled = enabled
            self._publish()

    def submit_credentials(self, username: str, password: str, token: str) -> bool:
        if not (self.awaiting and self.mode == "credentials"):
            return False
        self.fields["username"] = str(username)
        self.fields["password"] = str(password)
        self.fields["token"] = str(token)
        self._submitted = LoginData(
            self.fields["username"], self.fields["password"], self.fields["token"]
        )
        self.error = None
        self._confirm.set()
        self._publish()
        return True

    async def ask_login(self) -> LoginData:
        self.mode = "credentials"
        self.phase = "credentials"
        self.awaiting = True
        self.error = None
        self._submitted = None
        self._confirm.clear()
        self._publish()
        self._gui.grab_attention(sound=False)
        while True:
            self._gui.print(_("gui", "login", "request"))
            try:
                await self._gui.coro_unless_closed(self._confirm.wait())
            finally:
                self._confirm.clear()
            data = self._submitted
            self._submitted = None
            if data is None:
                continue
            username = data.username.strip()
            # basic input data validation: 3-25 chars, ascii + underscores
            if not (
                3 <= len(username) <= 25 and re.match(r"^[a-zA-Z0-9_]+$", username)
            ):
                self.fields["username"] = ""
                self.error = "Invalid username: use 3-25 letters, digits or underscores."
                self._publish()
                continue
            if len(data.password) < 8:
                self.fields["password"] = ""
                self.error = "Invalid password: at least 8 characters required."
                self._publish()
                continue
            if data.token and len(data.token) < 6:
                self.fields["token"] = ""
                self.error = "Invalid 2FA code: at least 6 characters required."
                self._publish()
                continue
            self.awaiting = False
            self.phase = "checking"
            self.error = None
            self._publish()
            return LoginData(username, data.password, data.token.strip())

    def submit_redirect_url(self, redirect_url: str) -> bool:
        if not (self.awaiting and self.mode == "redirect_url"):
            return False
        self._redirect_url = str(redirect_url)
        self.error = None
        self._confirm.set()
        self._publish()
        return True

    async def ask_redirect_url(self, page_url: URL) -> str:
        self.mode = "redirect_url"
        self.phase = "redirect_url"
        self.awaiting = True
        self.status = _("gui", "login", "required")
        self.user_id = None
        self.device_code = None
        self._redirect_url = None
        self._confirm.clear()
        self.authorization = {
            "authorize_url": str(page_url),
            "verification_uri": str(page_url),
            "requested_at": time.time(),
        }
        self._publish()
        self._gui.grab_attention(sound=False)
        self._gui.print(
            "Authorize the miner in your browser, then copy the full address of "
            "the page you end up on and paste it into the login form."
        )
        while True:
            try:
                await self._gui.coro_unless_closed(self._confirm.wait())
            finally:
                self._confirm.clear()
            redirect_url = (self._redirect_url or "").strip()
            self._redirect_url = None
            if not redirect_url:
                continue
            if not re.search(r"(?:^|[#&?])access_token=([^&\s]+)", redirect_url):
                self.error = (
                    "No access token was found in the pasted URL. "
                    "Paste the full address you were redirected to."
                )
                self._publish()
                continue
            self.awaiting = False
            self.phase = "checking"
            self.error = None
            self._publish()
            return redirect_url

    async def ask_enter_code(self, page_url: URL, user_code: str) -> None:
        self.mode = "device_code"
        self.phase = "device_code"
        self.awaiting = False
        self.status = _("gui", "login", "required")
        self.user_id = None
        self.error = None
        self.device_code = {
            "verification_uri": str(page_url),
            "user_code": user_code,
            "requested_at": time.time(),
        }
        self._publish()
        self._gui.grab_attention(sound=False)
        self._gui.print(
            "Enter this code on Twitch's device activation page: "
            f"{user_code} ({page_url})"
        )


class CampaignProgress:
    ALMOST_DONE_SECONDS = 10

    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self._drop: TimedDrop | None = None
        self._seconds: int = 0
        self._timer_task: asyncio.Task[None] | None = None

    def _divmod(self, minutes: int) -> tuple[int, int]:
        if self._seconds < 60 and minutes > 0:
            minutes -= 1
        hours, minutes = divmod(max(0, minutes), 60)
        return (hours, minutes)

    def _time_text(self, minutes: int) -> str:
        dseconds = self._seconds % 60
        hours, minutes = self._divmod(minutes)
        return _("gui", "progress", "remaining").format(
            time=f"{hours:>2}:{minutes:02}:{dseconds:02}"
        )

    def _publish(self) -> None:
        self._gui.queue_snapshot("progress")

    async def _timer_loop(self) -> None:
        task = asyncio.current_task()
        try:
            self._seconds = 60
            self._publish()
            while self._seconds > 0:
                await asyncio.sleep(1)
                self._seconds -= 1
                self._publish()
        except asyncio.CancelledError:
            raise
        finally:
            if self._timer_task is task:
                self._timer_task = None
            self._publish()

    def start_timer(self) -> None:
        if self._timer_task is None:
            drop = self._drop
            if drop is None or drop.remaining_minutes <= 0:
                # Same behavior as the Tk GUI: an instant time update only.
                self._seconds = 60
                self._publish()
            else:
                self._timer_task = asyncio.create_task(self._timer_loop())

    def stop_timer(self) -> None:
        if self._timer_task is not None:
            task = self._timer_task
            self._timer_task = None
            task.cancel()

    def minute_almost_done(self) -> bool:
        return self._timer_task is None or self._seconds <= self.ALMOST_DONE_SECONDS

    def display(
        self, drop: TimedDrop | None, *, countdown: bool = True, subone: bool = False
    ) -> None:
        self._drop = drop
        self.stop_timer()
        if drop is None:
            self._seconds = 0
            self._publish()
            return
        if countdown:
            self.start_timer()
        elif subone:
            self._seconds = 0
            self._publish()
        else:
            self._seconds = 60
            self._publish()

    def snapshot(self) -> dict[str, Any]:
        drop = self._drop
        if drop is None:
            drop_minutes = 0
            campaign_minutes = 0
            drop_data: dict[str, Any] = {
                "rewards": "...",
                "progress": 0.0,
                "percentage": "-%",
                "remaining_minutes": 0,
                "remaining_text": self._time_text(0),
            }
            campaign_data: dict[str, Any] = {
                "name": "...",
                "game": "...",
                "progress": 0.0,
                "percentage": "-%",
                "percentage_full": "-%",
                "remaining_minutes": 0,
                "remaining_text": self._time_text(0),
            }
            return {
                "active": False,
                "drop_id": None,
                "campaign_id": None,
                "seconds": self._seconds,
                "drop": drop_data,
                "campaign": campaign_data,
            }
        campaign = drop.campaign
        drop_minutes = drop.remaining_minutes
        campaign_minutes = campaign.remaining_minutes
        drop_data = {
            "rewards": drop.rewards_text(),
            "progress": drop.progress,
            "percentage": f"{drop.progress:6.1%}",
            "remaining_minutes": drop_minutes,
            "remaining_text": self._time_text(drop_minutes),
        }
        campaign_data = {
            "name": campaign.name,
            "game": campaign.game.name,
            "progress": campaign.progress,
            "percentage": f"{campaign.progress:6.1%}",
            "percentage_full": (
                f"{campaign.progress:6.1%} "
                f"({campaign.claimed_drops}/{campaign.total_drops})"
            ),
            "remaining_minutes": campaign_minutes,
            "remaining_text": self._time_text(campaign_minutes),
        }
        return {
            "active": True,
            "drop_id": drop.id,
            "campaign_id": campaign.id,
            "seconds": self._seconds,
            "drop": drop_data,
            "campaign": campaign_data,
        }


class ConsoleOutput:
    MAX_LOGS = 2000

    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self.logs: deque[dict[str, Any]] = deque(maxlen=self.MAX_LOGS)
        self._seq: int = 0
        # also write the miner's messages to stdout (set by the entrypoint)
        self.echo: bool = False
        # the systemd journal stamps every line itself
        self.echo_timestamps: bool = True

    def print(self, message: str, *, echo: bool = True) -> None:
        stamp = datetime.now().strftime("%X")
        text = message
        if "\n" in text:
            text = text.replace("\n", f"\n{stamp}: ")
        self._seq += 1
        entry = {"id": self._seq, "time": stamp, "text": f"{stamp}: {text}"}
        self.logs.append(entry)
        self._gui.publish_now("log", entry)
        if echo and self.echo:
            # A closed or broken stdout must never stop the miner.
            with suppress(Exception):
                print(
                    entry["text"] if self.echo_timestamps else message,
                    file=sys.stdout,
                    flush=True,
                )

    def snapshot(self) -> list[dict[str, Any]]:
        return list(self.logs)


class _WebOutputHandler(logging.Handler):
    def __init__(self, output: ConsoleOutput):
        super().__init__()
        self._output = output

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # log records reach the console through the logging handlers already
            self._output.print(self.format(record), echo=False)
        except Exception:
            self.handleError(record)


class ChannelList:
    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self._channel_map: dict[str, Channel] = {}
        self._selection: str | None = None
        self._watching: str | None = None

    def _publish(self) -> None:
        self._gui.queue_snapshot("channels")

    def clear_watching(self) -> None:
        if self._watching is not None:
            self._watching = None
            self._publish()

    def set_watching(self, channel: Channel) -> None:
        self._watching = channel.iid
        self._publish()

    def get_selection(self) -> Channel | None:
        if self._selection is None:
            return None
        return self._channel_map.get(self._selection)

    def clear_selection(self) -> None:
        if self._selection is not None:
            self._selection = None
            self._publish()

    def select(self, channel_id: str | int) -> Channel | None:
        iid = str(channel_id)
        channel = self._channel_map.get(iid)
        if channel is None:
            return None
        self._selection = iid
        self._publish()
        return channel

    def clear(self) -> None:
        self._channel_map.clear()
        self._selection = None
        self._watching = None
        self._publish()

    def display(self, channel: Channel, *, add: bool = False) -> None:
        iid = channel.iid
        if not add and iid not in self._channel_map:
            return
        self._channel_map[iid] = channel
        self._publish()

    def remove(self, channel: Channel) -> None:
        iid = channel.iid
        if self._channel_map.pop(iid, None) is not None:
            if self._selection == iid:
                self._selection = None
            if self._watching == iid:
                self._watching = None
            self._publish()

    @staticmethod
    def _channel_status(channel: Channel) -> tuple[str, str]:
        if channel.online:
            return "online", _("gui", "channels", "online")
        elif channel.pending_online:
            return "pending", _("gui", "channels", "pending")
        else:
            return "offline", _("gui", "channels", "offline")

    def snapshot(self) -> dict[str, Any]:
        selected = self._selection if self._selection in self._channel_map else None
        watching = self._watching if self._watching in self._channel_map else None
        items: list[dict[str, Any]] = []
        for iid, channel in self._channel_map.items():
            status, status_text = self._channel_status(channel)
            game = channel.game
            items.append(
                {
                    "id": iid,
                    "platform": "twitch",
                    "login": getattr(channel, "login", channel._login),
                    "name": channel.name,
                    "url": str(channel.url),
                    "status": status,
                    "status_text": status_text,
                    "game": str(game) if game is not None else "",
                    "drops_enabled": bool(channel.drops_enabled),
                    "viewers": channel.viewers,
                    "acl_based": bool(channel.acl_based),
                    "watching": watching == iid,
                    "selected": selected == iid,
                }
            )
        return {"list": items, "selected": selected, "watching": watching, "count": len(items)}


class InventoryOverview:
    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self._campaigns: dict[str, DropsCampaign] = {}

    def _publish(self) -> None:
        self._gui.queue_snapshot("inventory")

    def clear(self) -> None:
        self._campaigns.clear()
        self._publish()

    async def add_campaign(self, campaign: DropsCampaign) -> None:
        self._campaigns[campaign.id] = campaign
        self._publish()
        # Keep the interface async without any I/O work: the web UI loads
        # images directly from the CDN in the browser.
        await asyncio.sleep(0)

    def update_drop(self, drop: TimedDrop) -> None:
        if drop.campaign.id in self._campaigns:
            self._publish()

    def refresh(self) -> None:
        self._publish()

    @staticmethod
    def _campaign_status(campaign: DropsCampaign) -> tuple[str, str, str]:
        if campaign.active:
            return "active", _("gui", "inventory", "status", "active"), "green"
        elif campaign.upcoming:
            return "upcoming", _("gui", "inventory", "status", "upcoming"), "goldenrod"
        else:
            return "expired", _("gui", "inventory", "status", "expired"), "red"

    @staticmethod
    def _drop_progress(drop: TimedDrop) -> dict[str, Any]:
        campaign = drop.campaign
        progress_text: str
        color: str = ""
        code: str
        if drop.is_claimed:
            code = "claimed"
            color = "green"
            progress_text = _("gui", "inventory", "status", "claimed")
        elif drop.can_claim:
            code = "ready_to_claim"
            color = "goldenrod"
            progress_text = _("gui", "inventory", "status", "ready_to_claim")
        elif drop.current_minutes or drop.can_earn():
            code = "in_progress"
            progress_text = _("gui", "inventory", "percent_progress").format(
                percent=f"{drop.progress:3.1%}",
                minutes=drop.required_minutes,
            )
            if drop.ends_at < campaign.ends_at:
                progress_text += "\n" + _("gui", "inventory", "ends").format(
                    time=_local_time_str(drop.ends_at)
                )
        else:
            code = "not_started"
            if drop.required_minutes > 0:
                progress_text = _("gui", "inventory", "minutes_progress").format(
                    minutes=drop.required_minutes
                )
            else:
                progress_text = ""
            if datetime.now(timezone.utc) < drop.starts_at and drop.starts_at > campaign.starts_at:
                progress_text += "\n" + _("gui", "inventory", "starts").format(
                    time=_local_time_str(drop.starts_at)
                )
            elif drop.ends_at < campaign.ends_at:
                progress_text += "\n" + _("gui", "inventory", "ends").format(
                    time=_local_time_str(drop.ends_at)
                )
        return {
            "id": drop.id,
            "name": drop.name,
            "rewards_text": drop.rewards_text(),
            "starts_at": _ts(drop.starts_at),
            "ends_at": _ts(drop.ends_at),
            "current_minutes": drop.current_minutes,
            "required_minutes": drop.required_minutes,
            "remaining_minutes": drop.remaining_minutes,
            "progress": drop.progress,
            "is_claimed": bool(drop.is_claimed),
            "can_claim": bool(drop.can_claim),
            "can_earn": bool(drop.can_earn()),
            "progress_text": progress_text,
            "progress_color": color,
            "progress_code": code,
            "benefits": [
                {
                    "id": benefit.id,
                    "name": benefit.name,
                    "type": benefit.type.value,
                    "image_url": str(benefit.image_url),
                }
                for benefit in drop.benefits
            ],
        }

    @classmethod
    def _campaign_snapshot(cls, campaign: DropsCampaign) -> dict[str, Any]:
        status, status_text, status_color = cls._campaign_status(campaign)
        acl = campaign.allowed_channels
        if acl:
            if len(acl) <= 5:
                allowed_names = [ch.name for ch in acl]
            else:
                allowed_names = [ch.name for ch in acl[:4]]
                allowed_names.append(
                    _("gui", "inventory", "and_more").format(amount=len(acl) - 4)
                )
        else:
            allowed_names = []
        return {
            "id": campaign.id,
            "name": campaign.name,
            "game": {"id": campaign.game.id, "name": campaign.game.name},
            "image_url": str(campaign.image_url),
            "starts_at": _ts(campaign.starts_at),
            "ends_at": _ts(campaign.ends_at),
            "linked": bool(campaign.linked),
            "eligible": bool(campaign.eligible),
            "link_url": campaign.link_url,
            "status": status,
            "status_text": status_text,
            "status_color": status_color,
            "active": bool(campaign.active),
            "upcoming": bool(campaign.upcoming),
            "expired": bool(campaign.expired),
            "finished": bool(campaign.finished),
            "has_badge_or_emote": bool(campaign.has_badge_or_emote),
            "progress": campaign.progress,
            "claimed_drops": campaign.claimed_drops,
            "total_drops": campaign.total_drops,
            "remaining_drops": campaign.remaining_drops,
            "required_minutes": campaign.required_minutes,
            "remaining_minutes": campaign.remaining_minutes,
            "allowed_channels": allowed_names,
            "drops": [cls._drop_progress(drop) for drop in campaign.drops],
        }

    def snapshot(self) -> list[dict[str, Any]]:
        return [self._campaign_snapshot(campaign) for campaign in self._campaigns.values()]


class Tray:
    ALLOWED_STATES = ("pickaxe", "active", "idle", "error", "maint")

    def __init__(self, gui: HeadlessGUI):
        self._gui = gui
        self.icon_state: str = "pickaxe"
        self.title: str = WINDOW_TITLE
        self.notifications: deque[dict[str, Any]] = deque(maxlen=50)
        self._notif_seq: int = 0
        # a real tray icon (--tray) listens here: ("state", None) or ("notification", entry)
        self.listener: Callable[[str, dict[str, Any] | None], None] | None = None

    def _emit(self, kind: str, entry: dict[str, Any] | None = None) -> None:
        if (listener := self.listener) is not None:
            try:
                listener(kind, entry)
            except Exception:
                logger.debug("Tray listener failed", exc_info=True)

    def _shorten(self, text: str, by_len: int, min_len: int) -> str:
        if (text_len := len(text)) <= min_len + 3 or by_len <= 0:
            return text
        return text[:-min(by_len + 3, text_len - min_len)] + "..."

    def get_title(self, drop: TimedDrop | None) -> str:
        if drop is None:
            return WINDOW_TITLE
        campaign = drop.campaign
        parts = [
            f"{WINDOW_TITLE}\n",
            f"{campaign.game.name}\n",
            drop.rewards_text(),
            f" {drop.progress:.1%} ({campaign.claimed_drops}/{campaign.total_drops})",
        ]
        min_len = 30
        max_len = 127
        missing_len = len("".join(parts)) - max_len
        if missing_len > 0:
            parts[2] = self._shorten(parts[2], missing_len, min_len)
            missing_len = len("".join(parts)) - max_len
        if missing_len > 0:
            parts[1] = self._shorten(parts[1], missing_len, min_len)
            missing_len = len("".join(parts)) - max_len
        if missing_len > 0:
            return f"{WINDOW_TITLE}\n{campaign.game.name}"
        return "".join(parts)

    def update_title(self, drop: TimedDrop | None) -> None:
        try:
            self.title = self.get_title(drop)
        except Exception:
            self.title = WINDOW_TITLE
        self._gui.queue_snapshot("process")
        self._emit("state")

    def change_icon(self, state: str) -> None:
        if state not in self.ALLOWED_STATES:
            raise ValueError("Invalid icon state")
        self.icon_state = state
        self._gui.queue_snapshot("process")
        self._emit("state")

    def restore(self) -> None:
        # No tray exists in the headless version.
        pass

    def notify(
        self, message: str, title: str | None = None, duration: float = 10
    ) -> asyncio.Task[None] | None:
        if not self._gui._twitch.settings.claim_notifications:
            return None
        self._notif_seq += 1
        entry = {
            "id": self._notif_seq,
            "time": datetime.now().isoformat(timespec="seconds"),
            "title": title or _("gui", "tray", "notification_title"),
            "message": message,
            "duration": duration,
        }
        self.notifications.append(entry)
        self._gui.publish_now("notification", entry)
        self._emit("notification", entry)
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "icon": self.icon_state,
            "title": self.title,
            "notifications": list(self.notifications)[-10:],
        }


class HeadlessGUI:
    def __init__(self, twitch: Twitch):
        self._twitch = twitch
        self._close_requested = asyncio.Event()
        self._running = False
        self._server_task: asyncio.Task[None] | None = None
        self._server_ready = asyncio.Event()
        self._server_stop = asyncio.Event()
        self._server_error: BaseException | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._subscribers: set[asyncio.Queue[str | None]] = set()
        self._dirty_kinds: set[str] = set()
        self._flush_task: asyncio.Task[None] | None = None
        self._game_names: set[str] = set()
        self._fatal_error: str | None = None
        self._invalidate_task: asyncio.Task[None] | None = None
        self._last_state_name: str = "IDLE"
        # debug dump requested from the web UI
        self._dump_pending: bool = False
        self._dump_written_at: float | None = None
        self.host: str = getattr(twitch.settings, "web_host", "127.0.0.1")
        self.port: int = int(getattr(twitch.settings, "web_port", 8080))
        self.bound_port: int = self.port

        self.status = StatusBar(self)
        self.websockets = WebsocketStatus(self)
        self.login = LoginFlow(self)
        self.progress = CampaignProgress(self)
        self.output = ConsoleOutput(self)
        self.channels = ChannelList(self)
        self.inv = InventoryOverview(self)
        self.tray = Tray(self)

        # Simple compatibility shim for code that still pokes at gui.help.
        class _HelpShim:
            def __init__(shim_self):
                shim_self._invalidate_button = type(
                    "ButtonShim",
                    (),
                    {"config": lambda button_self, **kwargs: None},
                )()

        self.help = _HelpShim()  # type: ignore[assignment]

        # Register logging handler.
        self._handler = _WebOutputHandler(self.output)
        self._handler.setFormatter(OUTPUT_FORMATTER)
        logger.addHandler(self._handler)
        if (logging_level := logger.getEffectiveLevel()) < logging.ERROR:
            self.print(f"Logging level: {logging.getLevelName(logging_level)}")
        if load_warning := getattr(twitch.settings, "load_warning", None):
            self.print(f"Warning: {load_warning}")

    # ------------------------------------------------------------------
    # Engine-facing interface
    # ------------------------------------------------------------------
    @property
    def close_requested(self) -> bool:
        return self._close_requested.is_set()

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._server_task is not None and not self._server_task.done():
            return
        self._running = True
        self._server_stop.clear()
        self._server_ready.clear()
        self._server_error = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._server_task = loop.create_task(self._serve_web())

    async def ensure_started(self) -> None:
        self.start()
        if self._server_ready.is_set():
            return
        if self._server_error is not None:
            raise self._server_error
        if self._server_task is None:
            raise RuntimeError("Web server could not be started")
        ready_task = asyncio.create_task(self._server_ready.wait())
        try:
            await asyncio.wait(
                {ready_task, self._server_task}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if not ready_task.done():
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
        if self._server_ready.is_set():
            return
        if self._server_error is not None:
            raise self._server_error
        if self._server_task.done():
            exc = self._server_task.exception()
            raise exc or RuntimeError("Web server stopped before it was ready")

    def url(self) -> str:
        host = self.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.bound_port}"

    def close(self, *args: Any) -> int:
        self._close_requested.set()
        self._twitch.close()
        self.queue_snapshot("process")
        return 0

    async def wait_until_closed(self) -> None:
        await self._close_requested.wait()

    async def coro_unless_closed(self, coro: abc.Awaitable[Any]) -> Any:
        if self._close_requested.is_set():
            close_method = getattr(coro, "close", None)
            if callable(close_method):
                with suppress(Exception):
                    close_method()
            raise ExitRequest()
        task = asyncio.ensure_future(coro)
        close_task = asyncio.ensure_future(self._close_requested.wait())
        try:
            done, pending = await asyncio.wait(
                {task, close_task}, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            task.cancel()
            close_task.cancel()
            await asyncio.gather(task, close_task, return_exceptions=True)
            raise
        for pending_task in pending:
            pending_task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._close_requested.is_set():
            if task.done() and not task.cancelled() and task.exception() is None:
                result = task.result()
                release = getattr(result, "release", None)
                if callable(release):
                    with suppress(Exception):
                        release()
            raise ExitRequest()
        return await task

    def prevent_close(self) -> None:
        self._close_requested.clear()
        self.queue_snapshot("process")

    def save(self, *, force: bool = False) -> None:
        # No image cache to persist in the headless version.
        pass

    def grab_attention(self, *, sound: bool = True) -> None:
        self.publish_now("attention", {"sound": bool(sound)})

    def set_games(self, games: set[Any]) -> None:
        self._game_names.update(game.name for game in games)
        self.queue_snapshot("settings")

    def display_drop(
        self, drop: TimedDrop, *, countdown: bool = True, subone: bool = False
    ) -> None:
        self.progress.display(drop, countdown=countdown, subone=subone)
        self.tray.update_title(drop)

    def clear_drop(self) -> None:
        self.progress.display(None)
        self.tray.update_title(None)

    def print(self, message: str) -> None:
        self.output.print(message)

    def set_invalidate_enabled(self, enabled: bool) -> None:
        self.login.set_invalidate_enabled(enabled)

    def dump_started(self) -> None:
        self._dump_pending = True
        self.queue_snapshot("process")

    def dump_written(self) -> None:
        self._dump_pending = False
        self._dump_written_at = time.time()
        self.print(f"Dump written to {DUMP_PATH}")
        self.queue_snapshot("process")

    def _dump_snapshot(self) -> dict[str, Any]:
        try:
            size: int | None = DUMP_PATH.stat().st_size
        except OSError:
            size = None
        return {
            "pending": self._dump_pending,
            "written_at": self._dump_written_at,
            "path": str(DUMP_PATH),
            "size": size,
        }

    @property
    def fatal_error(self) -> str | None:
        return self._fatal_error

    def report_fatal_error(self, exc: BaseException) -> None:
        self._fatal_error = "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        )
        self.print(f"Fatal error: {type(exc).__name__}: {exc}")
        self.queue_snapshot("process")

    def apply_theme(self, dark: bool) -> None:
        # The web UI reads the dark_mode setting directly.
        pass

    def stop(self) -> None:
        self.progress.stop_timer()
        self._server_stop.set()

    def _close_subscribers(self) -> None:
        for queue in list(self._subscribers):
            try:
                if queue.full():
                    with suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    async def stop_server(self) -> None:
        self.progress.stop_timer()
        self._close_subscribers()
        self._server_stop.set()
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
            with suppress(BaseException):
                await asyncio.gather(self._flush_task, return_exceptions=True)
            self._flush_task = None
        task = self._server_task
        self._server_task = None
        if task is not None:
            if not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    task.cancel()
                    with suppress(BaseException):
                        await asyncio.gather(task, return_exceptions=True)
                except Exception:
                    with suppress(Exception):
                        await asyncio.gather(task, return_exceptions=True)
            else:
                with suppress(Exception):
                    await asyncio.gather(task, return_exceptions=True)
        self._running = False

    def close_window(self) -> None:
        self.tray.change_icon(self.tray.icon_state)
        with suppress(Exception):
            logger.removeHandler(self._handler)

    # ------------------------------------------------------------------
    # Snapshots and event publishing
    # ------------------------------------------------------------------
    def _state_name(self) -> str:
        state = getattr(self._twitch, "_state", None)
        if isinstance(state, State):
            self._last_state_name = state.name
        return self._last_state_name

    def _selection_options(self) -> list[dict[str, str]]:
        return [
            {"value": GameSelection.SELECTED.value, "label": "Only selected games"},
            {
                "value": GameSelection.ALL_EXCEPT_EXCLUDED.value,
                "label": "All games except excluded",
            },
        ]

    def _order_options(self) -> list[dict[str, str]]:
        return [
            {"value": CampaignOrder.AS_LISTED.value, "label": "As listed"},
            {
                "value": CampaignOrder.ENDING_SOONEST.value,
                "label": _("gui", "settings", "priority_modes", "ending_soonest"),
            },
            {
                "value": CampaignOrder.LOW_AVAILABILITY.value,
                "label": _("gui", "settings", "priority_modes", "low_availability"),
            },
        ]

    def _channel_order_options(self) -> list[dict[str, str]]:
        return [
            {"value": ChannelOrder.MOST_VIEWERS.value, "label": "Favourites, then most viewers"},
            {
                "value": ChannelOrder.FEWEST_VIEWERS.value,
                "label": "Favourites, then fewest viewers",
            },
        ]

    def _settings_snapshot(self) -> dict[str, Any]:
        settings = self._twitch.settings
        return {
            "proxy": str(settings.proxy),
            "language": settings.language,
            "dark_mode": bool(settings.dark_mode),
            "exclude": sorted(settings.exclude),
            "priority": list(settings.priority),
            "game_selection": settings.game_selection.value,
            "game_selections": self._selection_options(),
            "campaign_order": settings.campaign_order.value,
            "campaign_orders": self._order_options(),
            "favourite_channels": list(settings.favourite_channels),
            "blocked_channels": sorted(settings.blocked_channels, key=str.casefold),
            "favourites_only": bool(settings.favourites_only),
            "channel_order": settings.channel_order.value,
            "channel_orders": self._channel_order_options(),
            "claim_notifications": bool(settings.claim_notifications),
            "enable_badges_emotes": bool(settings.enable_badges_emotes),
            "available_drops_check": bool(settings.available_drops_check),
            "kick_enabled": bool(settings.kick_enabled),
            "kick_has_token": bool(settings.kick_session_token),
            "twitch_enabled": bool(settings.twitch_enabled),
            "games": sorted(self._game_names),
            "languages": list(_.languages),
            "labels": self._labels(),
        }

    def _labels(self) -> dict[str, Any]:
        return {
            "gui": {
                "output": _("gui", "output"),
                "status": {
                    "name": _("gui", "status", "name"),
                    "idle": _("gui", "status", "idle"),
                    "exiting": _("gui", "status", "exiting"),
                    "terminated": _("gui", "status", "terminated"),
                    "cleanup": _("gui", "status", "cleanup"),
                    "gathering": _("gui", "status", "gathering"),
                    "switching": _("gui", "status", "switching"),
                    "fetching_inventory": _("gui", "status", "fetching_inventory"),
                    "fetching_campaigns": _("gui", "status", "fetching_campaigns"),
                    "adding_campaigns": _("gui", "status", "adding_campaigns"),
                },
                "tabs": {
                    "main": _("gui", "tabs", "main"),
                    "inventory": _("gui", "tabs", "inventory"),
                    "settings": _("gui", "tabs", "settings"),
                    "help": _("gui", "tabs", "help"),
                },
                "tray": {
                    "notification_title": _("gui", "tray", "notification_title"),
                    "minimize": _("gui", "tray", "minimize"),
                    "show": _("gui", "tray", "show"),
                    "quit": _("gui", "tray", "quit"),
                },
                "login": {
                    "name": _("gui", "login", "name"),
                    "labels": _("gui", "login", "labels"),
                    "logging_in": _("gui", "login", "logging_in"),
                    "logged_in": _("gui", "login", "logged_in"),
                    "logged_out": _("gui", "login", "logged_out"),
                    "request": _("gui", "login", "request"),
                    "required": _("gui", "login", "required"),
                    "username": _("gui", "login", "username"),
                    "password": _("gui", "login", "password"),
                    "twofa_code": _("gui", "login", "twofa_code"),
                    "button": _("gui", "login", "button"),
                },
                "websocket": {
                    "name": _("gui", "websocket", "name"),
                    "websocket": _("gui", "websocket", "websocket"),
                    "initializing": _("gui", "websocket", "initializing"),
                    "connected": _("gui", "websocket", "connected"),
                    "disconnected": _("gui", "websocket", "disconnected"),
                    "connecting": _("gui", "websocket", "connecting"),
                    "disconnecting": _("gui", "websocket", "disconnecting"),
                    "reconnecting": _("gui", "websocket", "reconnecting"),
                },
                "progress": {
                    "name": _("gui", "progress", "name"),
                    "drop": _("gui", "progress", "drop"),
                    "game": _("gui", "progress", "game"),
                    "campaign": _("gui", "progress", "campaign"),
                    "remaining": _("gui", "progress", "remaining"),
                    "drop_progress": _("gui", "progress", "drop_progress"),
                    "campaign_progress": _("gui", "progress", "campaign_progress"),
                },
                "channels": {
                    "name": _("gui", "channels", "name"),
                    "switch": _("gui", "channels", "switch"),
                    "online": _("gui", "channels", "online"),
                    "pending": _("gui", "channels", "pending"),
                    "offline": _("gui", "channels", "offline"),
                    "headings": {
                        "channel": _("gui", "channels", "headings", "channel"),
                        "status": _("gui", "channels", "headings", "status"),
                        "game": _("gui", "channels", "headings", "game"),
                        "viewers": _("gui", "channels", "headings", "viewers"),
                    },
                },
                "inventory": {
                    "filter": {
                        "name": _("gui", "inventory", "filter", "name"),
                        "show": _("gui", "inventory", "filter", "show"),
                        "not_linked": _("gui", "inventory", "filter", "not_linked"),
                        "upcoming": _("gui", "inventory", "filter", "upcoming"),
                        "expired": _("gui", "inventory", "filter", "expired"),
                        "excluded": _("gui", "inventory", "filter", "excluded"),
                        "finished": _("gui", "inventory", "filter", "finished"),
                        "refresh": _("gui", "inventory", "filter", "refresh"),
                    },
                    "status": {
                        "linked": _("gui", "inventory", "status", "linked"),
                        "not_linked": _("gui", "inventory", "status", "not_linked"),
                        "active": _("gui", "inventory", "status", "active"),
                        "upcoming": _("gui", "inventory", "status", "upcoming"),
                        "expired": _("gui", "inventory", "status", "expired"),
                        "claimed": _("gui", "inventory", "status", "claimed"),
                        "ready_to_claim": _("gui", "inventory", "status", "ready_to_claim"),
                    },
                    "starts": _("gui", "inventory", "starts"),
                    "ends": _("gui", "inventory", "ends"),
                    "allowed_channels": _("gui", "inventory", "allowed_channels"),
                    "all_channels": _("gui", "inventory", "all_channels"),
                    "and_more": _("gui", "inventory", "and_more"),
                    "percent_progress": _("gui", "inventory", "percent_progress"),
                    "minutes_progress": _("gui", "inventory", "minutes_progress"),
                },
                "settings": {
                    "general": {
                        "name": _("gui", "settings", "general", "name"),
                        "dark_mode": _("gui", "settings", "general", "dark_mode"),
                        "proxy": _("gui", "settings", "general", "proxy"),
                    },
                    "advanced": {
                        "name": _("gui", "settings", "advanced", "name"),
                        "warning": _("gui", "settings", "advanced", "warning"),
                        "warning_text": _("gui", "settings", "advanced", "warning_text"),
                        "enable_badges_emotes": _(
                            "gui", "settings", "advanced", "enable_badges_emotes"
                        ),
                        "available_drops_check": _(
                            "gui", "settings", "advanced", "available_drops_check"
                        ),
                    },
                    "priority_modes": {
                        "priority_only": _(
                            "gui", "settings", "priority_modes", "priority_only"
                        ),
                        "ending_soonest": _(
                            "gui", "settings", "priority_modes", "ending_soonest"
                        ),
                        "low_availability": _(
                            "gui", "settings", "priority_modes", "low_availability"
                        ),
                    },
                    "game_name": _("gui", "settings", "game_name"),
                    "priority": _("gui", "settings", "priority"),
                    "exclude": _("gui", "settings", "exclude"),
                    "reload": _("gui", "settings", "reload"),
                    "reload_text": _("gui", "settings", "reload_text"),
                },
                "help": {
                    "links": {
                        "name": _("gui", "help", "links", "name"),
                        "inventory": _("gui", "help", "links", "inventory"),
                        "campaigns": _("gui", "help", "links", "campaigns"),
                    },
                    "how_it_works": _("gui", "help", "how_it_works"),
                    "how_it_works_text": _("gui", "help", "how_it_works_text"),
                    "getting_started": _("gui", "help", "getting_started"),
                    "getting_started_text": _("gui", "help", "getting_started_text"),
                    "invalidate": {
                        "button": _("gui", "help", "invalidate", "button"),
                        "text": _("gui", "help", "invalidate", "text"),
                    },
                },
            },
            "error": {
                "captcha": _("error", "captcha"),
                "site_down": _("error", "site_down"),
                "no_connection": _("error", "no_connection"),
            },
        }

    def _process_snapshot(self) -> dict[str, Any]:
        return {
            "icon": self.tray.icon_state,
            "window_title": self.tray.title,
            "close_requested": self.close_requested,
            "state": self._state_name(),
            "fatal_error": self._fatal_error,
            "invalidate_enabled": self.login.invalidate_enabled,
            "dump": self._dump_snapshot(),
        }

    def _snapshot_for(self, kind: str) -> Any:
        if kind == "status":
            return {"text": self.status.text}
        if kind == "login":
            return self.login.snapshot()
        if kind == "progress":
            return self.progress.snapshot()
        if kind == "websockets":
            return self.websockets.snapshot()
        if kind == "channels":
            return self.channels.snapshot()
        if kind == "inventory":
            return self.inv.snapshot()
        if kind == "settings":
            return self._settings_snapshot()
        if kind == "process":
            return self._process_snapshot()
        if kind == "kick":
            kick = getattr(self._twitch, "kick", None)
            if kick is not None:
                return kick.snapshot()
            return {
                "enabled": False,
                "has_token": False,
                "status": "Disabled",
                "error": None,
                "current_campaign_id": None,
                "current_channel": None,
                "watching_since": None,
                "watcher": None,
                "channels": [],
                "campaigns": [],
            }
        raise KeyError(kind)

    def full_state(self) -> dict[str, Any]:
        from .version import __version__

        settings_snapshot = self._settings_snapshot()
        return {
            "version": __version__,
            "now": time.time(),
            "status": self.status.text,
            "process": self._process_snapshot(),
            "login": self.login.snapshot(),
            "progress": self.progress.snapshot(),
            "websockets": self.websockets.snapshot(),
            "channels": self.channels.snapshot(),
            "inventory": self.inv.snapshot(),
            "kick": self._snapshot_for("kick"),
            "settings": settings_snapshot,
            "logs": self.output.snapshot(),
            "notifications": list(self.tray.notifications)[-10:],
        }

    def queue_snapshot(self, kind: str) -> None:
        self._dirty_kinds.add(kind)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        try:
            while self._dirty_kinds:
                await asyncio.sleep(0.05)
                kinds = list(self._dirty_kinds)
                self._dirty_kinds.clear()
                for kind in kinds:
                    if not self._subscribers:
                        continue
                    try:
                        self.publish_now(kind, self._snapshot_for(kind))
                    except Exception:
                        logger.exception(f"Failed to publish state snapshot: {kind}")
        finally:
            self._flush_task = None

    def publish_now(self, kind: str, data: Any) -> None:
        if not self._subscribers:
            return
        try:
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
        except Exception:
            logger.exception(f"Failed to serialize event: {kind}")
            return
        message = f"event: {kind}\ndata: {payload}\n\n"
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
                with suppress(asyncio.QueueFull):
                    queue.put_nowait(message)

    # ------------------------------------------------------------------
    # Settings mutations
    # ------------------------------------------------------------------
    def update_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError("Settings payload must be an object")
        settings = self._twitch.settings
        changed = False
        language_changed = False
        proxy_changed = False
        kick_changed = False
        twitch_enabled_changed = False
        # Settings that are only read when the miner (re)builds its target
        # list. Changing one used to require pressing Reload by hand; now the
        # same inventory refetch the button triggered runs automatically.
        reload_changed = False

        if "proxy" in data:
            raw = str(data["proxy"] if data["proxy"] is not None else "").strip()
            if raw:
                url = URL(raw)
                if url.host is None or url.port is None:
                    raise ValueError(
                        "Invalid proxy URL. Expected format: http://host:port "
                        "(credentials optional)."
                    )
            else:
                url = URL()
            if settings.proxy != url:
                settings.proxy = url
                changed = True
                proxy_changed = True

        if "kick_session_token" in data:
            raw_token = str(data["kick_session_token"] or "").strip()
            match = re.search(r"session_token=([^;\s]+)", raw_token)
            if match is not None:
                token = match.group(1)
            elif not raw_token:
                token = ""
            elif ";" in raw_token or any(c.isspace() for c in raw_token):
                raise ValueError(
                    "Could not find a session_token cookie in the pasted value"
                )
            else:
                token = raw_token
            if settings.kick_session_token != token:
                settings.kick_session_token = token
                changed = True
                kick_changed = True

        if "language" in data:
            language = str(data["language"])
            if language not in list(_.languages):
                raise ValueError(f"Unsupported language: {language}")
            if settings.language != language:
                settings.language = language
                try:
                    _.set_language(language)
                except ValueError as exc:
                    raise ValueError(str(exc)) from exc
                changed = True
                language_changed = True

        for key in (
            "dark_mode",
            "claim_notifications",
            "enable_badges_emotes",
            "available_drops_check",
            "kick_enabled",
            "twitch_enabled",
            "favourites_only",
        ):
            if key in data:
                value = bool(data[key]) if not isinstance(data[key], str) else (
                    data[key].strip().lower() in ("1", "true", "yes", "on")
                )
                if getattr(settings, key) != value:
                    setattr(settings, key, value)
                    changed = True
                    if key in (
                        "enable_badges_emotes", "available_drops_check", "favourites_only"
                    ):
                        reload_changed = True
                    if key == "kick_enabled":
                        kick_changed = True
                    if key == "twitch_enabled":
                        twitch_enabled_changed = True

        if "priority" in data:
            raw_priority = data["priority"]
            if not isinstance(raw_priority, list):
                raise ValueError("priority must be a list of game names")
            priority: list[str] = []
            seen: set[str] = set()
            for item in raw_priority:
                name = str(item).strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                priority.append(name)
            if settings.priority != priority:
                settings.priority[:] = priority
                settings.alter()
                changed = True
                reload_changed = True

        if "exclude" in data:
            raw_exclude = data["exclude"]
            if not isinstance(raw_exclude, list):
                raise ValueError("exclude must be a list of game names")
            exclude = {str(item).strip() for item in raw_exclude if str(item).strip()}
            if settings.exclude != exclude:
                settings.exclude = exclude
                changed = True
                reload_changed = True

        if "favourite_channels" in data:
            favourites = self._channel_names(data["favourite_channels"], "favourite_channels")
            if settings.favourite_channels != favourites:
                settings.favourite_channels[:] = favourites
                settings.alter()
                changed = True
                reload_changed = True

        if "blocked_channels" in data:
            blocked = set(self._channel_names(data["blocked_channels"], "blocked_channels"))
            if settings.blocked_channels != blocked:
                settings.blocked_channels = blocked
                changed = True
                reload_changed = True

        if "channel_order" in data:
            channel_order = self._parse_enum(ChannelOrder, data["channel_order"], "channel_order")
            if settings.channel_order is not channel_order:
                settings.channel_order = channel_order
                changed = True
                reload_changed = True

        if "game_selection" in data:
            selection = self._parse_enum(GameSelection, data["game_selection"], "game_selection")
            if settings.game_selection is not selection:
                settings.game_selection = selection
                changed = True
                reload_changed = True

        if "campaign_order" in data:
            order = self._parse_enum(CampaignOrder, data["campaign_order"], "campaign_order")
            if settings.campaign_order is not order:
                settings.campaign_order = order
                changed = True
                reload_changed = True

        if (
            settings.game_selection is GameSelection.ALL_EXCEPT_EXCLUDED
            and settings.campaign_order is CampaignOrder.AS_LISTED
        ):
            # "As listed" needs the selection list; there is none to follow
            # when mining every game, so fall back to the default order.
            settings.campaign_order = CampaignOrder.ENDING_SOONEST
            changed = True
            reload_changed = True

        if changed:
            settings.save()
            if language_changed:
                for kind in ("channels", "inventory", "progress", "websockets"):
                    self.queue_snapshot(kind)
        if proxy_changed:
            # HTTP requests read settings.proxy on every call; existing
            # websockets only pick a new proxy up when they reconnect.
            self._twitch.websocket.request_reconnect()
            kick = getattr(self._twitch, "kick", None)
            if kick is not None:
                kick.wake()
        if kick_changed:
            kick = getattr(self._twitch, "kick", None)
            if kick is not None:
                kick.wake()
            self.queue_snapshot("kick")
        if twitch_enabled_changed:
            # Wake the Twitch loop: enabling starts an inventory fetch,
            # disabling parks it in IDLE (see the gate in Twitch._run).
            self._twitch.change_state(
                State.INVENTORY_FETCH if settings.twitch_enabled else State.IDLE
            )
        if reload_changed:
            self._twitch.change_state(State.INVENTORY_FETCH)
            kick = getattr(self._twitch, "kick", None)
            if kick is not None:
                kick.wake()
        self.queue_snapshot("settings")
        return self._settings_snapshot()

    @staticmethod
    def _channel_names(raw: Any, name: str) -> list[str]:
        """Channel names from the UI, in order: lower case, without @ or the page address."""
        if not isinstance(raw, list):
            raise ValueError(f"{name} must be a list of channel names")
        names: list[str] = []
        for item in raw:
            key = channel_key(item)
            if not key:
                continue
            if not re.fullmatch(r"[\w.-]+", key):
                raise ValueError(f"Invalid channel name: {str(item).strip()}")
            if key not in names:
                names.append(key)
        return names

    @staticmethod
    def _parse_enum(enum_cls: Any, raw: Any, name: str) -> Any:
        if isinstance(raw, enum_cls):
            return raw
        if isinstance(raw, str):
            if raw in enum_cls.__members__:
                return enum_cls[raw]
            try:
                return enum_cls(raw)
            except ValueError:
                pass
        raise ValueError(f"Invalid {name} value")

    # ------------------------------------------------------------------
    # Web server
    # ------------------------------------------------------------------
    def _create_app(self) -> web.Application:
        @web.middleware
        async def _no_cache_static(request: web.Request, handler: Any) -> web.StreamResponse:
            response = await handler(request)
            if request.path.startswith("/static/"):
                # Never let browsers keep a stale app.js/style.css across
                # upgrades; a cached script leaves new buttons unwired.
                response.headers["Cache-Control"] = "no-store"
            return response

        @web.middleware
        async def _same_origin_only(request: web.Request, handler: Any) -> web.StreamResponse:
            # Browsers attach Origin to cross-site POSTs. Without this check any
            # page the user visits could e.g. POST /api/close or /api/invalidate
            # (no body, so no CORS preflight). Non-browser clients send no Origin.
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                origin = request.headers.get("Origin")
                if origin is not None and not self._same_origin(origin, request.host):
                    return _json_response({"error": "Cross-origin request refused."}, 403)
            return await handler(request)

        app = web.Application(middlewares=[_same_origin_only, _no_cache_static])
        app.router.add_get("/", self._handle_index)
        app.router.add_get("/api/state", self._handle_state)
        app.router.add_get("/api/events", self._handle_events)
        app.router.add_post("/api/login", self._handle_login)
        app.router.add_post("/api/invalidate", self._handle_invalidate)
        app.router.add_post("/api/close", self._handle_close)
        app.router.add_post("/api/reload", self._handle_reload)
        app.router.add_post("/api/dump", self._handle_dump)
        app.router.add_get("/api/dump", self._handle_dump_download)
        app.router.add_post("/api/settings", self._handle_settings)
        app.router.add_post("/api/channels/select", self._handle_channel_select)
        app.router.add_post("/api/channels/clear-selection", self._handle_channel_clear)
        app.router.add_post("/api/channels/switch", self._handle_channel_switch)
        app.router.add_post("/api/kick/refresh", self._handle_kick_refresh)
        app.router.add_post("/api/kick/import-browser", self._handle_kick_import_browser)
        app.router.add_static("/static", WEB_DIR / "static", name="static")
        return app

    async def _serve_web(self) -> None:
        try:
            app = self._create_app()
            runner = web.AppRunner(app, access_log=None, shutdown_timeout=1.0)
            await runner.setup()
            site = web.TCPSite(runner, self.host, self.port, reuse_address=True)
            try:
                await site.start()
            except Exception:
                await runner.cleanup()
                raise
            self._runner = runner
            self._site = site
            sockets = getattr(getattr(site, "_server", None), "sockets", None)
            if sockets:
                self.bound_port = int(sockets[0].getsockname()[1])
            else:
                self.bound_port = self.port
            logger.info(f"Web UI listening on {self.url()}")
            self._server_ready.set()
            await self._server_stop.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._server_error = exc
            logger.exception("Web server error")
        finally:
            runner = self._runner
            self._runner = None
            self._site = None
            if runner is not None:
                with suppress(Exception):
                    await runner.cleanup()
            if not self._server_ready.is_set():
                self._server_error = self._server_error or RuntimeError(
                    "Web server stopped before starting"
                )

    @staticmethod
    def _same_origin(origin: str, host: str) -> bool:
        try:
            origin_url = URL(origin)
            host_url = URL(f"{origin_url.scheme or 'http'}://{host}")
        except (ValueError, TypeError):
            return False
        if origin_url.host is None or host_url.host is None:
            return False
        return (
            origin_url.host.lower() == host_url.host.lower()
            and origin_url.port == host_url.port
        )

    @staticmethod
    async def _read_json(request: web.Request) -> dict[str, Any]:
        if request.content_type not in ("application/json", None, ""):
            raise web.HTTPUnsupportedMediaType(text="Expected application/json")
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(text="Invalid JSON payload") from exc
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="JSON payload must be an object")
        return payload

    async def _handle_index(self, request: web.Request) -> web.StreamResponse:
        index_path = WEB_DIR / "index.html"
        if not index_path.exists():
            return web.Response(text="Web UI files are missing.", status=500)
        return web.FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    async def _handle_state(self, request: web.Request) -> web.Response:
        return _json_response(self.full_state())

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1000)
        self._subscribers.add(queue)
        try:
            await response.write(b"retry: 2000\n\n: connected\n\n")
            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    await response.write(b": ping\n\n")
                    continue
                if message is None:
                    break
                await response.write(message.encode("utf-8"))
        except asyncio.CancelledError:
            pass
        except (ConnectionResetError, ConnectionError, RuntimeError, OSError):
            pass
        finally:
            self._subscribers.discard(queue)
            with suppress(Exception):
                await response.write_eof()
        return response

    async def _handle_login(self, request: web.Request) -> web.Response:
        payload = await self._read_json(request)
        if "redirect_url" in payload:
            accepted = self.login.submit_redirect_url(
                str(payload.get("redirect_url") or "")
            )
            if not accepted:
                return _json_response(
                    {"error": "OAuth redirect URL login is not currently requested."},
                    status=409,
                )
            return _json_response({"ok": True})
        accepted = self.login.submit_credentials(
            str(payload.get("username") or ""),
            str(payload.get("password") or ""),
            str(payload.get("token") or ""),
        )
        if not accepted:
            return _json_response(
                {"error": "Credentials login is not currently requested."}, status=409
            )
        return _json_response({"ok": True})

    async def _handle_invalidate(self, request: web.Request) -> web.Response:
        if not self.login.invalidate_enabled:
            return _json_response({"error": "Not logged in."}, status=409)
        if self._invalidate_task is not None and not self._invalidate_task.done():
            return _json_response({"error": "Invalidation is already in progress."}, status=409)
        self._invalidate_task = asyncio.create_task(
            task_wrapper(self._invalidate_token)()
        )
        return _json_response({"ok": True})

    async def _invalidate_token(self) -> None:
        auth_state = await self._twitch.get_auth()
        async with self._twitch.request(
            "POST",
            "https://id.twitch.tv/oauth2/revoke",
            data={
                "client_id": self._twitch._client_type.CLIENT_ID,
                "token": auth_state.access_token,
            },
        ) as response:
            if response.status == 200:
                auth_state.invalidate(delete_cookies=True)
                self.login.set_error(None)
                self._twitch.change_state(State.RESTART)
            else:
                message = f"Failed to invalidate the auth token: {response.status}"
                logger.error(message)
                self.login.set_error(message)

    async def _handle_close(self, request: web.Request) -> web.Response:
        self.close()
        return _json_response({"ok": True})

    async def _handle_reload(self, request: web.Request) -> web.Response:
        if self._fatal_error is not None:
            return _json_response(
                {"error": "Miner has terminated; restart the server."}, status=409
            )
        if self.close_requested:
            return _json_response({"error": "Miner is shutting down."}, status=409)
        self._twitch.change_state(State.INVENTORY_FETCH)
        return _json_response({"ok": True})

    async def _handle_dump(self, request: web.Request) -> web.Response:
        if self._fatal_error is not None:
            return _json_response(
                {"error": "Miner has terminated; restart the server."}, status=409
            )
        if self.close_requested:
            return _json_response({"error": "Miner is shutting down."}, status=409)
        try:
            # True: Twitch fetches its data first; False: written already (Kick only)
            pending = self._twitch.request_dump()
        except OSError as exc:
            return _json_response({"error": f"Could not write the dump: {exc}"}, status=500)
        return _json_response({"ok": True, "pending": pending, "dump": self._dump_snapshot()})

    async def _handle_dump_download(self, request: web.Request) -> web.StreamResponse:
        if not DUMP_PATH.is_file():
            return _json_response({"error": "No dump has been written yet."}, status=404)
        return web.FileResponse(
            DUMP_PATH,
            headers={
                "Cache-Control": "no-store",
                "Content-Type": "text/plain; charset=utf-8",
                "Content-Disposition": f'attachment; filename="{DUMP_PATH.name}"',
            },
        )

    async def _handle_kick_refresh(self, request: web.Request) -> web.Response:
        kick = getattr(self._twitch, "kick", None)
        if kick is None:
            return _json_response({"error": "Kick miner is not available."}, status=409)
        kick.request_refresh()
        return _json_response({"ok": True})

    async def _handle_kick_import_browser(self, request: web.Request) -> web.Response:
        try:
            token = await asyncio.to_thread(import_session_token_from_browsers)
        except KickApiError as exc:
            return _json_response({"error": str(exc)}, status=400)
        settings = self._twitch.settings
        if settings.kick_session_token != token:
            settings.kick_session_token = token
            settings.save()
        kick = getattr(self._twitch, "kick", None)
        if kick is not None:
            kick.wake()
        self.queue_snapshot("kick")
        # Settings snapshot only: has_token, never the token itself.
        return _json_response(self._settings_snapshot())

    async def _handle_settings(self, request: web.Request) -> web.Response:
        payload = await self._read_json(request)
        try:
            snapshot = self.update_settings(payload)
        except ValueError as exc:
            return _json_response({"error": str(exc)}, status=400)
        return _json_response(snapshot)

    async def _handle_channel_select(self, request: web.Request) -> web.Response:
        payload = await self._read_json(request)
        channel_id = payload.get("channel_id")
        if channel_id is None:
            return _json_response({"error": "channel_id is required"}, status=400)
        channel = self.channels.select(str(channel_id))
        if channel is None:
            return _json_response({"error": "Unknown channel"}, status=404)
        return _json_response({"ok": True, "channels": self.channels.snapshot()})

    async def _handle_channel_clear(self, request: web.Request) -> web.Response:
        self.channels.clear_selection()
        return _json_response({"ok": True, "channels": self.channels.snapshot()})

    async def _handle_channel_switch(self, request: web.Request) -> web.Response:
        if self.close_requested:
            return _json_response({"error": "Miner is shutting down."}, status=409)
        if self.channels.get_selection() is None:
            return _json_response({"error": "No channel selected."}, status=400)
        self._twitch.change_state(State.CHANNEL_SWITCH)
        return _json_response({"ok": True})
