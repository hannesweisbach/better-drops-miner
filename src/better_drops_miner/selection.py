from __future__ import annotations

import math
from datetime import datetime
from typing import TYPE_CHECKING

from .constants import CampaignOrder, GameSelection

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
