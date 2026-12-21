from __future__ import annotations

import math
from datetime import datetime
from typing import TYPE_CHECKING

from .constants import CampaignOrder, ChannelOrder, GameSelection

if TYPE_CHECKING:
    from .settings import Settings


def fold(name: object) -> str:
    """Normalize a game name for comparisons: game names match case-insensitively."""
    return str(name or "").strip().casefold()


class GameRules:
    """
    Which games to mine and in what order, shared by the Twitch and Kick miners.

    The selection list (settings.priority) is a whitelist in SELECTED mode;
    the exclude list (settings.exclude) is a blacklist in ALL_EXCEPT_EXCLUDED
    mode. Only the list of the active mode is used.
    """

    def __init__(self, settings: Settings):
        self.selection: GameSelection = settings.game_selection
        order: CampaignOrder = settings.campaign_order
        if order is CampaignOrder.AS_LISTED and not self.whitelist:
            # there is no list to follow when mining all games
            order = CampaignOrder.ENDING_SOONEST
        self.order: CampaignOrder = order
        self._rank: dict[str, int] = {}
        for index, name in enumerate(settings.priority):
            self._rank.setdefault(fold(name), index)
        self._excluded: set[str] = {fold(name) for name in settings.exclude}

    @property
    def whitelist(self) -> bool:
        return self.selection is GameSelection.SELECTED

    def allows(self, game_name: object) -> bool:
        key = fold(game_name)
        if self.whitelist:
            return key in self._rank
        return key not in self._excluded

    def sort_key(
        self, game_name: object, ends_at: datetime | None, availability: float = math.inf
    ) -> tuple[float, ...]:
        """Lower sorts first. Ties are broken by the end time."""
        ends = ends_at.timestamp() if ends_at is not None else math.inf
        if self.order is CampaignOrder.AS_LISTED:
            return (float(self._rank.get(fold(game_name), len(self._rank))), ends)
        if self.order is CampaignOrder.LOW_AVAILABILITY:
            return (availability, ends)
        return (ends,)


def channel_key(name: object) -> str:
    """
    Normalize a channel name for comparisons: case-insensitive, without a
    leading @ or the address of the channel page (twitch.tv/x, kick.com/x).
    """
    text = str(name or "").strip()
    if "/" in text:
        text = text.rstrip("/").rsplit("/", 1)[-1]
    return text.lstrip("@").strip().casefold()


class ChannelRules:
    """
    Which channels to watch for a game, and in what order, shared by the
    Twitch and Kick miners.

    Game selection decides which games are mined; these rules only pick between
    the channels streaming a game. Blocked channels are never watched. Favourite
    channels go first, in list order (and with favourites_only, they are the only
    channels watched); the remaining channels follow by viewer count. A channel
    is identified by any of its names (Twitch login or display name, Kick slug
    or username), case-insensitively.
    """

    def __init__(self, settings: Settings):
        self._rank: dict[str, int] = {}
        for index, name in enumerate(settings.favourite_channels):
            if key := channel_key(name):
                self._rank.setdefault(key, index)
        self._blocked: set[str] = {
            key for name in settings.blocked_channels if (key := channel_key(name))
        }
        self.favourites_only: bool = bool(settings.favourites_only)
        self.order: ChannelOrder = settings.channel_order

    @property
    def favourites(self) -> list[str]:
        """Favourite channel keys, in list order."""
        return sorted(self._rank, key=self._rank.__getitem__)

    def favourite_rank(self, *names: object) -> int | None:
        ranks = [
            rank for name in names if (rank := self._rank.get(channel_key(name))) is not None
        ]
        return min(ranks) if ranks else None

    def is_favourite(self, *names: object) -> bool:
        return self.favourite_rank(*names) is not None

    def is_blocked(self, *names: object) -> bool:
        return any(channel_key(name) in self._blocked for name in names)

    def allows(self, *names: object) -> bool:
        if self.is_blocked(*names):
            return False
        return not self.favourites_only or self.is_favourite(*names)

    def preference(self, *names: object) -> int:
        """Favourites first, in list order; every other channel after them. Lower first."""
        rank = self.favourite_rank(*names)
        return rank if rank is not None else len(self._rank)

    def sort_key(self, *names: object, viewers: int | None) -> tuple[float, ...]:
        """Lower sorts first: favourites, then by viewers; offline (None) channels last."""
        if viewers is None:
            viewer_key = math.inf
        elif self.order is ChannelOrder.FEWEST_VIEWERS:
            viewer_key = float(viewers)
        else:
            viewer_key = float(-viewers)
        return (float(self.preference(*names)), viewer_key)
