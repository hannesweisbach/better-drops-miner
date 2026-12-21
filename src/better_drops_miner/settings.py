from __future__ import annotations

from datetime import datetime
from pathlib import Path
from copy import deepcopy
from typing import Any, TypedDict, TYPE_CHECKING

from yarl import URL

from .utils import json_load, json_save, merge_json
from .constants import (
    SETTINGS_PATH, DEFAULT_LANG, CampaignOrder, ChannelOrder, GameSelection, PriorityMode
)

if TYPE_CHECKING:
    from .main import ParsedArgs


class SettingsFile(TypedDict):
    proxy: URL
    language: str
    dark_mode: bool
    # selection list (whitelist, ordered) and exclude list (blacklist);
    # game_selection decides which one is in effect
    exclude: set[str]
    priority: list[str]
    game_selection: GameSelection
    campaign_order: CampaignOrder
    # favourite channels (ordered, watched first) and blocked channels (never
    # watched), matched by name on Twitch and Kick alike
    favourite_channels: list[str]
    blocked_channels: set[str]
    favourites_only: bool
    channel_order: ChannelOrder
    claim_notifications: bool
    enable_badges_emotes: bool
    available_drops_check: bool
    kick_enabled: bool
    kick_session_token: str
    twitch_enabled: bool


default_settings: SettingsFile = {
    "proxy": URL(),
    "priority": [],
    "exclude": set(),
    "dark_mode": False,
    "language": DEFAULT_LANG,
    "game_selection": GameSelection.SELECTED,
    "campaign_order": CampaignOrder.AS_LISTED,
    "favourite_channels": [],
    "blocked_channels": set(),
    "favourites_only": False,
    "channel_order": ChannelOrder.MOST_VIEWERS,
    "claim_notifications": True,
    "enable_badges_emotes": False,
    "available_drops_check": False,
    "kick_enabled": False,
    "kick_session_token": "",
    "twitch_enabled": True,
}


_LEGACY_PRIORITY_MODES = {
    PriorityMode.PRIORITY_ONLY: (GameSelection.SELECTED, CampaignOrder.AS_LISTED),
    PriorityMode.ENDING_SOONEST: (
        GameSelection.ALL_EXCEPT_EXCLUDED, CampaignOrder.ENDING_SOONEST
    ),
    PriorityMode.LOW_AVBL_FIRST: (
        GameSelection.ALL_EXCEPT_EXCLUDED, CampaignOrder.LOW_AVAILABILITY
    ),
}


def _migrate(raw: dict[str, Any]) -> bool:
    """Convert settings written by older versions in place. True if anything changed."""
    changed = False
    # "priority_mode" mixed which games to mine with their order
    legacy_mode = raw.pop("priority_mode", None)
    if legacy_mode is not None:
        changed = True
        if "game_selection" not in raw and "campaign_order" not in raw:
            if not isinstance(legacy_mode, PriorityMode):
                legacy_mode = PriorityMode.PRIORITY_ONLY
            selection, order = _LEGACY_PRIORITY_MODES[legacy_mode]
            raw["game_selection"] = selection
            raw["campaign_order"] = order
    # there is no tray: the setting controls the web UI's drop claim pop-ups
    if "tray_notifications" in raw:
        changed = True
        value = raw.pop("tray_notifications")
        raw.setdefault("claim_notifications", bool(value))
    if raw.pop("autostart_tray", None) is not None:
        changed = True  # never implemented in the headless version
    return changed


def _load() -> tuple[SettingsFile, bool]:
    raw = json_load(SETTINGS_PATH, default_settings, merge=False)
    migrated = _migrate(raw)
    merge_json(raw, deepcopy(dict(default_settings)))
    return raw, migrated


def _quarantine(path: Path) -> Path | None:
    """Rename an unreadable file out of the way. Returns the new path, if it worked."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.corrupt-{stamp}")
    try:
        path.replace(backup)
    except OSError:
        return None
    return backup


class Settings:
    # from args
    log: bool
    dump: bool
    # args properties
    debug_ws: int
    debug_gql: int
    logging_level: int
    # from settings file
    proxy: URL
    language: str
    dark_mode: bool
    exclude: set[str]
    priority: list[str]
    game_selection: GameSelection
    campaign_order: CampaignOrder
    favourite_channels: list[str]
    blocked_channels: set[str]
    favourites_only: bool
    channel_order: ChannelOrder
    claim_notifications: bool
    enable_badges_emotes: bool
    available_drops_check: bool
    kick_enabled: bool
    kick_session_token: str
    twitch_enabled: bool

    PASSTHROUGH = ("_settings", "_args", "_altered", "load_warning")

    def __init__(self, args: ParsedArgs):
        self._args: ParsedArgs = args
        self._altered: bool = False
        # set when the settings file was unreadable and defaults were used instead
        self.load_warning: str | None = None
        try:
            self._settings, migrated = _load()
            if migrated:
                # write the converted settings on the next save
                self._altered = True
        except ValueError as exc:
            # corrupted (e.g. truncated or hand-edited) settings file:
            # keep a copy for the user, and start over from the defaults
            backup = _quarantine(SETTINGS_PATH)
            if backup is not None:
                where = f"it was moved to {backup.name}"
            else:
                where = "it could not be backed up and will be overwritten"
            self.load_warning = (
                f"Settings file {SETTINGS_PATH.name} is corrupted ({exc}); "
                f"using default settings, {where}."
            )
            self._settings, _ = _load()
            # write a fresh, valid settings file on the next save
            self._altered = True

    # default logic of reading settings is to check args first, then the settings file
    def __getattr__(self, name: str, /) -> Any:
        if name in self.PASSTHROUGH:
            # passthrough
            return getattr(super(), name)
        elif hasattr(self._args, name):
            return getattr(self._args, name)
        elif name in self._settings:
            return self._settings[name]  # type: ignore[literal-required]
        return getattr(super(), name)

    def __setattr__(self, name: str, value: Any, /) -> None:
        if name in self.PASSTHROUGH:
            # passthrough
            return super().__setattr__(name, value)
        elif name in self._settings:
            self._settings[name] = value  # type: ignore[literal-required]
            self._altered = True
            return
        raise TypeError(f"{name} is missing a custom setter")

    def __delattr__(self, name: str, /) -> None:
        raise RuntimeError("settings can't be deleted")

    def alter(self) -> None:
        self._altered = True

    def save(self, *, force: bool = False) -> None:
        if self._altered or force:
            json_save(SETTINGS_PATH, self._settings, sort=True)
