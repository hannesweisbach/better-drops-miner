from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
import time
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, TYPE_CHECKING

import aiohttp
from yarl import URL

from .constants import CALL
from .selection import ChannelRules, GameRules
from .translate import _
from .utils import timestamp

if TYPE_CHECKING:
    from .twitch import Twitch

logger = logging.getLogger("TwitchDrops.kick")

KICK_API_BASE = "https://web.kick.com/api/v1"
KICK_CHANNEL_API = "https://kick.com/api/v2/channels"
KICK_CDN = "https://ext.cdn.kick.com"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Viewer-websocket constants, taken from Kick's own web client bundle.
VIEWER_TOKEN_URL = "https://websockets.kick.com/viewer/v1/token"
VIEWER_WS_URL = "wss://websockets.kick.com/viewer/v1/connect"
KICK_CLIENT_TOKEN = "e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823"
HANDSHAKE_EVERY = 15.0
PING_EVERY = 30.0

POLL_INTERVAL = 30.0
IDLE_INTERVAL = 60.0
OFFLINE_CHECKS_TO_SWITCH = 2
# while watching, look for a better favourite going live every this many polls
FAVOURITE_CHECK_POLLS = 10
# channel status lookups per cycle, and how many run at once
MAX_STATUS_CHECKS = 30
STATUS_CHECK_CONCURRENCY = 3


class KickApiError(Exception):
    pass


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return timestamp(value.strip())
    except (ValueError, TypeError):
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None


def _ts_value(value: datetime | None) -> float | None:
    return value.timestamp() if value is not None else None


def _absolute_image(url: Any) -> str:
    if not isinstance(url, str) or not url:
        return ""
    if url.startswith("http"):
        return url
    return f"{KICK_CDN}/{url.lstrip('/')}"


def _num(value: Any) -> Any:
    """Send numeric ids as numbers, leave anything else untouched."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value


@dataclass
class KickReward:
    id: str
    name: str
    image_url: str = ""
    required_units: int = 0
    # filled in from the progress endpoint when available
    progress: float = 0.0
    claimed: bool = False


@dataclass
class KickCampaign:
    id: str
    name: str
    status: str = "unknown"
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    category_id: int | None = None
    category_name: str = ""
    category_slug: str = ""
    game_image: str = ""
    url: str = ""
    channels: list[dict[str, str]] = field(default_factory=list)
    rewards: list[KickReward] = field(default_factory=list)

    @property
    def active(self) -> bool:
        now = datetime.now(timezone.utc)
        return (
            self.status == "active"
            and (self.starts_at is None or self.starts_at <= now)
            and (self.ends_at is None or now < self.ends_at)
        )

    def finished(self, progress: "KickProgress | None") -> bool:
        # Earned (100%) counts as finished for mining purposes even before
        # the reward is claimed; the miner claims rewards as they complete.
        if progress is None:
            return False
        if progress.status == "claimed":
            return True
        if self.rewards:
            entries = [progress.rewards.get(reward.id) for reward in self.rewards]
            return all(
                entry is not None and (entry.claimed or entry.progress >= 1.0)
                for entry in entries
            )
        entries = list(progress.rewards.values())
        return bool(entries) and all(
            entry.claimed or entry.progress >= 1.0 for entry in entries
        )

    def availability(self, progress: "KickProgress | None") -> float:
        """Spare time per remaining minute of watching; lower is more urgent."""
        if self.ends_at is None:
            return math.inf
        remaining = 0.0
        for reward in self.rewards:
            entry = progress.rewards.get(reward.id) if progress else None
            if entry is not None and (entry.claimed or entry.progress >= 1.0):
                continue
            done = entry.progress if entry is not None else 0.0
            remaining = max(remaining, reward.required_units * (1.0 - done))
        minutes_left = (self.ends_at - datetime.now(timezone.utc)).total_seconds() / 60
        if remaining <= 0 or minutes_left <= 0:
            return math.inf
        return minutes_left / remaining

    def to_snapshot(
        self, progress: "KickProgress | None"
    ) -> dict[str, Any]:
        rewards: list[dict[str, Any]] = []
        for reward in self.rewards:
            entry = progress.rewards.get(reward.id) if progress else None
            rewards.append(
                {
                    "id": reward.id,
                    "name": reward.name,
                    "image_url": reward.image_url,
                    "required_units": reward.required_units,
                    "progress": entry.progress if entry else 0.0,
                    "claimed": entry.claimed if entry else False,
                }
            )
        now = datetime.now(timezone.utc)
        active = self.active
        upcoming = not active and self.starts_at is not None and now < self.starts_at
        return {
            "id": self.id,
            "name": self.name,
            "game": {"id": self.category_id, "name": self.category_name},
            "game_image": self.game_image,
            "url": self.url,
            "status": self.status,
            "active": active,
            # same campaign state flags as the Twitch inventory snapshot
            "upcoming": upcoming,
            "expired": not active and not upcoming,
            # None until Kick reports the account connection for this campaign
            "linked": progress.linked if progress else None,
            "progress_status": progress.status if progress else "not_started",
            "progress_units": progress.progress_units if progress else 0,
            "finished": self.finished(progress),
            "starts_at": _ts_value(self.starts_at),
            "ends_at": _ts_value(self.ends_at),
            "channels": list(self.channels),
            "rewards": rewards,
        }


@dataclass
class KickProgressReward:
    id: str
    progress: float = 0.0
    claimed: bool = False
    required_units: int = 0
    claim_id: str | None = None


@dataclass
class KickProgress:
    campaign_id: str
    status: str = "not_started"
    progress_units: int = 0
    rewards: dict[str, KickProgressReward] = field(default_factory=dict)
    linked: bool | None = None


@dataclass
class KickChannelStatus:
    slug: str
    is_live: bool
    category_ids: list[int] = field(default_factory=list)
    viewer_count: int = 0
    channel_id: Any = None
    livestream_id: Any = None
    vod_id: Any = None


@dataclass
class KickStreamCandidate:
    slug: str
    username: str = ""
    title: str = ""
    viewer_count: int = 0
    category_id: int | None = None
    channel_id: Any = None
    livestream_id: Any = None
    # a favourite added by name: it may not exist on Kick at all
    looked_up: bool = False


def parse_campaigns(payload: Any) -> list[KickCampaign]:
    campaigns: list[KickCampaign] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return campaigns
    for item in data:
        if not isinstance(item, dict):
            continue
        category = item.get("category") if isinstance(item.get("category"), dict) else {}
        rewards: list[KickReward] = []
        for reward in item.get("rewards") or []:
            if isinstance(reward, dict):
                rewards.append(
                    KickReward(
                        id=str(reward.get("id") or ""),
                        name=str(reward.get("name") or "Unknown reward"),
                        image_url=_absolute_image(reward.get("image_url")),
                        required_units=int(reward.get("required_units") or 0),
                    )
                )
        channels: list[dict[str, str]] = []
        for channel in item.get("channels") or []:
            if not isinstance(channel, dict):
                continue
            slug = channel.get("slug")
            if not slug:
                continue
            user = channel.get("user") if isinstance(channel.get("user"), dict) else {}
            channels.append(
                {
                    "slug": str(slug),
                    "username": str(user.get("username") or slug),
                    "url": f"https://kick.com/{slug}",
                    "profile_picture": str(user.get("profile_picture") or ""),
                }
            )
        url = item.get("url")
        campaigns.append(
            KickCampaign(
                id=str(item.get("id") or ""),
                name=str(item.get("name") or "Unknown campaign"),
                status=str(item.get("status") or "unknown"),
                starts_at=_parse_ts(item.get("starts_at")),
                ends_at=_parse_ts(item.get("ends_at")),
                category_id=category.get("id") if isinstance(category.get("id"), int) else None,
                category_name=str(category.get("name") or ""),
                category_slug=str(category.get("slug") or ""),
                game_image=_absolute_image(category.get("image_url")),
                url=url if isinstance(url, str) and url.startswith("http") else "",
                channels=channels,
                rewards=rewards,
            )
        )
    return campaigns


def parse_progress(payload: Any) -> dict[str, KickProgress]:
    result: dict[str, KickProgress] = {}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return result
    for item in data:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        rewards: dict[str, KickProgressReward] = {}
        for reward in item.get("rewards") or []:
            if isinstance(reward, dict) and reward.get("id"):
                rewards[str(reward["id"])] = KickProgressReward(
                    id=str(reward["id"]),
                    progress=float(reward.get("progress") or 0.0),
                    claimed=bool(reward.get("claimed")),
                    required_units=int(reward.get("required_units") or 0),
                    claim_id=str(reward["claim_id"]) if reward.get("claim_id") else None,
                )
        linked = item.get("user_app_connected")
        result[str(item["id"])] = KickProgress(
            campaign_id=str(item["id"]),
            status=str(item.get("status") or "not_started"),
            progress_units=int(item.get("progress_units") or 0),
            rewards=rewards,
            linked=linked if isinstance(linked, bool) else None,
        )
    return result


def parse_channel_status(payload: Any, slug: str) -> KickChannelStatus:
    if not isinstance(payload, dict):
        return KickChannelStatus(slug=slug, is_live=False)
    livestream = payload.get("livestream") if isinstance(payload.get("livestream"), dict) else None
    category_ids: list[int] = []
    if livestream is not None:
        for category in livestream.get("categories") or []:
            if isinstance(category, dict) and isinstance(category.get("id"), int):
                category_ids.append(category["id"])
    return KickChannelStatus(
        slug=slug,
        is_live=bool(livestream and livestream.get("is_live")),
        category_ids=category_ids,
        viewer_count=int((livestream or {}).get("viewer_count") or 0),
        channel_id=payload.get("id"),
        livestream_id=(livestream or {}).get("id"),
        vod_id=(livestream or {}).get("vod_id"),
    )


def parse_livestreams(payload: Any) -> list[KickStreamCandidate]:
    candidates: list[KickStreamCandidate] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    streams: Any = []
    if isinstance(data, dict):
        streams = data.get("livestreams") or []
    elif isinstance(data, list):
        streams = data
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict):
            continue
        channel = stream.get("channel") if isinstance(stream.get("channel"), dict) else {}
        slug = channel.get("slug") or channel.get("username")
        if not slug:
            continue
        category = stream.get("category") if isinstance(stream.get("category"), dict) else {}
        candidates.append(
            KickStreamCandidate(
                slug=str(slug),
                username=str(channel.get("username") or slug),
                title=str(stream.get("title") or stream.get("session_title") or ""),
                viewer_count=int(stream.get("viewer_count") or 0),
                category_id=category.get("id") if isinstance(category.get("id"), int) else None,
                channel_id=channel.get("id"),
                livestream_id=stream.get("id"),
            )
        )
    return candidates


class KickApi:
    """Direct Kick API client (campaigns, progress, channel/category lookup)."""

    def __init__(
        self,
        token_supplier: Callable[[], str],
        proxy_supplier: Callable[[], Any] | None = None,
    ):
        self._token_supplier = token_supplier
        self._proxy_supplier = proxy_supplier
        self._session: aiohttp.ClientSession | None = None
        self._session_proxy: str | None = None
        # the last raw campaigns/progress responses, for the debug dump
        self.last_payloads: dict[str, Any] = {}

    def _headers(
        self, *, authenticated: bool = False, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Origin": "https://kick.com",
            "Referer": "https://kick.com/",
        }
        if authenticated:
            token = self._token_supplier().strip()
            if token:
                headers["Cookie"] = f"session_token={token}"
                headers["Authorization"] = f"Bearer {token}"
        if extra:
            headers.update(extra)
        return headers

    def current_proxy(self) -> str | None:
        if self._proxy_supplier is None:
            return None
        try:
            value = self._proxy_supplier()
        except Exception:
            return None
        return str(value) if value else None

    async def _get_session(self) -> aiohttp.ClientSession:
        proxy = self.current_proxy()
        if (
            self._session is None
            or self._session.closed
            or proxy != self._session_proxy
        ):
            if self._session is not None and not self._session.closed:
                await self._session.close()
            self._session_proxy = proxy
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                proxy=proxy,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _get_json(
        self, url: str, *, authenticated: bool = False, extra_headers: dict[str, str] | None = None
    ) -> Any:
        session = await self._get_session()
        async with session.get(
            url, headers=self._headers(authenticated=authenticated, extra=extra_headers)
        ) as response:
            if response.status >= 400:
                raise KickApiError(f"Kick API {url} returned HTTP {response.status}")
            return json.loads(await response.text())

    async def fetch_campaigns(self) -> list[KickCampaign]:
        payload = await self._get_json(f"{KICK_API_BASE}/drops/campaigns")
        self.last_payloads["campaigns"] = payload
        return parse_campaigns(payload)

    async def fetch_progress(self) -> dict[str, KickProgress]:
        payload = await self._get_json(f"{KICK_API_BASE}/drops/progress", authenticated=True)
        self.last_payloads["progress"] = payload
        return parse_progress(payload)

    async def claim_reward(
        self, campaign_id: str, reward_id: str, claim_id: str | None = None
    ) -> None:
        body: dict[str, Any] = {"campaign_id": campaign_id, "reward_id": reward_id}
        if claim_id:
            body["claim_id"] = claim_id
        session = await self._get_session()
        async with session.post(
            f"{KICK_API_BASE}/drops/claim",
            headers=self._headers(authenticated=True),
            json=body,
        ) as response:
            if response.status >= 400:
                detail = (await response.text())[:200]
                raise KickApiError(
                    f"Kick claim returned HTTP {response.status}: {detail}"
                )

    async def channel_status(self, slug: str) -> KickChannelStatus | None:
        try:
            payload = await self._get_json(f"{KICK_CHANNEL_API}/{slug}")
        except Exception as exc:
            logger.log(CALL, f"Kick channel status failed for {slug}: {exc}")
            return None
        return parse_channel_status(payload, slug)

    async def live_streams(
        self, category_id: int, *, limit: int = 24
    ) -> list[KickStreamCandidate]:
        url = (
            f"{KICK_API_BASE}/livestreams?limit={limit}"
            f"&sort=viewer_count_desc&category_id={category_id}"
        )
        try:
            return parse_livestreams(await self._get_json(url))
        except Exception as exc:
            logger.log(CALL, f"Kick livestreams fetch failed: {exc}")
            return []

    async def fetch_watch_interval(self) -> float:
        """Seconds between watch events, as configured by Kick (default 120)."""
        try:
            payload = await self._get_json("https://kick.com/api/internal/settings/global")
            events = payload.get("events") if isinstance(payload, dict) else None
            if not isinstance(events, dict) and isinstance(payload, dict):
                data = payload.get("data")
                events = data.get("events") if isinstance(data, dict) else None
            section = events.get("tracking.user.watch.livestream") if isinstance(events, dict) else None
            seconds = float(section["interval"]) if isinstance(section, dict) else 120.0
            return min(300.0, max(30.0, seconds))
        except Exception as exc:
            logger.log(CALL, f"Kick watch interval fetch failed, using 120s: {exc}")
            return 120.0

    async def fetch_viewer_token(self) -> str:
        payload = await self._get_json(
            VIEWER_TOKEN_URL,
            authenticated=True,
            extra_headers={"X-CLIENT-TOKEN": KICK_CLIENT_TOKEN},
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise KickApiError("Kick returned no viewer token")
        return str(token)


def import_session_token_from_browsers() -> str:
    """Find the Kick session_token cookie in an installed browser.

    Blocking (filesystem/keyring access); call via ``asyncio.to_thread``.
    Browsers are tried individually because browser_cookie3's combined
    loader can fail outright on systems where some browsers are absent.
    """
    try:
        import browser_cookie3 as bc3
    except ImportError as exc:
        raise KickApiError(
            "browser-cookie3 is not installed; reinstall the package "
            "(pip install .) or paste the token manually"
        ) from exc
    from urllib.parse import unquote

    loader_errors: list[str] = []

    def load_with_timeout(loader: Any, timeout: float) -> Any:
        # Some loaders can block forever waiting on a keyring/D-Bus reply
        # (e.g. browser-cookie3's KDE-wallet fallback via jeepney has no
        # timeout). Run each loader in a daemon thread and abandon it if
        # it overruns; a stuck thread here is harmless and rare.
        box: dict[str, Any] = {}

        def run() -> None:
            try:
                box["jar"] = loader(domain_name="kick.com")
            except Exception as exc:
                box["error"] = str(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            return None, "timed out"
        if "error" in box:
            return None, box["error"]
        return box.get("jar"), None

    deadline = time.monotonic() + 25
    for name in (
        "firefox",
        "brave",
        "chrome",
        "chromium",
        "edge",
        "librewolf",
        "vivaldi",
        "opera",
        "opera_gx",
        "arc",
    ):
        loader = getattr(bc3, name, None)
        if loader is None:
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            loader_errors.append("overall import deadline exceeded")
            break
        jar, error = load_with_timeout(loader, min(8.0, remaining))
        if error is not None:
            loader_errors.append(f"{name}: {error}")
            continue
        for cookie in jar or []:
            if cookie.name == "session_token" and cookie.value:
                return unquote(str(cookie.value).strip())
    message = (
        "No Kick session_token cookie found in Firefox/Chrome/Chromium/Edge/Brave. "
        "Log in at kick.com in a browser first, or paste the token manually."
    )
    if loader_errors:
        message += f" (browser import problem: {loader_errors[0][:160]})"
    raise KickApiError(message)


class KickViewerWatcher:
    """Stream-less Kick watching over the viewer WebSocket.

    Kick's web player sends a `tracking.user.watch.livestream` user event
    every `interval` seconds of accumulated playback (first one immediately),
    a `channel_handshake` every 15s while playing, and a `{"type":"ping"}`
    every 30s. The server credits drops from those events; it cannot tell
    whether a real video decoder is running, so no browser/video is needed.
    """

    def __init__(
        self,
        api: KickApi,
        slug: str,
        channel_id: Any,
        livestream_id: Any,
        vod_id: Any = None,
    ):
        self._api = api
        self.slug = slug
        self.channel_id = channel_id
        self.livestream_id = livestream_id
        self.vod_id = vod_id
        self.error: str | None = None
        self.connected = False
        self.events_sent = 0
        self.last_event = 0.0
        self._interval = 120.0
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._ws: aiohttp.ClientWebSocketResponse | None = None

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    def snapshot(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "connected": self.connected,
            "events_sent": self.events_sent,
            "last_event": self.last_event or None,
            "interval": self._interval,
            "error": self.error,
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"kick-watch-{self.slug}")

    async def update(self, livestream_id: Any, vod_id: Any = None) -> None:
        """Track a restarted broadcast (new livestream id) right away."""
        if livestream_id and str(livestream_id) != str(self.livestream_id):
            self.livestream_id = livestream_id
            self.vod_id = vod_id
            await self._send_watch()

    async def stop(self) -> None:
        self._stop.set()
        task = self._task
        if task is not None and not task.done():
            with suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=5)
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.gather(task, return_exceptions=True)
        self._task = None
        self.connected = False

    def _handshake_payload(self) -> dict[str, Any]:
        return {
            "type": "channel_handshake",
            "data": {"message": {"channelId": _num(self.channel_id)}},
        }

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is not None:
            await self._ws.send_json(payload)

    async def _send_watch(self) -> None:
        if self._ws is None or not self.livestream_id:
            return
        message: dict[str, Any] = {
            "name": "tracking.user.watch.livestream",
            "channel_id": _num(self.channel_id),
            "livestream_id": _num(self.livestream_id),
        }
        if self.vod_id:
            message["vod_id"] = self.vod_id
        await self._send({"type": "user_event", "data": {"message": message}})
        self.last_event = time.time()
        self.events_sent += 1

    async def _run(self) -> None:
        backoff = 5.0
        while not self._stop.is_set():
            try:
                self._interval = await self._api.fetch_watch_interval()
                token = await self._api.fetch_viewer_token()
                session = await self._api._get_session()
                url = URL(VIEWER_WS_URL).with_query(token=token)
                async with session.ws_connect(
                    url,
                    headers={"Origin": "https://kick.com", "User-Agent": USER_AGENT},
                    proxy=self._api.current_proxy(),
                ) as ws:
                    self._ws = ws
                    self.connected = True
                    self.error = None
                    backoff = 5.0
                    await self._send(self._handshake_payload())
                    await self._send({"type": "ping"})
                    await self._send_watch()
                    t_handshake = t_ping = t_watch = time.time()
                    while not self._stop.is_set():
                        try:
                            message = await asyncio.wait_for(ws.receive(), timeout=1.0)
                        except asyncio.TimeoutError:
                            message = None
                        if message is not None and message.type in (
                            aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.CERROR,
                            aiohttp.WSMsgType.ERROR,
                        ):
                            raise ConnectionError("Kick viewer websocket closed")
                        now = time.time()
                        if now - t_handshake >= HANDSHAKE_EVERY:
                            await self._send(self._handshake_payload())
                            t_handshake = now
                        if now - t_ping >= PING_EVERY:
                            await self._send({"type": "ping"})
                            t_ping = now
                        if now - t_watch >= self._interval:
                            await self._send_watch()
                            t_watch = now
                    with suppress(Exception):
                        await ws.send_json(
                            {
                                "type": "channel_disconnect",
                                "data": {"message": {"channelId": _num(self.channel_id)}},
                            }
                        )
            except asyncio.CancelledError:
                raise
            except KickApiError as exc:
                self.error = str(exc)
                if "HTTP 401" in str(exc) or "HTTP 403" in str(exc):
                    logger.log(CALL, f"Kick viewer token rejected: {exc}")
                    break
                logger.log(CALL, f"Kick viewer token fetch failed: {exc}")
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                logger.log(CALL, f"Kick viewer websocket dropped ({self.error}), retrying")
            finally:
                self.connected = False
                self._ws = None
            if self._stop.is_set():
                break
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            backoff = min(backoff * 2, 120.0)


class KickMiner:
    """Coordinates Kick campaigns/progress polling and stream-less watching."""

    def __init__(self, twitch: "Twitch"):
        self._twitch = twitch
        self._api = KickApi(
            lambda: self._token(),
            lambda: self._twitch.settings.proxy,
        )
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._watcher: KickViewerWatcher | None = None
        self._status: str = "Disabled"
        self._error: str | None = None
        self._campaigns: list[KickCampaign] = []
        self._progress: dict[str, KickProgress] = {}
        self._current_campaign_id: str | None = None
        self._current_channel: str | None = None
        self._watching_since: float | None = None
        # the channels looked at for the current campaign, for the channel list
        self._channels: list[dict[str, Any]] = []
        self._progress_warned = False
        # reward_id -> earliest retry time for claims (avoids hammering the
        # claim endpoint when e.g. the game account isn't linked yet)
        self._claim_retry_at: dict[str, float] = {}

    # -- settings access ----------------------------------------------------
    def _token(self) -> str:
        return str(self._twitch.settings.kick_session_token or "").strip()

    def _enabled(self) -> bool:
        return bool(self._twitch.settings.kick_enabled)

    # -- lifecycle ------------------------------------------------------------
    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._run())

    def wake(self) -> None:
        self._wake.set()

    def request_refresh(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        await self._stop_watcher()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        await self._api.close()
        self._clear_current()
        self._publish()

    # -- snapshot ---------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled(),
            "has_token": bool(self._token()),
            "status": self._status,
            "error": self._error,
            "current_campaign_id": self._current_campaign_id,
            "current_channel": self._current_channel,
            "watching_since": self._watching_since,
            "watcher": self._watcher.snapshot() if self._watcher is not None else None,
            "channels": [
                {**channel, "watching": channel["login"] == self._current_channel}
                for channel in self._channels
            ],
            # All campaigns; the UI filters (like the Twitch inventory tab).
            "campaigns": [
                campaign.to_snapshot(self._progress.get(campaign.id))
                for campaign in self._campaigns
            ],
        }

    def _publish(self) -> None:
        with suppress(Exception):
            self._twitch.gui.queue_snapshot("kick")

    def dump_data(self) -> dict[str, Any]:
        """Kick's last raw campaigns and progress responses, for the debug dump."""
        payloads = deepcopy(self._api.last_payloads)
        progress = payloads.get("progress")
        items = progress.get("data") if isinstance(progress, dict) else None
        for item in items if isinstance(items, list) else []:
            for reward in (item.get("rewards") or []) if isinstance(item, dict) else []:
                # claim ids are per user, like Twitch's drop instance ids
                if isinstance(reward, dict) and reward.get("claim_id"):
                    reward["claim_id"] = "..."
        return {
            "enabled": self._enabled(),
            "campaigns": payloads.get("campaigns"),
            "progress": progress,
        }

    def _set_status(self, status: str, *, error: str | None = None) -> None:
        self._status = status
        self._error = error
        self._publish()

    def _clear_current(self) -> None:
        self._current_campaign_id = None
        self._current_channel = None
        self._watching_since = None

    # -- helpers ------------------------------------------------------------------
    async def _sleep(self, timeout: float) -> bool:
        """Sleep for up to timeout seconds; True if woken early."""
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        self._wake.clear()
        return True

    async def _claim_completed(self, progress: dict[str, KickProgress]) -> bool:
        """Claim every reward at 100% that isn't claimed yet."""
        claimed_any = False
        campaigns = {campaign.id: campaign for campaign in self._campaigns}
        for campaign_id, entry in progress.items():
            campaign = campaigns.get(campaign_id)
            for reward in entry.rewards.values():
                if reward.claimed or reward.progress < 1.0:
                    continue
                if time.time() < self._claim_retry_at.get(reward.id, 0.0):
                    continue
                name = reward.id
                if campaign is not None:
                    name = next(
                        (r.name for r in campaign.rewards if r.id == reward.id), name
                    )
                try:
                    await self._api.claim_reward(
                        campaign_id, reward.id, reward.claim_id
                    )
                except KickApiError as exc:
                    text = str(exc).lower()
                    if "http 400" in text or "connect" in text or "invalid_claim" in text:
                        self._claim_retry_at[reward.id] = time.time() + 1800
                        hint = (
                            "account not linked?"
                            if entry.linked is False
                            else "see the campaign's connect/link page"
                        )
                        self._twitch.print(
                            f"Kick: cannot claim {name} ({hint}): {exc}"
                        )
                    else:
                        self._claim_retry_at[reward.id] = time.time() + 600
                        self._twitch.print(f"Kick: claim of {name} failed: {exc}")
                    continue
                except Exception as exc:
                    self._claim_retry_at[reward.id] = time.time() + 600
                    self._twitch.print(f"Kick: claim of {name} failed: {exc}")
                    continue
                self._claim_retry_at[reward.id] = time.time() + 600
                claimed_any = True
                self._twitch.print(f"Kick: claimed drop {name}")
                with suppress(Exception):
                    game = campaign.category_name if campaign is not None else ""
                    self._twitch.gui.tray.notify(
                        f"{game}\n{name}" if game else name,
                        _("gui", "tray", "notification_title"),
                    )
        return claimed_any

    async def _fetch_progress(self) -> dict[str, KickProgress]:
        try:
            progress = await self._api.fetch_progress()
        except Exception as exc:
            if not self._progress_warned:
                self._progress_warned = True
                self._twitch.print(f"Kick: progress fetch failed ({exc}); check the session token.")
            return self._progress
        self._progress_warned = False
        self._progress = progress
        if await self._claim_completed(progress):
            with suppress(Exception):
                self._progress = await self._api.fetch_progress()
                progress = self._progress
        return progress

    def _rules(self) -> GameRules:
        return GameRules(self._twitch.settings)

    def _channel_rules(self) -> ChannelRules:
        return ChannelRules(self._twitch.settings)

    def _is_selected(self, campaign: KickCampaign, rules: GameRules | None = None) -> bool:
        # Same game selection as Twitch (selection list or exclude list).
        return (rules or self._rules()).allows(campaign.category_name)

    def _choose_campaign(self) -> KickCampaign | None:
        rules = self._rules()

        def sort_key(campaign: KickCampaign) -> tuple[tuple[float, ...], int]:
            progress = self._progress.get(campaign.id)
            # the configured order first; then keep going with a started campaign
            in_progress = 0 if (progress and progress.status == "in progress") else 1
            return (
                rules.sort_key(
                    campaign.category_name, campaign.ends_at, campaign.availability(progress)
                ),
                in_progress,
            )

        # Don't mine the same game/reward on both platforms: Kick yields to
        # Twitch targets (the primary miner) and picks something else.
        targets = self._twitch_targets()
        candidates = [
            campaign
            for campaign in self._campaigns
            if campaign.active
            and not campaign.finished(self._progress.get(campaign.id))
            and not self._is_duplicated(campaign, targets)
            and self._is_selected(campaign, rules)
        ]
        candidates.sort(key=sort_key)
        return candidates[0] if candidates else None

    async def _candidates(
        self, campaign: KickCampaign, rules: ChannelRules | None = None
    ) -> list[KickStreamCandidate]:
        """
        The channels that may be watched for a campaign, favourites first.

        Campaigns with a channel list allow only those channels. Otherwise any
        live channel in the category counts: Kick lists the biggest ones, so
        favourites are added by name, to be checked like the rest.
        """
        rules = rules or self._channel_rules()
        if campaign.channels:
            candidates = [
                KickStreamCandidate(
                    slug=channel["slug"],
                    username=channel.get("username") or channel["slug"],
                    category_id=campaign.category_id,
                )
                for channel in campaign.channels
            ]
        elif campaign.category_id is None:
            return []
        else:
            candidates = await self._api.live_streams(campaign.category_id)
            listed = {candidate.slug.casefold() for candidate in candidates}
            candidates.extend(
                KickStreamCandidate(
                    slug=name, username=name, category_id=campaign.category_id, looked_up=True
                )
                for name in rules.favourites
                if name not in listed
            )
        candidates = [c for c in candidates if rules.allows(c.slug, c.username)]
        # favourites first, so they're always checked
        candidates.sort(key=lambda c: rules.preference(c.slug, c.username))
        return candidates[:MAX_STATUS_CHECKS]

    async def _check_channels(
        self, candidates: list[KickStreamCandidate]
    ) -> list[KickChannelStatus | None]:
        """Each candidate's channel status (None if it couldn't be fetched), in order."""
        limit = asyncio.Semaphore(STATUS_CHECK_CONCURRENCY)

        async def check(candidate: KickStreamCandidate) -> KickChannelStatus | None:
            async with limit:
                return await self._api.channel_status(candidate.slug)

        return list(await asyncio.gather(*(check(c) for c in candidates)))

    def _channel_entry(
        self,
        campaign: KickCampaign,
        candidate: KickStreamCandidate,
        status: KickChannelStatus | None,
    ) -> dict[str, Any]:
        """One row of the channel list, shaped like a Twitch channel snapshot."""
        if status is None:
            code = "unknown"
            text = "Unknown"
        elif status.is_live:
            code, text = "online", _("gui", "channels", "online")
        else:
            code, text = "offline", _("gui", "channels", "offline")
        matches = status is not None and status.is_live and self._category_matches(
            status, campaign.category_id
        )
        if matches:
            game = campaign.category_name
        elif status is not None and status.is_live:
            game = "Other category"
        else:
            game = ""
        viewers = status.viewer_count if status is not None and status.is_live else None
        return {
            "id": f"kick:{candidate.slug}",
            "platform": "kick",
            "login": candidate.slug,
            "name": candidate.username or candidate.slug,
            "url": f"https://kick.com/{candidate.slug}",
            "status": code,
            "status_text": text,
            "game": game,
            "drops_enabled": matches,
            "viewers": viewers,
            "acl_based": bool(campaign.channels),
        }

    def _set_channels(self, channels: list[dict[str, Any]]) -> None:
        self._channels = channels
        self._publish()

    def _twitch_targets(self) -> tuple[set[str], set[str]]:
        """Games/rewards the Twitch miner is currently targeting (casefolded)."""
        if not self._twitch.settings.twitch_enabled:
            # wanted_games/inventory keep their last values while Twitch is
            # parked, so don't let stale targets block Kick campaigns.
            return set(), set()
        games = {
            game.name.strip().casefold()
            for game in self._twitch.wanted_games
            if getattr(game, "name", None)
        }
        rewards: set[str] = set()
        for campaign in self._twitch.inventory:
            if campaign.game.name.strip().casefold() not in games:
                continue
            for drop in campaign.drops:
                for benefit in drop.benefits:
                    if benefit.name:
                        rewards.add(benefit.name.strip().casefold())
        return games, rewards

    def _is_duplicated(
        self, campaign: KickCampaign, targets: tuple[set[str], set[str]] | None = None
    ) -> bool:
        """True if Twitch already covers this Kick campaign's game or a reward."""
        games, rewards = targets if targets is not None else self._twitch_targets()
        if campaign.category_name.strip().casefold() in games:
            return True
        return any(reward.name.strip().casefold() in rewards for reward in campaign.rewards)

    @staticmethod
    def _category_matches(status: KickChannelStatus | None, category_id: int | None) -> bool:
        if status is None or category_id is None or not status.category_ids:
            return True
        return category_id in status.category_ids

    async def _stop_watcher(self) -> None:
        watcher = self._watcher
        self._watcher = None
        if watcher is not None:
            await watcher.stop()

    def _update_channel(
        self,
        campaign: KickCampaign,
        candidate: KickStreamCandidate,
        status: KickChannelStatus,
    ) -> None:
        entry = self._channel_entry(campaign, candidate, status)
        self._channels = [
            entry if channel["login"] == candidate.slug else channel
            for channel in self._channels
        ]
        self._publish()

    async def _better_favourite(
        self, campaign: KickCampaign, current: KickStreamCandidate, rules: ChannelRules
    ) -> str | None:
        """A favourite ranked above the watched channel that is live in the campaign's category."""
        current_rank = rules.preference(current.slug, current.username)
        candidates = await self._candidates(campaign, rules)
        better = [
            candidate
            for candidate in candidates
            if rules.preference(candidate.slug, candidate.username) < current_rank
        ]
        for candidate, status in zip(better, await self._check_channels(better)):
            if (
                status is not None
                and status.is_live
                and status.channel_id
                and status.livestream_id
                and self._category_matches(status, campaign.category_id)
            ):
                return candidate.slug
        return None

    # -- main loop ------------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            try:
                if not self._enabled():
                    self._set_status("Disabled")
                    await self._sleep(5)
                    continue
                if not self._token():
                    self._set_status("No Kick session token configured")
                    await self._sleep(5)
                    continue
                await self._cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the Kick loop alive independently
                logger.exception("Kick miner cycle failed")
                self._set_status("Error", error=str(exc))
                await self._sleep(IDLE_INTERVAL)

    async def _cycle(self) -> None:
        self._set_status("Fetching Kick campaigns…")
        try:
            self._campaigns = await self._api.fetch_campaigns()
        except Exception as exc:
            self._set_status("Campaign fetch failed", error=str(exc))
            await self._sleep(IDLE_INTERVAL)
            return
        await self._fetch_progress()
        self._publish()

        campaign = self._choose_campaign()
        if campaign is None:
            self._set_status("No active Kick campaigns for your game selection")
            await self._sleep(IDLE_INTERVAL)
            return

        rules = self._channel_rules()
        candidates = await self._candidates(campaign, rules)
        statuses = await self._check_channels(candidates)
        if not self._enabled() or not self._token():
            return
        # a favourite looked up by name counts only if Kick knows the channel
        checked = [
            (candidate, status)
            for candidate, status in zip(candidates, statuses)
            if status is not None or not candidate.looked_up
        ]
        self._set_channels(
            [self._channel_entry(campaign, candidate, status) for candidate, status in checked]
        )
        watchable = [
            (candidate, status)
            for candidate, status in checked
            if (status is None or status.is_live)
            and self._category_matches(status, campaign.category_id)
        ]
        # favourites first, then by viewers (as configured)
        watchable.sort(
            key=lambda pair: rules.sort_key(
                pair[0].slug,
                pair[0].username,
                viewers=pair[1].viewer_count if pair[1] is not None else pair[0].viewer_count,
            )
        )
        missing_ids: list[str] = []
        for candidate, status in watchable:
            channel_id = (status.channel_id if status else None) or candidate.channel_id
            livestream_id = (
                (status.livestream_id if status else None) or candidate.livestream_id
            )
            if not channel_id or not livestream_id:
                # Can't watch without both ids; try the next channel instead
                # of giving up on the whole campaign for this cycle.
                missing_ids.append(candidate.slug)
                continue
            await self._watch(
                campaign,
                candidate,
                channel_id,
                livestream_id,
                status.vod_id if status else None,
            )
            return

        if missing_ids:
            message = (
                "Kick: missing channel/livestream ids for "
                f"{', '.join(missing_ids)}; no channel could be watched"
            )
            self._twitch.print(message)
            self._set_status("Missing stream ids", error=message)
        elif candidates or not rules.favourites_only:
            self._set_status(f"No live channels for {campaign.name}")
        else:
            self._set_status(f"No favourite channels for {campaign.name}")
        await self._sleep(IDLE_INTERVAL)

    async def _watch(
        self,
        campaign: KickCampaign,
        candidate: KickStreamCandidate,
        channel_id: Any,
        livestream_id: Any,
        vod_id: Any,
    ) -> None:
        proxy_at_start = str(self._twitch.settings.proxy or "")
        watcher = KickViewerWatcher(self._api, candidate.slug, channel_id, livestream_id, vod_id)
        self._watcher = watcher
        self._set_status(f"Connecting viewer websocket for {candidate.slug}…")
        watcher.start()

        waited = 0.0
        while (
            not watcher.connected
            and not (watcher.task is not None and watcher.task.done())
            and waited < 30
        ):
            await asyncio.sleep(0.25)
            waited += 0.25
        if watcher.error is not None and watcher.task is not None and watcher.task.done():
            message = f"Kick viewer connection failed ({watcher.error}); check the session token"
            self._twitch.print(f"Kick: {message}")
            self._set_status("Kick watching unavailable", error=message)
            self._watcher = None
            await self._sleep(IDLE_INTERVAL)
            return
        if not watcher.connected:
            await self._stop_watcher()
            self._set_status(
                "Kick watching unavailable", error="Viewer websocket did not connect in time"
            )
            await self._sleep(IDLE_INTERVAL)
            return

        self._current_campaign_id = campaign.id
        self._current_channel = candidate.slug
        self._watching_since = datetime.now(timezone.utc).timestamp()
        self._set_status(f"Watching {candidate.slug} ({campaign.name})")
        self._twitch.print(f"Kick: watching {candidate.slug} for {campaign.name} (stream-less)")

        offline_checks = 0
        polls = 0
        try:
            while True:
                await self._sleep(POLL_INTERVAL)
                polls += 1
                if not self._enabled() or not self._token():
                    break
                if str(self._twitch.settings.proxy or "") != proxy_at_start:
                    break  # reconnect over the new proxy on the next cycle
                if watcher.error is not None and (
                    watcher.task is not None and watcher.task.done()
                ):
                    message = (
                        f"Kick viewer connection failed ({watcher.error}); "
                        "check the session token"
                    )
                    self._twitch.print(f"Kick: {message}")
                    self._set_status("Kick watching unavailable", error=message)
                    break
                if watcher.task is not None and watcher.task.done():
                    break

                progress = await self._fetch_progress()
                self._publish()
                if campaign.finished(progress.get(campaign.id)):
                    self._set_status(f"Finished {campaign.name}")
                    self._twitch.print(f"Kick: finished campaign {campaign.name}")
                    break
                if not self._is_selected(campaign):
                    self._twitch.print(
                        f"Kick: {campaign.name} is no longer in your game selection; stopping"
                    )
                    self._set_status(f"Skipping {campaign.name} (not in game selection)")
                    break
                if self._is_duplicated(campaign):
                    # Twitch picked this game/reward up since we started.
                    self._twitch.print(
                        f"Kick: {campaign.name} is also a Twitch target; stopping Kick watch"
                    )
                    self._set_status(f"Skipping {campaign.name} (also on Twitch)")
                    break
                rules = self._channel_rules()
                if not rules.allows(candidate.slug, candidate.username):
                    self._twitch.print(
                        f"Kick: {candidate.slug} is blocked or not a favourite anymore; switching"
                    )
                    break
                if polls % FAVOURITE_CHECK_POLLS == 0 and (
                    better := await self._better_favourite(campaign, candidate, rules)
                ):
                    self._twitch.print(f"Kick: favourite channel {better} is live; switching")
                    self._set_status(f"Switching to {better}")
                    break

                updated_status = await self._api.channel_status(candidate.slug)
                if updated_status is not None:
                    self._update_channel(campaign, candidate, updated_status)
                if updated_status is not None and updated_status.livestream_id:
                    await watcher.update(updated_status.livestream_id, updated_status.vod_id)
                if updated_status is not None and (
                    not updated_status.is_live
                    or not self._category_matches(updated_status, campaign.category_id)
                ):
                    offline_checks += 1
                    if offline_checks >= OFFLINE_CHECKS_TO_SWITCH:
                        self._set_status(f"{candidate.slug} went offline or changed category")
                        break
                else:
                    offline_checks = 0
        finally:
            with suppress(asyncio.CancelledError):
                await asyncio.shield(self._stop_watcher())
            if self._current_channel == candidate.slug:
                self._clear_current()
            self._publish()
