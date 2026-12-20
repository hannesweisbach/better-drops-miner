from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import shutil
import subprocess
import threading
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, TYPE_CHECKING

import aiohttp

from .constants import CALL, WORKING_DIR
from .selection import GameRules
from .utils import timestamp

if TYPE_CHECKING:
    from .twitch import Twitch

logger = logging.getLogger("TwitchDrops.kick")

KICK_API_BASE = "https://web.kick.com/api/v1"
KICK_CHANNEL_API = "https://kick.com/api/v2/channels"
KICK_CDN = "https://ext.cdn.kick.com"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
PROFILE_DIR = WORKING_DIR / "kick_chrome_profile"

POLL_INTERVAL = 30.0
IDLE_INTERVAL = 60.0
OFFLINE_CHECKS_TO_SWITCH = 2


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
        if progress is None:
            return False
        if progress.status == "claimed":
            return True
        if progress.rewards and all(r.claimed for r in progress.rewards.values()):
            return True
        return bool(self.rewards) and all(r.claimed for r in self.rewards)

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
        return {
            "id": self.id,
            "name": self.name,
            "game": {"id": self.category_id, "name": self.category_name},
            "game_image": self.game_image,
            "url": self.url,
            "status": self.status,
            "active": self.active,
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


@dataclass
class KickProgress:
    campaign_id: str
    status: str = "not_started"
    progress_units: int = 0
    rewards: dict[str, KickProgressReward] = field(default_factory=dict)


@dataclass
class KickChannelStatus:
    slug: str
    is_live: bool
    category_ids: list[int] = field(default_factory=list)
    viewer_count: int = 0


@dataclass
class KickStreamCandidate:
    slug: str
    username: str = ""
    title: str = ""
    viewer_count: int = 0
    category_id: int | None = None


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
                )
        result[str(item["id"])] = KickProgress(
            campaign_id=str(item["id"]),
            status=str(item.get("status") or "not_started"),
            progress_units=int(item.get("progress_units") or 0),
            rewards=rewards,
        )
    return result


def parse_channel_status(payload: Any, slug: str) -> KickChannelStatus:
    livestream = payload.get("livestream") if isinstance(payload, dict) else None
    if not isinstance(livestream, dict):
        return KickChannelStatus(slug=slug, is_live=False)
    category_ids: list[int] = []
    for category in livestream.get("categories") or []:
        if isinstance(category, dict) and isinstance(category.get("id"), int):
            category_ids.append(category["id"])
    return KickChannelStatus(
        slug=slug,
        is_live=bool(livestream.get("is_live")),
        category_ids=category_ids,
        viewer_count=int(livestream.get("viewer_count") or 0),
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
            )
        )
    return candidates


class KickApi:
    """Direct Kick API client (campaigns, progress, channel/category lookup)."""

    def __init__(self, token_supplier: Callable[[], str]):
        self._token_supplier = token_supplier
        self._session: aiohttp.ClientSession | None = None

    def _headers(self, *, authenticated: bool = False) -> dict[str, str]:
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
        return headers

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _get_json(self, url: str, *, authenticated: bool = False) -> Any:
        session = await self._get_session()
        async with session.get(url, headers=self._headers(authenticated=authenticated)) as response:
            if response.status >= 400:
                raise KickApiError(f"Kick API {url} returned HTTP {response.status}")
            return json.loads(await response.text())

    async def fetch_campaigns(self) -> list[KickCampaign]:
        return parse_campaigns(await self._get_json(f"{KICK_API_BASE}/drops/campaigns"))

    async def fetch_progress(self) -> dict[str, KickProgress]:
        return parse_progress(
            await self._get_json(f"{KICK_API_BASE}/drops/progress", authenticated=True)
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

    async def refresh_session(self) -> None:
        # Sessions carry no per-token state (auth is sent per request), so
        # switching tokens needs no session reset.
        return None


def _chrome_executable() -> str | None:
    for command in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
        path = shutil.which(command)
        if path:
            return path
    return None


def _chrome_major(executable: str | None) -> int | None:
    if not executable:
        return None
    try:
        proc = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, timeout=5
        )
    except Exception:
        return None
    match = re.search(r"(\d+)\.", (proc.stdout or "") + (proc.stderr or ""))
    return int(match.group(1)) if match else None


class KickWatchWorker(threading.Thread):
    """Plays one Kick channel in headless Chrome (muted, low quality).

    Kick credits drop watch time to real video playback, so unlike Twitch
    this cannot be faked with playlist requests; a browser is required.
    The driver is created and used only inside this thread.
    """

    def __init__(self, slug: str, session_token: str):
        super().__init__(daemon=True, name=f"KickWatch-{slug}")
        self.slug = slug
        self._session_token = session_token
        self._stop_event = threading.Event()
        self.ready = threading.Event()
        self.error: str | None = None

    def stop(self) -> None:
        self._stop_event.set()

    def _make_driver(self):  # noqa: ANN202 - driver type comes from the optional dep
        import undetected_chromedriver as uc

        opts = uc.ChromeOptions()
        with suppress(Exception):
            opts.add_argument("--headless=new")
        opts.add_argument("--window-size=640,360")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_argument("--log-level=3")
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        opts.add_argument(f"--user-data-dir={PROFILE_DIR}")
        executable = _chrome_executable()
        kwargs: dict[str, Any] = {"options": opts}
        if (major := _chrome_major(executable)) is not None:
            kwargs["version_main"] = major
        if executable:
            kwargs["browser_executable_path"] = executable
        return uc.Chrome(**kwargs)

    def _ensure_muted(self, driver: Any) -> None:
        with suppress(Exception):
            driver.execute_script(
                """
                var v = document.querySelector('video');
                if (v) {
                  try { v.muted = true; v.volume = 0; } catch (e) {}
                  v.style.opacity = '0';
                  v.style.width = '1px';
                  v.style.height = '1px';
                  v.style.position = 'fixed';
                  v.style.bottom = '0';
                  v.style.right = '0';
                  v.style.pointerEvents = 'none';
                }
                """
            )

    def run(self) -> None:
        try:
            driver = self._make_driver()
        except ImportError as exc:
            self.error = (
                "Kick watching unavailable: install the optional kick extra "
                f"and Google Chrome (pip install '.[kick]') ({exc})"
            )
            return
        except Exception as exc:
            self.error = f"Kick watching unavailable: Chrome failed to start ({exc})"
            return
        self.ready.set()
        try:
            driver.get("https://kick.com")
            self._stop_event.wait(1)
            if self._session_token and not self._stop_event.is_set():
                with suppress(Exception):
                    driver.add_cookie(
                        {
                            "name": "session_token",
                            "value": self._session_token,
                            "domain": ".kick.com",
                            "path": "/",
                            "secure": True,
                        }
                    )
                with suppress(Exception):
                    driver.refresh()
                    self._stop_event.wait(1)
            with suppress(Exception):
                driver.execute_script("sessionStorage.setItem('stream_quality', '160');")
            if not self._stop_event.is_set():
                driver.get(f"https://kick.com/{self.slug}")
            self._stop_event.wait(3)
            while not self._stop_event.is_set():
                self._ensure_muted(driver)
                self._stop_event.wait(5)
        except Exception as exc:
            if not self._stop_event.is_set():
                self.error = f"Kick playback failed: {exc}"
        finally:
            with suppress(Exception):
                driver.quit()


class KickMiner:
    """Coordinates Kick campaigns/progress polling and browser watching."""

    def __init__(self, twitch: "Twitch"):
        self._twitch = twitch
        self._api = KickApi(lambda: self._token())
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._worker: KickWatchWorker | None = None
        self._status: str = "Disabled"
        self._error: str | None = None
        self._campaigns: list[KickCampaign] = []
        self._progress: dict[str, KickProgress] = {}
        self._current_campaign_id: str | None = None
        self._current_channel: str | None = None
        self._watching_since: float | None = None
        self._progress_warned = False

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
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(self._task, return_exceptions=True)
        self._task = None
        await self._stop_worker()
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
            "campaigns": [
                campaign.to_snapshot(self._progress.get(campaign.id))
                for campaign in self._campaigns
                if campaign.ends_at is None or campaign.ends_at > datetime.now(timezone.utc)
            ],
        }

    def _publish(self) -> None:
        with suppress(Exception):
            self._twitch.gui.queue_snapshot("kick")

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
        return progress

    def _rules(self) -> GameRules:
        return GameRules(self._twitch.settings)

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

        candidates = [
            campaign
            for campaign in self._campaigns
            if campaign.active
            and not campaign.finished(self._progress.get(campaign.id))
            and self._is_selected(campaign, rules)
        ]
        candidates.sort(key=sort_key)
        return candidates[0] if candidates else None

    async def _candidates(self, campaign: KickCampaign) -> list[KickStreamCandidate]:
        if campaign.channels:
            return [
                KickStreamCandidate(
                    slug=channel["slug"],
                    username=channel.get("username") or channel["slug"],
                    category_id=campaign.category_id,
                )
                for channel in campaign.channels
            ]
        if campaign.category_id is None:
            return []
        return await self._api.live_streams(campaign.category_id)

    @staticmethod
    def _category_matches(status: KickChannelStatus | None, category_id: int | None) -> bool:
        if status is None or category_id is None or not status.category_ids:
            return True
        return category_id in status.category_ids

    async def _stop_worker(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        worker.stop()
        with suppress(Exception):
            await asyncio.wait_for(asyncio.to_thread(worker.join, 10), timeout=12)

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
            self._set_status("No active Kick campaigns to mine")
            await self._sleep(IDLE_INTERVAL)
            return

        candidates = await self._candidates(campaign)
        for candidate in candidates:
            if not self._enabled() or not self._token():
                return
            status = await self._api.channel_status(candidate.slug)
            if status is not None and not status.is_live:
                continue
            if not self._category_matches(status, campaign.category_id):
                continue
            await self._watch(campaign, candidate)
            return

        self._set_status(f"No live channels for {campaign.name}")
        await self._sleep(IDLE_INTERVAL)

    async def _watch(self, campaign: KickCampaign, candidate: KickStreamCandidate) -> None:
        token = self._token()
        worker = KickWatchWorker(candidate.slug, token)
        self._worker = worker
        worker.start()
        self._set_status(f"Starting Chrome for {candidate.slug}…")

        # Wait for the browser to come up (or report why it cannot).
        waited = 0.0
        while not worker.ready.is_set() and worker.error is None and worker.is_alive() and waited < 30:
            await asyncio.sleep(0.25)
            waited += 0.25
        if worker.error is not None:
            self._worker = None
            self._twitch.print(f"Kick: {worker.error}")
            self._set_status("Kick watching unavailable", error=worker.error)
            await self._sleep(IDLE_INTERVAL)
            return
        if not worker.ready.is_set():
            await self._stop_worker()
            self._set_status("Kick watching unavailable", error="Chrome did not start in time")
            await self._sleep(IDLE_INTERVAL)
            return

        self._current_campaign_id = campaign.id
        self._current_channel = candidate.slug
        self._watching_since = datetime.now(timezone.utc).timestamp()
        self._set_status(f"Watching {candidate.slug} ({campaign.name})")
        self._twitch.print(f"Kick: watching {candidate.slug} for {campaign.name}")

        offline_checks = 0
        try:
            while True:
                await self._sleep(POLL_INTERVAL)
                if not self._enabled() or self._token() != token:
                    break
                if worker.error is not None:
                    self._twitch.print(f"Kick: {worker.error}")
                    self._set_status("Kick watching unavailable", error=worker.error)
                    break
                if not worker.is_alive():
                    break

                progress = await self._fetch_progress()
                self._publish()
                if campaign.finished(progress.get(campaign.id)):
                    self._set_status(f"Finished {campaign.name}")
                    self._twitch.print(f"Kick: finished campaign {campaign.name}")
                    break

                status = await self._api.channel_status(candidate.slug)
                if status is not None and (
                    not status.is_live or not self._category_matches(status, campaign.category_id)
                ):
                    offline_checks += 1
                    if offline_checks >= OFFLINE_CHECKS_TO_SWITCH:
                        self._set_status(f"{candidate.slug} went offline or changed category")
                        break
                else:
                    offline_checks = 0
        finally:
            await self._stop_worker()
            if self._current_channel == candidate.slug:
                self._clear_current()
            self._publish()
