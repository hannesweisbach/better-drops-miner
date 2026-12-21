from __future__ import annotations

import re
import json
import asyncio
import logging
from time import time
from copy import deepcopy
from itertools import chain
from functools import partial
from collections import abc, deque, OrderedDict
from datetime import datetime, timedelta, timezone
from contextlib import suppress, asynccontextmanager
from typing import Any, Literal, Final, NoReturn, overload, cast, TYPE_CHECKING

import aiohttp
from yarl import URL

from .kick import KickMiner
from .translate import _
from .webgui import HeadlessGUI
from .channel import Channel
from .websocket import WebsocketPool
from .inventory import DropsCampaign
from .selection import ChannelRules, GameRules
from .exceptions import (
    ExitRequest,
    GQLException,
    ReloadRequest,
    LoginException,
    MinerException,
    RequestInvalid,
    CaptchaRequired,
    RequestException,
)
from .utils import (
    CHARS_HEX_LOWER,
    chunk,
    timestamp,
    create_nonce,
    task_wrapper,
    RateLimiter,
    AwaitableValue,
    ExponentialBackoff,
)
from .constants import (
    CALL,
    MAX_INT,
    DUMP_PATH,
    COOKIES_PATH,
    MAX_CHANNELS,
    GQL_QUERIES,
    WATCH_INTERVAL,
    State,
    ClientType,
    WebsocketTopic,
)

if TYPE_CHECKING:
    from .utils import Game
    from .webgui import LoginFlow
    from .channel import Stream
    from .settings import Settings
    from .inventory import TimedDrop
    from .constants import ClientInfo, JsonType, GQLOperation


logger = logging.getLogger("TwitchDrops")
gql_logger = logging.getLogger("TwitchDrops.gql")

# Request timeouts scale automatically: the scale grows when requests time
# out or run close to the limit, and shrinks back after a streak of fast
# successes. Bounds preserve the range of the old manual quality setting.
TIMEOUT_SCALE_MIN = 1.0
TIMEOUT_SCALE_MAX = 6.0
TIMEOUT_GROWTH = 1.5
TIMEOUT_SHRINK = 0.8
TIMEOUT_FAST_STREAK = 20


class SkipExtraJsonDecoder(json.JSONDecoder):
    def decode(self, s: str, *args):
        # skip whitespace check
        obj, end = self.raw_decode(s)
        return obj


SAFE_LOADS = lambda s: json.loads(s, cls=SkipExtraJsonDecoder)


class _AuthState:
    def __init__(self, twitch: Twitch):
        self._twitch: Twitch = twitch
        self._lock = asyncio.Lock()
        self._logged_in = asyncio.Event()
        self.user_id: int
        self.device_id: str
        self.session_id: str
        self.access_token: str
        self.client_version: str

    def _hasattrs(self, *attrs: str) -> bool:
        return all(hasattr(self, attr) for attr in attrs)

    def _delattrs(self, *attrs: str) -> None:
        for attr in attrs:
            if hasattr(self, attr):
                delattr(self, attr)

    def invalidate(self, *, delete_cookies: bool = False) -> None:
        self._delattrs("access_token", "user_id")
        self._logged_in.clear()
        self._twitch.gui.set_invalidate_enabled(False)
        if delete_cookies:
            session = self._twitch._session
            if session is not None:
                jar = cast(aiohttp.CookieJar, session.cookie_jar)
                jar.clear()
                COOKIES_PATH.unlink(missing_ok=True)

    def clear(self) -> None:
        self._delattrs(
            "user_id",
            "device_id",
            "session_id",
            "access_token",
            "client_version",
        )
        self._logged_in.clear()
        self._twitch.gui.set_invalidate_enabled(False)

    async def _oauth_login(self) -> str:
        login_form: LoginFlow = self._twitch.gui.login
        client_info: ClientInfo = self._twitch._client_type
        # Twitch disabled the device code flow for the ANDROID_APP client, but the
        # implicit grant flow still works as long as the redirect URI matches the
        # one registered for the client. The user authorizes in their own browser
        # and pastes the resulting redirect URL back into the web UI.
        page_url = URL("https://id.twitch.tv/oauth2/authorize").with_query(
            client_id=client_info.CLIENT_ID,
            redirect_uri="https://www.twitch.tv/",
            response_type="token",
            scope="",  # no scopes needed
        )
        while True:
            redirect_url = await login_form.ask_redirect_url(page_url)
            match = re.search(r"(?:^|[#&?])access_token=([^&\s]+)", redirect_url)
            if match is not None:
                self.access_token = match.group(1)
                return self.access_token
            self._twitch.print(
                "No access token found in the pasted URL, please try again."
            )
            login_form.set_error(
                "No access token was found in the pasted URL. "
                "Paste the full address you were redirected to."
            )

    async def _login(self) -> str:
        logger.info("Login flow started")
        gui_print = self._twitch.gui.print
        login_form: LoginFlow = self._twitch.gui.login
        client_info: ClientInfo = self._twitch._client_type

        token_kind: str = ''
        use_chrome: bool = False
        payload: JsonType = {
            # username and password are added later
            # "username": str,
            # "password": str,
            # client ID to-be associated with the access token
            "client_id": client_info.CLIENT_ID,
            "undelete_user": False,  # purpose unknown
            "remember_me": True,  # persist the session via the cookie
            # "authy_token": str,  # 2FA token
            # "twitchguard_code": str,  # email code
            # "captcha": str,  # self-fed captcha
            # 'force_twitchguard': False,  # force email code confirmation
        }

        while True:
            login_data = await login_form.ask_login()
            payload["username"] = login_data.username
            payload["password"] = login_data.password
            # reinstate the 2FA token, if present
            payload.pop("authy_token", None)
            payload.pop("twitchguard_code", None)
            if login_data.token:
                # if there's no token kind set yet, and the user has entered a token,
                # we can immediately assume it's an authenticator token and not an email one
                if not token_kind:
                    token_kind = "authy"
                if token_kind == "authy":
                    payload["authy_token"] = login_data.token
                elif token_kind == "email":
                    payload["twitchguard_code"] = login_data.token

            # use fancy headers to mimic the twitch android app
            headers = {
                "Accept": "application/vnd.twitchtv.v3+json",
                "Accept-Encoding": "gzip",
                "Accept-Language": "en-US",
                "Client-Id": client_info.CLIENT_ID,
                "Content-Type": "application/json; charset=UTF-8",
                "Host": "passport.twitch.tv",
                "User-Agent": client_info.USER_AGENT,
                "X-Device-Id": self.device_id,
                # "X-Device-Id": ''.join(random.choices('0123456789abcdef', k=32)),
            }
            async with self._twitch.request(
                "POST", "https://passport.twitch.tv/login", headers=headers, json=payload
            ) as response:
                login_response: JsonType = await response.json(loads=SAFE_LOADS)

            # Feed this back in to avoid running into CAPTCHA if possible
            if "captcha_proof" in login_response:
                payload["captcha"] = {"proof": login_response["captcha_proof"]}

            # Error handling
            if "error_code" in login_response:
                error_code: int = login_response["error_code"]
                logger.info(f"Login error code: {error_code}")
                if error_code == 1000:
                    logger.info("1000: CAPTCHA is required")
                    use_chrome = True
                    break
                elif error_code in (2004, 3001):
                    logger.info("3001: Login failed due to incorrect username or password")
                    gui_print(_("login", "incorrect_login_pass"))
                    if error_code == 2004:
                        # invalid username
                        login_form.clear(login=True)
                    login_form.clear(password=True)
                    continue
                elif error_code in (
                    3012,  # Invalid authy token
                    3023,  # Invalid email code
                ):
                    logger.info("3012/23: Login failed due to incorrect 2FA code")
                    if error_code == 3023:
                        token_kind = "email"
                        gui_print(_("login", "incorrect_email_code"))
                    else:
                        token_kind = "authy"
                        gui_print(_("login", "incorrect_twofa_code"))
                    login_form.clear(token=True)
                    continue
                elif error_code in (
                    3011,  # Authy token needed
                    3022,  # Email code needed
                ):
                    # 2FA handling
                    logger.info("3011/22: 2FA token required")
                    # user didn't provide a token, so ask them for it
                    if error_code == 3022:
                        token_kind = "email"
                        gui_print(_("login", "email_code_required"))
                    else:
                        token_kind = "authy"
                        gui_print(_("login", "twofa_code_required"))
                    continue
                elif error_code >= 5000:
                    # Special errors, usually from Twitch telling the user to "go away"
                    # We print the code out to inform the user, and just use chrome flow instead
                    # {
                    #     "error_code":5023,
                    #     "error":"Please update your app to continue",
                    #     "error_description":"client is not supported for this feature"
                    # }
                    # {
                    #     "error_code":5027,
                    #     "error":"Please update your app to continue",
                    #     "error_description":"client blocked from this operation"
                    # }
                    gui_print(_("login", "error_code").format(error_code=error_code))
                    logger.info(str(login_response))
                    use_chrome = True
                    break
                else:
                    ext_msg = str(login_response)
                    logger.info(ext_msg)
                    raise LoginException(ext_msg)
            # Success handling
            if "access_token" in login_response:
                self.access_token = cast(str, login_response["access_token"])
                logger.info("Access token granted")
                login_form.clear()
                break

        if use_chrome:
            # await self._chrome_login()
            raise CaptchaRequired()

        if hasattr(self, "access_token"):
            return self.access_token
        raise LoginException("Login flow finished without setting the access token")

    def headers(self, *, user_agent: str = '', gql: bool = False) -> JsonType:
        client_info: ClientInfo = self._twitch._client_type
        headers = {
            "Accept": "*/*",
            "Accept-Encoding": "gzip",
            "Accept-Language": "en-US",
            "Pragma": "no-cache",
            "Cache-Control": "no-cache",
            "Client-Id": client_info.CLIENT_ID,
        }
        if user_agent:
            headers["User-Agent"] = user_agent
        if hasattr(self, "session_id"):
            headers["Client-Session-Id"] = self.session_id
        # if hasattr(self, "client_version"):
            # headers["Client-Version"] = self.client_version
        if hasattr(self, "device_id"):
            headers["X-Device-Id"] = self.device_id
        if gql:
            headers["Origin"] = str(client_info.CLIENT_URL)
            headers["Referer"] = str(client_info.CLIENT_URL)
            headers["Authorization"] = f"OAuth {self.access_token}"
        return headers

    async def validate(self):
        async with self._lock:
            await self._validate()

    async def _validate(self):
        if not hasattr(self, "session_id"):
            self.session_id = create_nonce(CHARS_HEX_LOWER, 16)
        # Always initialize these up front. Previously they were only assigned when
        # device_id/access_token/user_id were all missing, causing UnboundLocalError
        # when restoring a partially cached auth state.
        session = await self._twitch.get_session()
        jar = cast(aiohttp.CookieJar, session.cookie_jar)
        client_info: ClientInfo = self._twitch._client_type
        if not self._hasattrs("device_id"):
            async with self._twitch.request(
                "GET", client_info.CLIENT_URL, headers=self.headers()
            ) as response:
                page_html = await response.text("utf8")
                assert page_html is not None
            #     match = re.search(r'twilightBuildID="([-a-z0-9]+)"', page_html)
            # if match is None:
            #     raise MinerException("Unable to extract client_version")
            # self.client_version = match.group(1)
            # doing the request ends up setting the "unique_id" value in the cookie
            cookie = jar.filter_cookies(client_info.CLIENT_URL)
            if "unique_id" not in cookie:
                raise MinerException("Unable to obtain the device ID cookie from Twitch")
            self.device_id = cookie["unique_id"].value
        if not self._hasattrs("access_token", "user_id"):
            # looks like we're missing something
            login_form: LoginFlow = self._twitch.gui.login
            logger.info("Checking login")
            login_form.update(_("gui", "login", "logging_in"), None)
            for client_mismatch_attempt in range(2):
                while True:
                    cookie = jar.filter_cookies(client_info.CLIENT_URL)
                    if "auth-token" not in cookie:
                        self.access_token = await self._oauth_login()
                        cookie["auth-token"] = self.access_token
                    elif not hasattr(self, "access_token"):
                        logger.info("Restoring session from cookie")
                        self.access_token = cookie["auth-token"].value
                    # validate the auth token, by obtaining user_id
                    async with self._twitch.request(
                        "GET",
                        "https://id.twitch.tv/oauth2/validate",
                        headers={"Authorization": f"OAuth {self.access_token}"}
                    ) as response:
                        if response.status == 401:
                            # the access token we have is invalid - clear the cookie and reauth
                            logger.info("Restored session is invalid")
                            assert client_info.CLIENT_URL.host is not None
                            jar.clear_domain(client_info.CLIENT_URL.host)
                            self._delattrs("access_token")
                            COOKIES_PATH.unlink(missing_ok=True)
                            login_form.set_error(
                                "The Twitch authorization token was rejected. "
                                "Please authorize again."
                            )
                            login_form.update(
                                _("gui", "login", "required"), None
                            )
                            continue
                        elif response.status == 200:
                            validate_response = await response.json()
                            break
                        else:
                            raise RuntimeError(
                                "Login validation failed with status "
                                f"{response.status}"
                            )
                # ensure the cookie's client ID matches the currently selected client
                if validate_response.get("client_id") == client_info.CLIENT_ID:
                    break
                # otherwise, we need to delete the entire cookie file and clear the jar
                logger.info("Cookie client ID mismatch")
                jar.clear()
                COOKIES_PATH.unlink(missing_ok=True)
                self._delattrs("access_token", "user_id")
                login_form.set_error(
                    "The Twitch authorization token belongs to another client. "
                    "Please authorize again."
                )
            else:
                raise RuntimeError("Login verification failure (step #1)")
            self.user_id = int(validate_response["user_id"])
            cookie["persistent"] = str(self.user_id)
            logger.info(f"Login successful, user ID: {self.user_id}")
            login_form.update(_("gui", "login", "logged_in"), self.user_id)
            # update our cookie and save it
            jar.update_cookies(cookie, client_info.CLIENT_URL)
            jar.save(COOKIES_PATH)
        else:
            self._twitch.gui.login.update(_("gui", "login", "logged_in"), self.user_id)
        self._twitch.gui.set_invalidate_enabled(True)
        self._logged_in.set()


class Twitch:
    def __init__(self, settings: Settings):
        self.settings: Settings = settings
        # State management
        self._state: State = State.IDLE
        self._state_change = asyncio.Event()
        self.wanted_games: list[Game] = []
        # set by the web UI: write dump.dat on the next inventory fetch
        self._dump_requested: bool = False
        # favourite/blocked channels; rebuilt from the settings on every games update
        self.channel_rules: ChannelRules = ChannelRules(settings)
        # favourite channel name -> (id, login, display name), None if unknown to Twitch
        self._favourite_ids: dict[str, tuple[int, str, str | None] | None] = {}
        self.inventory: list[DropsCampaign] = []
        self._drops: dict[str, TimedDrop] = {}
        self._campaigns: dict[str, DropsCampaign] = {}
        self._mnt_triggers: deque[datetime] = deque()
        # NOTE: GQL is pretty volatile and breaks everything if one runs into their rate limit.
        # Do not modify the default, safe values.
        self._qgl_limiter = RateLimiter(capacity=5, window=1)
        # Client type, session and auth
        self._client_type: ClientInfo = ClientType.ANDROID_APP
        self._session: aiohttp.ClientSession | None = None
        # Automatic request-timeout adaptation (see _note_request_*).
        self._timeout_scale: float = TIMEOUT_SCALE_MIN
        self._timeout_fast_streak: int = 0
        self._auth_state: _AuthState = _AuthState(self)
        # GUI
        self.gui = HeadlessGUI(self)
        # Storing and watching channels
        self.channels: OrderedDict[int, Channel] = OrderedDict()
        self.watching_channel: AwaitableValue[Channel] = AwaitableValue()
        self._watching_task: asyncio.Task[None] | None = None
        self._watching_restart = asyncio.Event()
        # Websocket
        self.websocket = WebsocketPool(self)
        # Kick drops (independent task, started by _run when enabled)
        self.kick = KickMiner(self)
        # Maintenance task
        self._mnt_task: asyncio.Task[None] | None = None
        # Fatal error recorded by critical task wrappers
        self._fatal_error: BaseException | None = None

    def record_fatal_error(self, exc: BaseException) -> None:
        self._fatal_error = exc
        self.gui.report_fatal_error(exc)

    async def get_session(self) -> aiohttp.ClientSession:
        if (session := self._session) is not None:
            if session.closed:
                raise RuntimeError("Session is closed")
            return session
        # load in cookies
        cookie_jar = aiohttp.CookieJar()
        try:
            if COOKIES_PATH.exists():
                cookie_jar.load(COOKIES_PATH)
        except Exception:
            # if loading in the cookies file ends up in an error, just ignore it
            # clear the jar, just in case
            cookie_jar.clear()
        timeout = self._session_timeout(self._timeout_scale)
        # create session, limited to 50 connections at maximum
        connector = aiohttp.TCPConnector(limit=50)
        self._session = aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            cookie_jar=cookie_jar,
            headers={"User-Agent": self._client_type.USER_AGENT},
        )
        return self._session

    @staticmethod
    def _session_timeout(scale: float) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(sock_connect=5 * scale, total=10 * scale)

    def _apply_timeout_scale(self) -> None:
        """Push the current timeout scale onto the live session, if any.

        aiohttp exposes the session timeout as a read-only property, so the
        private attribute has to be replaced (same pattern as the private
        cookie-jar access in shutdown()). Requests already in flight keep
        their original timeout; later requests use the new one.
        """
        session = self._session
        if session is None or session.closed:
            return
        session._timeout = self._session_timeout(self._timeout_scale)

    def _set_timeout_scale(self, scale: float) -> None:
        scale = min(TIMEOUT_SCALE_MAX, max(TIMEOUT_SCALE_MIN, scale))
        if scale == self._timeout_scale:
            return
        self._timeout_scale = scale
        self._apply_timeout_scale()
        logger.log(
            CALL, f"Request timeout scale adjusted to {scale:.2f} (total {10 * scale:.0f}s)"
        )

    def _note_request_success(self, duration: float) -> None:
        total = 10 * self._timeout_scale
        if duration > total / 2:
            # Uncomfortably close to the limit: leave more headroom.
            self._timeout_fast_streak = 0
            self._set_timeout_scale(self._timeout_scale * TIMEOUT_GROWTH)
        elif duration < total / 4:
            self._timeout_fast_streak += 1
            if self._timeout_fast_streak >= TIMEOUT_FAST_STREAK:
                self._timeout_fast_streak = 0
                self._set_timeout_scale(self._timeout_scale * TIMEOUT_SHRINK)
        else:
            self._timeout_fast_streak = 0

    def _note_request_failure(self) -> None:
        self._timeout_fast_streak = 0
        self._set_timeout_scale(self._timeout_scale * TIMEOUT_GROWTH)

    async def shutdown(self) -> None:
        start_time = time()
        self.stop_watching()
        tasks_to_stop: list[asyncio.Task[Any]] = []
        if self._watching_task is not None:
            tasks_to_stop.append(self._watching_task)
            self._watching_task = None
        if self._mnt_task is not None:
            tasks_to_stop.append(self._mnt_task)
            self._mnt_task = None
        for task in tasks_to_stop:
            if not task.done():
                task.cancel()
        if tasks_to_stop:
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_stop, return_exceptions=True), timeout=3
                )
        # stop Kick watching, websocket, close session and save cookies
        await self.kick.stop()
        await self.websocket.stop(clear_topics=True)
        if self._session is not None:
            cookie_jar = cast(aiohttp.CookieJar, self._session.cookie_jar)
            # clear empty cookie entries off the cookies file before saving
            # NOTE: Unfortunately, aiohttp provides no easy way of clearing empty cookies,
            # so we need to access the private '_cookies' attribute for this.
            for cookie_key, cookie in list(cookie_jar._cookies.items()):
                if not cookie:
                    del cookie_jar._cookies[cookie_key]
            try:
                cookie_jar.save(COOKIES_PATH)
            except Exception:
                logger.exception("Failed to save cookies")
            await self._session.close()
            self._session = None
        self._drops.clear()
        self._campaigns.clear()
        self.channels.clear()
        self.inventory.clear()
        self._auth_state.clear()
        self.wanted_games.clear()
        self._mnt_triggers.clear()
        self._timeout_scale = TIMEOUT_SCALE_MIN
        self._timeout_fast_streak = 0
        # wait at least half a second + whatever it takes to complete the closing
        # this allows aiohttp to safely close the session
        await asyncio.sleep(max(0.0, start_time + 0.5 - time()))

    def wait_until_login(self) -> abc.Coroutine[Any, Any, Literal[True]]:
        return self._auth_state._logged_in.wait()

    def change_state(self, state: State) -> None:
        if self._state is not State.EXIT:
            # prevent state changing once we switch to exit state
            self._state = state
        self._state_change.set()

    def state_change(self, state: State) -> abc.Callable[[], None]:
        # this is identical to change_state, but defers the call
        # perfect for GUI usage
        return partial(self.change_state, state)

    def close(self):
        """
        Called when the application is requested to close by the user,
        usually by the console or application window being closed.
        """
        self.change_state(State.EXIT)

    def prevent_close(self):
        """
        Called when the application window has to be prevented from closing, even after the user
        closes it with X. Usually used solely to display tracebacks from the closing sequence.
        """
        self.gui.prevent_close()

    def print(self, message: str):
        """
        Can be used to print messages within the GUI.
        """
        self.gui.print(message)

    def save(self, *, force: bool = False) -> None:
        """
        Saves the application state.
        """
        self.gui.save(force=force)
        self.settings.save(force=force)

    def get_priority(self, channel: Channel) -> int:
        """
        Return a priority number for a given channel.

        0 has the highest priority.
        Higher numbers -> lower priority.
        MAX_INT (a really big number) signifies the lowest possible priority.
        """
        if (
            (game := channel.game) is None  # None when OFFLINE or no game set
            or game not in self.wanted_games  # we don't care about the played game
        ):
            return MAX_INT
        return self.wanted_games.index(game)

    @staticmethod
    def channel_names(channel: Channel) -> tuple[str, str]:
        """The names a channel can be listed by in the favourite/blocked lists."""
        return (channel._login, channel.name)

    def _switch_key(self, channel: Channel) -> tuple[int, bool, int]:
        """
        Lower is better: the game's priority, then ACL-based channels, then favourites.
        Viewer counts are left out on purpose: they change all the time and
        must not make the miner hop between channels of the same game.
        """
        return (
            self.get_priority(channel),
            not channel.acl_based,
            self.channel_rules.preference(*self.channel_names(channel)),
        )

    def channel_sort_key(self, channel: Channel) -> tuple[Any, ...]:
        """The order channels are considered in: _switch_key, then viewers."""
        rules = self.channel_rules
        return (
            self.get_priority(channel),
            not channel.acl_based,
            *rules.sort_key(*self.channel_names(channel), viewers=channel.viewers),
        )

    def _unsubscribe_channels(self, channels: abc.Iterable[Channel]) -> None:
        topics: list[str] = []
        for channel in channels:
            topics.append(WebsocketTopic.as_str("Channel", "StreamState", channel.id))
            topics.append(WebsocketTopic.as_str("Channel", "StreamUpdate", channel.id))
        if topics:
            self.websocket.remove_topics(topics)

    async def _resolve_favourites(self, names: list[str]) -> None:
        """Look up the Twitch ids of favourite channels that weren't looked up yet."""
        missing = [name for name in names if name not in self._favourite_ids]
        for names_chunk in chunk(missing, 20):
            ops: list[GQLOperation] = [
                GQL_QUERIES["GetStreamInfo"].with_variables({"channel": name})
                for name in names_chunk
            ]
            responses = await self.gql_request(ops)
            for name, response in zip(names_chunk, responses):
                data = response.get("data") if isinstance(response, dict) else None
                user = data.get("user") if isinstance(data, dict) else None
                if isinstance(user, dict) and user.get("id") is not None:
                    self._favourite_ids[name] = (
                        int(user["id"]), str(user.get("login") or name), user.get("displayName")
                    )
                else:
                    self._favourite_ids[name] = None
                    logger.info(f"Favourite channel not found on Twitch: {name}")

    async def favourite_channels(self, known: abc.Iterable[Channel]) -> set[Channel]:
        """
        Favourite channels missing from known, with their online status checked.

        The game directory lists only the biggest channels of a game, so
        favourites are looked up by name; like ACL channels, they stay in the
        channel list while offline, to be switched to when they go live.
        """
        names = self.channel_rules.favourites
        if not names:
            return set()
        try:
            await self._resolve_favourites(names)
        except (GQLException, MinerException) as exc:
            logger.warning(f"Favourite channels lookup failed: {exc}")
        known_ids = {channel.id for channel in known}
        favourites: set[Channel] = set()
        for name in names:
            entry = self._favourite_ids.get(name)
            if entry is None or entry[0] in known_ids:
                continue
            channel_id, login, display_name = entry
            favourites.add(Channel(self, id=channel_id, login=login, display_name=display_name))
        await self.bulk_check_online(favourites)
        return favourites

    def request_dump(self) -> bool:
        """
        Write dump.dat, like --dump but without exiting. Twitch's data is fetched
        anew, so the file is written by the next inventory fetch (True); when
        Twitch can't fetch (disabled, logged out), Kick's data is written now (False).
        """
        if (
            self.settings.twitch_enabled
            and self._auth_state._logged_in.is_set()
            and self._state is not State.EXIT
        ):
            self._dump_requested = True
            self.gui.dump_started()
            self.change_state(State.INVENTORY_FETCH)
            return True
        self._write_dump([], append=False)
        return False

    def _write_dump(self, parts: list[Any], *, append: bool) -> None:
        if not append:
            # requested from the web UI: add Kick's data as well
            parts = [*parts, {"kick": self.kick.dump_data()}]
        with open(DUMP_PATH, 'a' if append else 'w', encoding="utf8") as file:
            for index, part in enumerate(parts):
                if index:
                    file.write("\n\n")  # add 2x new line spacer
                json.dump(part, file, indent=4, sort_keys=True, default=str)
            file.write("\n")
        if not append:
            self.gui.dump_written()

    async def run(self):
        if self.settings.dump:
            with open(DUMP_PATH, 'w', encoding="utf8"):
                # replace the existing file with an empty one
                pass
        while True:
            try:
                await self._run()
                break
            except ReloadRequest:
                await self.shutdown()
            except ExitRequest:
                break
            except aiohttp.ContentTypeError as exc:
                raise RequestException(_("login", "unexpected_content")) from exc

    async def _run(self):
        """
        Main method that runs the whole client.

        Here, we manage several things, specifically:
        • Fetching the drops inventory to make sure that everything we can claim, is claimed
        • Selecting a stream to watch, and watching it
        • Changing the stream that's being watched if necessary
        """
        self.gui.start()
        self.kick.start()
        # While Twitch is disabled in Settings, don't force a login; poll so
        # re-enabling (or closing) wakes us up without a missed-event race.
        while not self.settings.twitch_enabled:
            if self._state is State.EXIT or self.gui.close_requested:
                return
            self.gui.tray.change_icon("idle")
            self.gui.status.update("Twitch disabled")
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._state_change.wait(), timeout=5)
            self._state_change.clear()
        auth_state = await self.get_auth()
        await self.websocket.start()
        # NOTE: watch task is explicitly restarted on each new run
        if self._watching_task is not None:
            self._watching_task.cancel()
        self._watching_task = asyncio.create_task(self._watch_loop())
        # Add default topics
        self.websocket.add_topics([
            WebsocketTopic("User", "Drops", auth_state.user_id, self.process_drops),
            WebsocketTopic(
                "User", "Notifications", auth_state.user_id, self.process_notifications
            ),
        ])
        full_cleanup: bool = False
        channels: Final[OrderedDict[int, Channel]] = self.channels
        self.change_state(State.INVENTORY_FETCH)
        while True:
            if not self.settings.twitch_enabled and self._state is not State.EXIT:
                # Disabled mid-run: park in IDLE until re-enabled/exit. Assign
                # _state directly so change_state doesn't re-set the event
                # and spin the loop; the wait happens at the loop bottom.
                self.gui.tray.change_icon("idle")
                self.gui.status.update("Twitch disabled")
                self.stop_watching()
                self._state = State.IDLE
                self._state_change.clear()
            elif self._state is State.IDLE:
                if self.settings.dump:
                    self.gui.close()
                    continue
                self.gui.tray.change_icon("idle")
                self.gui.status.update(_("gui", "status", "idle"))
                self.stop_watching()
                # clear the flag and wait until it's set again
                self._state_change.clear()
            elif self._state is State.INVENTORY_FETCH:
                self.gui.tray.change_icon("maint")
                # ensure the websocket is running
                await self.websocket.start()
                await self.fetch_inventory()
                self.gui.set_games(set(campaign.game for campaign in self.inventory))
                # Save state on every inventory fetch
                self.save()
                self.change_state(State.GAMES_UPDATE)
            elif self._state is State.GAMES_UPDATE:
                # claim drops from expired and active campaigns
                for campaign in self.inventory:
                    if not campaign.upcoming:
                        for drop in campaign.drops:
                            if drop.can_claim:
                                await drop.claim()
                # figure out which games we want, in the configured order
                self.wanted_games.clear()
                self.channel_rules = ChannelRules(self.settings)
                rules = GameRules(self.settings)
                next_hour = datetime.now(timezone.utc) + timedelta(hours=1)
                sorted_campaigns: list[DropsCampaign] = sorted(
                    self.inventory,
                    key=lambda c: rules.sort_key(c.game.name, c.ends_at, c.availability),
                )
                for campaign in sorted_campaigns:
                    game: Game = campaign.game
                    if (
                        game not in self.wanted_games  # isn't already there
                        and rules.allows(game.name)  # is selected / isn't excluded
                        # and can be progressed within the next hour
                        and campaign.can_earn_within(next_hour)
                    ):
                        self.wanted_games.append(game)
                full_cleanup = True
                self.restart_watching()
                self.change_state(State.CHANNELS_CLEANUP)
            elif self._state is State.CHANNELS_CLEANUP:
                self.gui.status.update(_("gui", "status", "cleanup"))
                if not self.wanted_games or full_cleanup:
                    # no games selected or we're doing full cleanup: remove everything
                    to_remove_channels: list[Channel] = list(channels.values())
                else:
                    # remove all channels that:
                    to_remove_channels = [
                        channel
                        for channel in channels.values()
                        if (
                            not channel.acl_based  # aren't ACL-based
                            # aren't favourites
                            and not self.channel_rules.is_favourite(*self.channel_names(channel))
                            and (
                                channel.offline  # and are offline
                                # or online but aren't streaming the game we want anymore
                                or (channel.game is None or channel.game not in self.wanted_games)
                            )
                        )
                    ]
                full_cleanup = False
                if to_remove_channels:
                    self._unsubscribe_channels(to_remove_channels)
                    for channel in to_remove_channels:
                        del channels[channel.id]
                        channel.remove()
                    del to_remove_channels
                if self.wanted_games:
                    self.change_state(State.CHANNELS_FETCH)
                else:
                    # with no games available, we switch to IDLE after cleanup
                    self.print(_("status", "no_campaign"))
                    self.change_state(State.IDLE)
            elif self._state is State.CHANNELS_FETCH:
                self.gui.status.update(_("gui", "status", "gathering"))
                # start with all current channels, clear the memory and GUI
                new_channels: set[Channel] = set(channels.values())
                channels.clear()
                self.gui.channels.clear()
                # gather and add ACL channels from campaigns
                # NOTE: we consider only campaigns that can be progressed
                # NOTE: we use another set so that we can set them online separately
                no_acl: set[Game] = set()
                acl_channels: set[Channel] = set()
                next_hour = datetime.now(timezone.utc) + timedelta(hours=1)
                for campaign in self.inventory:
                    if (
                        campaign.game in self.wanted_games
                        and campaign.can_earn_within(next_hour)
                    ):
                        if campaign.allowed_channels:
                            acl_channels.update(campaign.allowed_channels)
                        else:
                            no_acl.add(campaign.game)
                # remove all ACL channels that already exist from the other set
                acl_channels.difference_update(new_channels)
                # use the other set to set them online if possible
                await self.bulk_check_online(acl_channels)
                # finally, add them as new channels
                new_channels.update(acl_channels)
                for game in no_acl:
                    # for every campaign without an ACL, for it's game,
                    # add a list of live channels with drops enabled
                    new_channels.update(await self.get_live_streams(game, drops_enabled=True))
                # favourite channels the directory didn't list
                new_channels.update(await self.favourite_channels(new_channels))
                # drop blocked channels (and non-favourites, when watching favourites only)
                channel_rules = self.channel_rules
                to_remove_channels = [
                    channel
                    for channel in new_channels
                    if not channel_rules.allows(*self.channel_names(channel))
                ]
                new_channels.difference_update(to_remove_channels)
                # sort them by game priority, ACL, favourites and viewers
                # NOTE: offline channels have no game, so they end up at the bottom
                ordered_channels: list[Channel] = sorted(
                    new_channels, key=self.channel_sort_key
                )
                # ensure that we won't end up with more channels than we can handle
                # NOTE: we trim from the end because that's where the non-priority,
                # offline (or online but low viewers) channels end up; favourites
                # are kept, even offline, so a favourite going live is noticed
                favourite_channels = [
                    channel
                    for channel in ordered_channels
                    if channel_rules.is_favourite(*self.channel_names(channel))
                ][:MAX_CHANNELS]
                other_channels = [
                    channel for channel in ordered_channels if channel not in favourite_channels
                ]
                kept = set(favourite_channels)
                kept.update(other_channels[:MAX_CHANNELS - len(favourite_channels)])
                to_remove_channels.extend(ch for ch in ordered_channels if ch not in kept)
                ordered_channels = [ch for ch in ordered_channels if ch in kept]
                if to_remove_channels:
                    # tracked channels and gui were cleared earlier, so no need to do it here
                    # just make sure to unsubscribe from their topics
                    self._unsubscribe_channels(to_remove_channels)
                del to_remove_channels, favourite_channels, other_channels, kept
                # set our new channel list
                for channel in ordered_channels:
                    channels[channel.id] = channel
                    channel.display(add=True)
                # subscribe to these channel's state updates
                to_add_topics: list[WebsocketTopic] = []
                for channel_id in channels:
                    to_add_topics.append(
                        WebsocketTopic(
                            "Channel", "StreamState", channel_id, self.process_stream_state
                        )
                    )
                    to_add_topics.append(
                        WebsocketTopic(
                            "Channel", "StreamUpdate", channel_id, self.process_stream_update
                        )
                    )
                self.websocket.add_topics(to_add_topics)
                # relink watching channel after cleanup,
                # or stop watching it if it no longer qualifies
                # NOTE: this replaces 'self.watching_channel's internal value with the new object
                watching_channel = self.watching_channel.get_with_default(None)
                if watching_channel is not None:
                    new_watching: Channel | None = channels.get(watching_channel.id)
                    if new_watching is not None and self.can_watch(new_watching):
                        self.watch(new_watching, update_status=False)
                    else:
                        # we've removed a channel we were watching
                        self.stop_watching()
                    del new_watching
                # pre-display the active drop with a substracted minute
                for channel in channels.values():
                    # check if there's any channels we can watch first
                    if self.can_watch(channel):
                        if (
                            (active_campaign := self.get_active_campaign(channel)) is not None
                            and (active_drop := active_campaign.first_drop) is not None
                        ):
                            active_drop.display(countdown=False, subone=True)
                        break
                self.change_state(State.CHANNEL_SWITCH)
                del (
                    no_acl,
                    acl_channels,
                    new_channels,
                    to_add_topics,
                    ordered_channels,
                    watching_channel,
                )
            elif self._state is State.CHANNEL_SWITCH:
                if self.settings.dump:
                    self.gui.close()
                    continue
                self.gui.status.update(_("gui", "status", "switching"))
                # Change into the selected channel, stay in the watching channel,
                # or select a new channel that meets the required conditions
                new_watching = None
                selected_channel = self.gui.channels.get_selection()
                if selected_channel is not None and self.can_watch(selected_channel):
                    # selected channel is checked first, and set as long as we can watch it
                    new_watching = selected_channel
                else:
                    # other channels additionally need to have a good reason
                    # for a switch (including the watching one)
                    # NOTE: we need to sort the channels every time because one channel
                    # can end up streaming any game - channels aren't game-tied
                    for channel in sorted(channels.values(), key=self.channel_sort_key):
                        if self.should_switch(channel):
                            new_watching = channel
                            break
                watching_channel = self.watching_channel.get_with_default(None)
                if new_watching is not None:
                    # if we have a better switch target - do so
                    self.watch(new_watching)
                    # break the state change chain by clearing the flag
                    self._state_change.clear()
                elif watching_channel is not None and self.can_watch(watching_channel):
                    # otherwise, continue watching what we had before
                    self.gui.status.update(
                        _("status", "watching").format(channel=watching_channel.name)
                    )
                    # break the state change chain by clearing the flag
                    self._state_change.clear()
                else:
                    # not watching anything and there isn't anything to watch either
                    self.print(_("status", "no_channel"))
                    self.change_state(State.IDLE)
                del new_watching, selected_channel, watching_channel
            elif self._state is State.RESTART:
                raise ReloadRequest()
            elif self._state is State.EXIT:
                self.gui.tray.change_icon("pickaxe")
                self.gui.status.update(_("gui", "status", "exiting"))
                # we've been requested to exit the application
                break
            await self._state_change.wait()

    async def _watch_sleep(self, delay: float) -> None:
        # we use wait_for here to allow an asyncio.sleep-like that can be ended prematurely
        self._watching_restart.clear()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._watching_restart.wait(), timeout=delay)

    @task_wrapper(critical=True)
    async def _watch_loop(self) -> NoReturn:
        interval: float = WATCH_INTERVAL.total_seconds()
        while True:
            channel: Channel = await self.watching_channel.get()
            if not channel.online:
                # if the channel isn't online anymore, we stop watching it
                self.stop_watching()
                continue
            # logger.log(CALL, f"Sending watch payload to: {channel.name}")
            last_sent: float = time()
            try:
                succeeded: bool = await channel.send_watch()
            except ExitRequest:
                raise
            except Exception:
                # This is a critical task: one malformed playlist or GQL response
                # must not terminate the whole miner. Log it and retry next interval.
                logger.exception(f"Watch request errored for channel: {channel.name}")
                succeeded = False
            if not succeeded:
                logger.log(CALL, f"Watch requested failed for channel: {channel.name}")
            # wait ~15 seconds for a progress update
            await asyncio.sleep(15 - min(time() - last_sent, 15))
            if self.gui.progress.minute_almost_done():
                # If the previous update was more than ~60s ago, and the progress tracker
                # isn't counting down anymore, that means Twitch has temporarily
                # stopped reporting drop's progress. To ensure the timer keeps at least somewhat
                # accurate time, we can use GQL to query for the current drop,
                # or even "pretend" mining as a last resort option.
                handled: bool = False

                # Solution 1: use GQL to query for the currently mined drop status
                try:
                    context = await self.gql_request(
                        GQL_QUERIES["CurrentDrop"].with_variables(
                            {"channelID": str(channel.id)}
                        )
                    )
                    context_data = context.get("data") if isinstance(context, dict) else None
                    current_user_data = (
                        context_data.get("currentUser") if isinstance(context_data, dict) else None
                    )
                    drop_data: JsonType | None = (
                        current_user_data.get("dropCurrentSession")
                        if isinstance(current_user_data, dict) else None
                    )
                except (GQLException, KeyError, TypeError):
                    drop_data = None
                if isinstance(drop_data, dict):
                    gql_drop: TimedDrop | None = self._drops.get(drop_data.get("dropID") or "")
                    current_minutes = drop_data.get("currentMinutesWatched")
                    if (
                        gql_drop is not None
                        and isinstance(current_minutes, int)
                        and gql_drop.can_earn(channel)
                    ):
                        gql_drop.update_minutes(current_minutes)
                        drop_text: str = (
                            f"{gql_drop.name} ({gql_drop.campaign.game}, "
                            f"{gql_drop.current_minutes}/{gql_drop.required_minutes})"
                        )
                        logger.log(CALL, f"Drop progress from GQL: {drop_text}")
                        handled = True

                # Solution 2: If GQL fails, figure out which campaign we're most likely mining
                # right now, and then bump up the minutes on it's drops
                if not handled:
                    if (active_campaign := self.get_active_campaign(channel)) is not None:
                        active_campaign.bump_minutes(channel)
                        # NOTE: This usually gets overwritten below
                        drop_text = f"Unknown drop ({active_campaign.game})"
                        if (active_drop := active_campaign.first_drop) is not None:
                            active_drop.display()
                            drop_text = (
                                f"{active_drop.name} ({active_drop.campaign.game}, "
                                f"{active_drop.current_minutes}/{active_drop.required_minutes})"
                            )
                        logger.log(CALL, f"Drop progress from active search: {drop_text}")
                        handled = True
                    else:
                        logger.log(CALL, "No active drop could be determined")
            await self._watch_sleep(interval - min(time() - last_sent, interval))

    @task_wrapper(critical=True)
    async def _maintenance_task(self) -> None:
        now = datetime.now(timezone.utc)
        next_period = now + timedelta(hours=1)
        while True:
            # exit if there's no need to repeat the loop
            now = datetime.now(timezone.utc)
            if now >= next_period:
                break
            next_trigger = next_period
            while self._mnt_triggers and self._mnt_triggers[0] <= next_trigger:
                next_trigger = self._mnt_triggers.popleft()
            trigger_type: str = "Reload" if next_trigger == next_period else "Cleanup"
            logger.log(
                CALL,
                (
                    "Maintenance task waiting until: "
                    f"{next_trigger.astimezone().strftime('%X')} ({trigger_type})"
                )
            )
            await asyncio.sleep((next_trigger - now).total_seconds())
            # exit after waiting, before the actions
            now = datetime.now(timezone.utc)
            if now >= next_period:
                break
            if next_trigger != next_period:
                logger.log(CALL, "Maintenance task requests channels cleanup")
                self.change_state(State.CHANNELS_CLEANUP)
        # this triggers a restart of this task every (up to) 60 minutes
        logger.log(CALL, "Maintenance task requests a reload")
        self.change_state(State.INVENTORY_FETCH)

    def can_watch(self, channel: Channel) -> bool:
        """
        Determines if the given channel qualifies as a watching candidate.
        """
        # exit early if stream is offline
        if not channel.online:
            return False
        # blocked channels (or non-favourites, with favourites only) are never watched
        if not self.channel_rules.allows(*self.channel_names(channel)):
            return False
        for campaign in self.inventory:
            if (
                campaign.can_earn(channel)  # let the campaign do the "special games" check
                and (
                    # limit watching to the games the user wants
                    channel.game is not None
                    and channel.drops_enabled
                    and channel.game in self.wanted_games
                    # let the campaign ignore all channel-related checks
                    or campaign.game.is_special()
                )
            ):
                return True
        return False

    def should_switch(self, channel: Channel) -> bool:
        """
        Determines if the given channel qualifies as a switch candidate.
        """
        if not self.can_watch(channel):
            return False
        watching_channel = self.watching_channel.get_with_default(None)
        if watching_channel is None or not self.can_watch(watching_channel):
            return True
        # switch if this channel's game is higher order than the watching one's,
        # or the order is the same and this channel is ACL-based and the
        # watching one isn't, or both are and this one is a better favourite
        return self._switch_key(channel) < self._switch_key(watching_channel)

    def watch(self, channel: Channel, *, update_status: bool = True):
        self.gui.tray.change_icon("active")
        self.gui.channels.set_watching(channel)
        self.watching_channel.set(channel)
        if update_status:
            status_text = _("status", "watching").format(channel=channel.name)
            self.print(status_text)
            self.gui.status.update(status_text)

    def stop_watching(self):
        self.gui.clear_drop()
        self.watching_channel.clear()
        self.gui.channels.clear_watching()

    def restart_watching(self):
        self.gui.progress.stop_timer()
        self._watching_restart.set()

    @task_wrapper
    async def process_stream_state(self, channel_id: int, message: JsonType):
        msg_type = message["type"]
        channel = self.channels.get(channel_id)
        if channel is None:
            logger.error(f"Stream state change for a non-existing channel: {channel_id}")
            return
        if msg_type == "viewcount":
            if not channel.online:
                # if it's not online for some reason, set it so
                channel.check_online()
            else:
                viewers = message["viewers"]
                channel.viewers = viewers
                channel.display()
                # logger.debug(f"{channel.name} viewers: {viewers}")
        elif msg_type == "stream-down":
            channel.set_offline()
        elif msg_type == "stream-up":
            channel.check_online()
        elif msg_type == "commercial":
            # skip these
            pass
        else:
            logger.warning(f"Unknown stream state: {msg_type}")

    @task_wrapper
    async def process_stream_update(self, channel_id: int, message: JsonType):
        # message = {
        #     "channel_id": "12345678",
        #     "type": "broadcast_settings_update",
        #     "channel": "channel._login",
        #     "old_status": "Old title",
        #     "status": "New title",
        #     "old_game": "Old game name",
        #     "game": "New game name",
        #     "old_game_id": 123456,
        #     "game_id": 123456
        # }
        channel = self.channels.get(channel_id)
        if channel is None:
            logger.error(f"Broadcast settings update for a non-existing channel: {channel_id}")
            return
        if message["old_game"] != message["game"]:
            game_change = f", game changed: {message['old_game']} -> {message['game']}"
        else:
            game_change = ''
        logger.log(CALL, f"Channel update from websocket: {channel.name}{game_change}")
        # There's no information about channel tags here, but this event is triggered
        # when the tags change. We can use this to just update the stream data after the change.
        # Use 'check_online' to introduce a delay, allowing for multiple title and tags
        # changes before we update. This eventually calls 'on_channel_update' below.
        channel.check_online()

    def on_channel_update(
        self, channel: Channel, stream_before: Stream | None, stream_after: Stream | None
    ):
        """
        Called by a Channel when it's status is updated (ONLINE, OFFLINE, title/tags change).

        NOTE: 'stream_before' gets dealocated once this function finishes.
        """
        if stream_before is None:
            if stream_after is not None:
                # Channel going ONLINE
                if self.should_switch(channel):
                    # we can watch the channel, and we should
                    self.print(_("status", "goes_online").format(channel=channel.name))
                    self.watch(channel)
                else:
                    logger.info(f"{channel.name} goes ONLINE")
            else:
                # Channel was OFFLINE and stays that way
                logger.log(CALL, f"{channel.name} stays OFFLINE")
        else:
            watching_channel = self.watching_channel.get_with_default(None)
            # check if the watching channel was the one updated
            if watching_channel is not None and watching_channel == channel:
                # NOTE: In these cases, channel was the watching channel
                if not self.can_watch(channel):
                    # we can't watch it anymore
                    if stream_after is None:
                        # Channel going OFFLINE
                        self.print(_("status", "goes_offline").format(channel=channel.name))
                    else:
                        # Channel stays ONLINE, but we can't watch it anymore
                        logger.info(
                            f"{channel.name} status has been updated, switching... "
                            f"(🎁: {stream_before.drops_enabled and '✔' or '❌'} -> "
                            f"{stream_after.drops_enabled and '✔' or '❌'})"
                        )
                    self.change_state(State.CHANNEL_SWITCH)
                else:
                    # Channel stays ONLINE, and we can still watch it - no change
                    pass
            # NOTE: In these cases, it wasn't the watching channel
            elif stream_after is None:
                logger.info(f"{channel.name} goes OFFLINE")
            else:
                # Channel stays ONLINE, but has been updated
                logger.info(
                    f"{channel.name} status has been updated "
                    f"(🎁: {stream_before.drops_enabled and '✔' or '❌'} -> "
                    f"{stream_after.drops_enabled and '✔' or '❌'})"
                )
                if self.should_switch(channel):
                    # ... and we should watch it
                    self.watch(channel)
        channel.display()

    @task_wrapper
    async def process_drops(self, user_id: int, message: JsonType):
        # Message examples:
        # {"type": "drop-progress", data: {"current_progress_min": 3, "required_progress_min": 10}}
        # {"type": "drop-claim", data: {"drop_instance_id": ...}}
        msg_type: str = message["type"]
        if msg_type not in ("drop-progress", "drop-claim"):
            return
        drop_id: str = message["data"]["drop_id"]
        drop: TimedDrop | None = self._drops.get(drop_id)
        watching_channel: Channel | None = self.watching_channel.get_with_default(None)
        if msg_type == "drop-claim":
            if drop is None:
                logger.error(
                    f"Received a drop claim ID for a non-existing drop: {drop_id}\n"
                    f"Drop claim ID: {message['data']['drop_instance_id']}"
                )
                return
            drop.update_claim(message["data"]["drop_instance_id"])
            campaign = drop.campaign
            await drop.claim()
            drop.display()
            # About 4-20s after claiming the drop, next drop can be started
            # by re-sending the watch payload. We can test for it by fetching the current drop
            # via GQL, and then comparing drop IDs.
            await asyncio.sleep(4)
            if watching_channel is not None:
                for attempt in range(8):
                    context = await self.gql_request(
                        GQL_QUERIES["CurrentDrop"].with_variables(
                            {"channelID": str(watching_channel.id)}
                        )
                    )
                    context_data = context.get("data") if isinstance(context, dict) else None
                    current_user_data = (
                        context_data.get("currentUser") if isinstance(context_data, dict) else None
                    )
                    drop_data: JsonType | None = (
                        current_user_data.get("dropCurrentSession")
                        if isinstance(current_user_data, dict) else None
                    )
                    if not isinstance(drop_data, dict) or drop_data.get("dropID") != drop.id:
                        break
                    await asyncio.sleep(2)
            if campaign.can_earn(watching_channel):
                self.restart_watching()
            else:
                self.change_state(State.INVENTORY_FETCH)
            return
        assert msg_type == "drop-progress"
        if drop is not None:
            drop_text = (
                f"{drop.name} ({drop.campaign.game}, "
                f"{message['data']['current_progress_min']}/"
                f"{message['data']['required_progress_min']})"
            )
        else:
            drop_text = "<Unknown>"
        logger.log(CALL, f"Drop update from websocket: {drop_text}")
        if drop is not None and drop.can_earn(self.watching_channel.get_with_default(None)):
            # the received payload is for the drop we expected
            drop.update_minutes(message["data"]["current_progress_min"])

    @task_wrapper
    async def process_notifications(self, user_id: int, message: JsonType):
        if message["type"] == "create-notification":
            data: JsonType = message["data"]["notification"]
            if data["type"] in (
                "user_drop_reward_reminder_notification",  # drop confirmation
                "quests_viewer_reward_campaign_earned_emote",  # emote confirmation
                # badge confirmation?
            ):
                self.change_state(State.INVENTORY_FETCH)
                await self.gql_request(
                    GQL_QUERIES["NotificationsDelete"].with_variables(
                        {"input": {"id": data["id"]}}
                    )
                )

    async def get_auth(self) -> _AuthState:
        await self._auth_state.validate()
        return self._auth_state

    @asynccontextmanager
    async def request(
        self, method: str, url: URL | str, *, invalidate_after: datetime | None = None, **kwargs
    ) -> abc.AsyncIterator[aiohttp.ClientResponse]:
        session = await self.get_session()
        method = method.upper()
        if self.settings.proxy and "proxy" not in kwargs:
            kwargs["proxy"] = self.settings.proxy
        logger.debug(f"Request: ({method=}, {url=}, {kwargs=})")
        session_timeout = timedelta(seconds=session.timeout.total or 0)
        backoff = ExponentialBackoff(maximum=3*60)
        for delay in backoff:
            if self.gui.close_requested:
                raise ExitRequest()
            elif (
                invalidate_after is not None
                # account for the expiration landing during the request
                and datetime.now(timezone.utc) >= (invalidate_after - session_timeout)
            ):
                raise RequestInvalid()
            attempt_start = time()
            response: aiohttp.ClientResponse | None = None
            try:
                response = await self.gui.coro_unless_closed(
                    session.request(method, url, **kwargs)
                )
                assert response is not None
                logger.debug(f"Response: {response.status}: {response}")
                if response.status < 500:
                    # pre-read the response to avoid getting errors outside of the context manager
                    await response.read()
                    self._note_request_success(time() - attempt_start)
                    break
                self.print(_("error", "site_down").format(seconds=round(delay)))
            except aiohttp.ClientConnectorCertificateError:
                # for a case where SSL verification fails
                raise
            except (
                aiohttp.ClientConnectionError, asyncio.TimeoutError, aiohttp.ClientPayloadError
            ):
                # connection problems, retry with a larger timeout next time
                self._note_request_failure()
                if backoff.steps > 1:
                    # just so that quick retries that sometimes happen, aren't shown
                    self.print(
                        _("error", "no_connection").format(seconds=round(delay), url=str(url))
                    )
            except BaseException:
                if response is not None:
                    response.release()
                raise
            if response is not None:
                response.release()
                response = None
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.gui.wait_until_closed(), timeout=delay)
        # NOTE: Yield outside of the retry handlers above, so that exceptions raised
        # by the caller's 'async with' body propagate instead of triggering a retry
        # (which would make this generator yield twice).
        assert response is not None
        try:
            yield response
        finally:
            response.release()

    @overload
    async def gql_request(self, ops: GQLOperation) -> JsonType:
        ...

    @overload
    async def gql_request(self, ops: list[GQLOperation]) -> list[JsonType]:
        ...

    async def gql_request(
        self, ops: GQLOperation | list[GQLOperation]
    ) -> JsonType | list[JsonType]:
        gql_logger.debug(f"GQL Request: {ops}")
        backoff = ExponentialBackoff(maximum=60)
        # Use a flag to retry the request a single time, if a specific set of errors is encountered
        single_retry: bool = True
        for delay in backoff:
            async with self._qgl_limiter:
                auth_state = await self.get_auth()
                async with self.request(
                    "POST",
                    "https://gql.twitch.tv/gql",
                    json=ops,
                    headers=auth_state.headers(user_agent=self._client_type.USER_AGENT, gql=True),
                ) as response:
                    response_json: JsonType | list[JsonType] = await response.json()
            gql_logger.debug(f"GQL Response: {response_json}")
            orig_response = response_json
            if isinstance(response_json, list):
                response_list = response_json
            else:
                response_list = [response_json]
            force_retry: bool = False
            for response_json in response_list:
                if not isinstance(response_json, dict):
                    continue
                # GQL error handling
                if response_json.get("errors"):
                    for error_dict in response_json["errors"]:
                        if not isinstance(error_dict, dict):
                            continue
                        message = error_dict.get("message")
                        if (
                            single_retry
                            and message in (
                                "service error",
                                "PersistedQueryNotFound",
                            )
                        ):
                            extensions = response_json.get("extensions") or {}
                            operation_name = (
                                extensions.get("operationName")
                                if isinstance(extensions, dict) else None
                            )
                            logger.error(
                                f"Retrying a {message} for "
                                f"{operation_name or 'unknown operation'}"
                            )
                            single_retry = False
                            if delay < 5:
                                # overwrite the delay if too short
                                delay = 5
                            force_retry = True
                            break
                        elif message == "server error":
                            # nullify the key the error path points to
                            data_dict: Any = response_json.get("data")
                            path: list[Any] = error_dict.get("path") or []
                            if data_dict is None or not path:
                                break
                            try:
                                for key in path[:-1]:
                                    data_dict = data_dict[key]
                                data_dict[path[-1]] = None
                            except (KeyError, TypeError, IndexError):
                                pass
                            break
                        elif message in (
                            "service timeout",
                            "request cancelled",
                            "service unavailable",
                            "context deadline exceeded",
                        ):
                            force_retry = True
                            break
                    else:
                        raise GQLException(response_json["errors"])
                # Other error handling
                elif "error" in response_json:
                    raise GQLException(
                        f"{response_json.get('error')}: {response_json.get('message')}"
                    )
                if force_retry:
                    break
            else:
                return orig_response
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.gui.wait_until_closed(), timeout=delay)
            if self.gui.close_requested:
                raise ExitRequest()
        raise RuntimeError("Retry loop was broken")

    def _merge_data(self, primary_data: JsonType, secondary_data: JsonType) -> JsonType:
        merged = {}
        for key in set(chain(primary_data.keys(), secondary_data.keys())):
            in_primary = key in primary_data
            if in_primary and key in secondary_data:
                vp = primary_data[key]
                vs = secondary_data[key]
                if not isinstance(vp, type(vs)) or not isinstance(vs, type(vp)):
                    raise MinerException("Inconsistent merge data")
                if isinstance(vp, dict):  # both are dicts
                    merged[key] = self._merge_data(vp, vs)
                else:
                    # use primary value
                    merged[key] = vp
            elif in_primary:
                merged[key] = primary_data[key]
            else:  # in campaigns only
                merged[key] = secondary_data[key]
        return merged

    async def fetch_campaigns(
        self, campaigns_chunk: list[tuple[str, JsonType]]
    ) -> dict[str, JsonType]:
        campaign_ids: dict[str, JsonType] = dict(campaigns_chunk)
        auth_state = await self.get_auth()
        response_list: list[JsonType] = await self.gql_request(
            [
                GQL_QUERIES["CampaignDetails"].with_variables(
                    {"channelLogin": str(auth_state.user_id), "dropID": cid}
                )
                for cid in campaign_ids
            ]
        )
        fetched_data: dict[str, JsonType] = {}
        for response_json in response_list:
            if not isinstance(response_json, dict):
                continue
            data = response_json.get("data") or {}
            user = data.get("user") or {}
            campaign_data = user.get("dropCampaign")
            if isinstance(campaign_data, dict) and campaign_data.get("id"):
                fetched_data[str(campaign_data["id"])] = campaign_data
        return self._merge_data(campaign_ids, fetched_data)

    async def fetch_inventory(self) -> None:
        status_update = self.gui.status.update
        status_update(_("gui", "status", "fetching_inventory"))
        # fetch in-progress campaigns (inventory)
        response = await self.gql_request(GQL_QUERIES["Inventory"])
        response_data: JsonType = response.get("data") or {}
        current_user: JsonType = response_data.get("currentUser") or {}
        inventory: JsonType = current_user.get("inventory") or {}
        ongoing_campaigns: list[JsonType] = inventory.get("dropCampaignsInProgress") or []
        # this contains claimed benefit edge IDs, not drop IDs
        claimed_benefits: dict[str, datetime] = {
            b["id"]: timestamp(b["lastAwardedAt"])
            for b in (inventory.get("gameEventDrops") or [])
            if isinstance(b, dict) and "id" in b and "lastAwardedAt" in b
        }
        inventory_data: dict[str, JsonType] = {
            c["id"]: c for c in ongoing_campaigns if isinstance(c, dict) and c.get("id")
        }
        # fetch general available campaigns data (campaigns)
        response = await self.gql_request(GQL_QUERIES["Campaigns"])
        response_data = response.get("data") or {}
        current_user = response_data.get("currentUser") or {}
        available_list: list[JsonType] = current_user.get("dropCampaigns") or []
        applicable_statuses = ("ACTIVE", "UPCOMING")
        available_campaigns: dict[str, JsonType] = {
            c["id"]: c
            for c in available_list
            if c["status"] in applicable_statuses  # that are currently not expired
        }
        # fetch detailed data for each campaign, in chunks
        status_update(_("gui", "status", "fetching_campaigns"))
        fetch_campaigns_tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(self.fetch_campaigns(campaigns_chunk))
            for campaigns_chunk in chunk(available_campaigns.items(), 20)
        ]
        try:
            for coro in asyncio.as_completed(fetch_campaigns_tasks):
                chunk_campaigns_data = await coro
                # merge the inventory and campaigns datas together
                inventory_data = self._merge_data(inventory_data, chunk_campaigns_data)
        except Exception:
            # asyncio.as_completed doesn't cancel tasks on errors
            for task in fetch_campaigns_tasks:
                task.cancel()
            raise
        # filter out invalid campaigns
        for campaign_id in list(inventory_data.keys()):
            if not isinstance(inventory_data[campaign_id], dict):
                del inventory_data[campaign_id]
            elif inventory_data[campaign_id].get("game") is None:
                del inventory_data[campaign_id]

        if self.settings.dump or self._dump_requested:
            # dump the campaigns data to the dump file
            # (--dump appends; a dump requested from the web UI replaces the file)
            requested, self._dump_requested = self._dump_requested, False
            # we need to pre-process the inventory dump a little
            dump_data: JsonType = deepcopy(inventory_data)
            for campaign_data in dump_data.values():
                if not isinstance(campaign_data, dict):
                    continue
                # replace ACL lists with a simple text description
                allow = campaign_data.get("allow")
                if (
                    isinstance(allow, dict)
                    and allow.get("isEnabled", True)
                    and allow.get("channels")
                ):
                    # simply count the channels included in the ACL
                    allow["channels"] = f"{len(allow['channels'])} channels"
                # replace drop instance IDs, so they don't include user IDs
                for drop_data in campaign_data.get("timeBasedDrops") or []:
                    self_data = drop_data.get("self") if isinstance(drop_data, dict) else None
                    if isinstance(self_data, dict) and self_data.get("dropInstanceID"):
                        self_data["dropInstanceID"] = "..."
            self._write_dump(
                [dump_data, inventory.get("gameEventDrops") or []],
                append=not requested,
            )

        # use the merged data to create campaign objects
        campaigns: list[DropsCampaign] = [
            DropsCampaign(self, campaign_data, claimed_benefits)
            for campaign_data in inventory_data.values()
        ]
        campaigns.sort(key=lambda c: c.active, reverse=True)
        campaigns.sort(key=lambda c: c.upcoming and c.starts_at or c.ends_at)
        campaigns.sort(key=lambda c: c.eligible, reverse=True)

        self._drops.clear()
        self._campaigns.clear()
        self.gui.inv.clear()
        self.inventory.clear()
        self._mnt_triggers.clear()
        switch_triggers: set[datetime] = set()
        next_hour = datetime.now(timezone.utc) + timedelta(hours=1)
        # add the campaigns to the internal inventory
        for campaign in campaigns:
            self._drops.update({drop.id: drop for drop in campaign.drops})
            if campaign.can_earn_within(next_hour):
                switch_triggers.update(campaign.time_triggers)
            self.inventory.append(campaign)
            self._campaigns[campaign.id] = campaign
        # concurrently add the campaigns into the GUI
        # NOTE: this fetches pictures from the CDN, so might be slow without a cache
        status_update(
            _("gui", "status", "adding_campaigns").format(counter=f"(0/{len(campaigns)})")
        )
        add_campaign_tasks: list[asyncio.Task[None]] = [
            asyncio.create_task(self.gui.inv.add_campaign(campaign))
            for campaign in campaigns
        ]
        try:
            for i, coro in enumerate(asyncio.as_completed(add_campaign_tasks), start=1):
                await coro
                status_update(
                    _("gui", "status", "adding_campaigns").format(
                        counter=f"({i}/{len(campaigns)})"
                    )
                )
                # this is needed here explicitly, because cache reads from disk don't raise this
                if self.gui.close_requested:
                    raise ExitRequest()
        except Exception:
            # asyncio.as_completed doesn't cancel tasks on errors
            for task in add_campaign_tasks:
                task.cancel()
            raise
        self._mnt_triggers.extend(sorted(switch_triggers))
        # trim out all triggers that we're already past
        now = datetime.now(timezone.utc)
        while self._mnt_triggers and self._mnt_triggers[0] <= now:
            self._mnt_triggers.popleft()
        # NOTE: maintenance task is restarted at the end of each inventory fetch
        if self._mnt_task is not None and not self._mnt_task.done():
            self._mnt_task.cancel()
        self._mnt_task = asyncio.create_task(self._maintenance_task())

    def get_active_campaign(self, channel: Channel | None = None) -> DropsCampaign | None:
        if not self.wanted_games:
            return None
        watching_channel = self.watching_channel.get_with_default(channel)
        if watching_channel is None:
            # if we aren't watching anything, we can't earn any drops
            return None
        campaigns: list[DropsCampaign] = []
        for campaign in self.inventory:
            if campaign.can_earn(watching_channel):
                campaigns.append(campaign)
        if campaigns:
            campaigns.sort(key=lambda c: c.remaining_minutes)
            return campaigns[0]
        return None

    async def get_live_streams(
        self, game: Game, *, limit: int = 20, drops_enabled: bool = True
    ) -> list[Channel]:
        filters: list[str] = []
        if drops_enabled:
            filters.append("DROPS_ENABLED")
        try:
            response = await self.gql_request(
                GQL_QUERIES["GameDirectory"].with_variables({
                    "limit": limit,
                    "slug": game.slug,
                    "options": {
                        "includeRestricted": ["SUB_ONLY_LIVE"],
                        "systemFilters": filters,
                    },
                })
            )
        except GQLException as exc:
            raise MinerException(f"Game: {game.slug}") from exc
        data = response.get("data") if isinstance(response, dict) else None
        game_data = data.get("game") if isinstance(data, dict) else None
        if not isinstance(game_data, dict):
            return []
        streams = game_data.get("streams") or {}
        edges = streams.get("edges") or []
        channels: list[Channel] = []
        for stream_channel_data in edges:
            if not isinstance(stream_channel_data, dict):
                continue
            node = stream_channel_data.get("node") or {}
            if node.get("broadcaster") is not None:
                channels.append(
                    Channel.from_directory(self, node, drops_enabled=drops_enabled)
                )
        return channels

    async def bulk_check_online(self, channels: abc.Iterable[Channel]):
        """
        Utilize batch GQL requests to check ONLINE status for a lot of channels at once.
        Also handles the drops_enabled check (if enabled).
        """
        channel_list: list[Channel] = list(channels)
        acl_streams_map: dict[int, JsonType] = {}
        stream_gql_ops: list[GQLOperation] = [channel.stream_gql for channel in channel_list]
        if not stream_gql_ops:
            # shortcut for nothing to process
            return
        stream_gql_tasks: list[asyncio.Task[list[JsonType]]] = [
            asyncio.create_task(self.gql_request(stream_gql_chunk))
            for stream_gql_chunk in chunk(stream_gql_ops, 20)
        ]
        try:
            for coro in asyncio.as_completed(stream_gql_tasks):
                response_list: list[JsonType] = await coro
                for response_json in response_list:
                    data = response_json.get("data") if isinstance(response_json, dict) else None
                    channel_data = data.get("user") if isinstance(data, dict) else None
                    if isinstance(channel_data, dict) and channel_data.get("id") is not None:
                        acl_streams_map[int(channel_data["id"])] = channel_data
        except Exception:
            # asyncio.as_completed doesn't cancel tasks on errors
            for task in stream_gql_tasks:
                task.cancel()
            raise
        # for all channels with an active stream, check the available drops as well
        acl_available_drops_map: dict[int, list[JsonType]] = {}
        if self.settings.available_drops_check:
            available_gql_ops: list[GQLOperation] = [
                GQL_QUERIES["AvailableDrops"].with_variables({"channelID": str(channel_id)})
                for channel_id, channel_data in acl_streams_map.items()
                if channel_data.get("stream") is not None  # only do this for ONLINE channels
            ]
            available_gql_tasks: list[asyncio.Task[list[JsonType]]] = [
                asyncio.create_task(self.gql_request(available_gql_chunk))
                for available_gql_chunk in chunk(available_gql_ops, 20)
            ]
            try:
                for coro in asyncio.as_completed(available_gql_tasks):
                    response_list = await coro
                    for response_json in response_list:
                        data = (
                            response_json.get("data")
                            if isinstance(response_json, dict)
                            else None
                        )
                        available_info = data.get("channel") if isinstance(data, dict) else None
                        if isinstance(available_info, dict) and available_info.get("id") is not None:
                            acl_available_drops_map[int(available_info["id"])] = (
                                available_info.get("viewerDropCampaigns") or []
                            )
            except Exception:
                # asyncio.as_completed doesn't cancel tasks on errors
                for task in available_gql_tasks:
                    task.cancel()
                raise
        for channel in channel_list:
            channel_id = channel.id
            if channel_id not in acl_streams_map:
                continue
            channel_data = acl_streams_map[channel_id]
            if channel_data.get("stream") is None:
                continue
            available_drops: list[JsonType] = acl_available_drops_map.get(channel_id, [])
            channel.external_update(channel_data, available_drops)
