from __future__ import annotations

import json
import types
import unittest

from tests import _bootstrap  # noqa: F401

from better_drops_miner.constants import (
    SETTINGS_PATH,
    CampaignOrder,
    GameSelection,
)
from better_drops_miner.selection import GameRules
from better_drops_miner.settings import Settings, default_settings


class CorruptedSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original = SETTINGS_PATH.read_bytes() if SETTINGS_PATH.exists() else None
        self._remove_backups()

    def tearDown(self) -> None:
        self._remove_backups()
        SETTINGS_PATH.with_name(f"{SETTINGS_PATH.name}.new").unlink(missing_ok=True)
        if self.original is None:
            SETTINGS_PATH.unlink(missing_ok=True)
        else:
            SETTINGS_PATH.write_bytes(self.original)

    @staticmethod
    def _backups() -> list:
        return sorted(SETTINGS_PATH.parent.glob(f"{SETTINGS_PATH.name}.corrupt-*"))

    def _remove_backups(self) -> None:
        for backup in self._backups():
            backup.unlink()

    def _check_recovers(self, content: bytes) -> None:
        SETTINGS_PATH.write_bytes(content)
        settings = Settings(types.SimpleNamespace())
        # defaults are used, and a warning is recorded
        self.assertEqual(settings.priority, [])
        self.assertEqual(settings.language, default_settings["language"])
        self.assertIsNotNone(settings.load_warning)
        # the broken file is kept for the user
        backups = self._backups()
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), content)
        self.assertFalse(SETTINGS_PATH.exists())
        # the next save writes a valid file, which loads without a warning
        settings.save()
        json.loads(SETTINGS_PATH.read_text(encoding="utf8"))
        self.assertIsNone(Settings(types.SimpleNamespace()).load_warning)
        self._remove_backups()

    def test_invalid_json(self) -> None:
        self._check_recovers(b'{"priority": ["Game A",')

    def test_empty_file(self) -> None:
        self._check_recovers(b"")

    def test_not_an_object(self) -> None:
        self._check_recovers(b'["Game A"]')

    def test_invalid_utf8(self) -> None:
        self._check_recovers(b'{"language": "\xff\xfe"}')

    def test_valid_file_loads_without_warning(self) -> None:
        SETTINGS_PATH.write_text('{"priority": ["Game A"]}', encoding="utf8")
        settings = Settings(types.SimpleNamespace())
        self.assertIsNone(settings.load_warning)
        self.assertEqual(settings.priority, ["Game A"])
        self.assertEqual(self._backups(), [])

    def test_defaults_are_not_shared(self) -> None:
        SETTINGS_PATH.unlink(missing_ok=True)
        settings = Settings(types.SimpleNamespace())
        settings.priority.append("Game A")
        settings.exclude.add("Game B")
        self.assertEqual(default_settings["priority"], [])
        self.assertEqual(default_settings["exclude"], set())


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.original = SETTINGS_PATH.read_bytes() if SETTINGS_PATH.exists() else None

    def tearDown(self) -> None:
        SETTINGS_PATH.with_name(f"{SETTINGS_PATH.name}.new").unlink(missing_ok=True)
        if self.original is None:
            SETTINGS_PATH.unlink(missing_ok=True)
        else:
            SETTINGS_PATH.write_bytes(self.original)

    def _load(self, content: dict) -> Settings:
        SETTINGS_PATH.write_text(json.dumps(content), encoding="utf8")
        return Settings(types.SimpleNamespace())

    def test_priority_modes(self) -> None:
        cases = {
            0: (GameSelection.SELECTED, CampaignOrder.AS_LISTED),
            1: (GameSelection.ALL_EXCEPT_EXCLUDED, CampaignOrder.ENDING_SOONEST),
            2: (GameSelection.ALL_EXCEPT_EXCLUDED, CampaignOrder.LOW_AVAILABILITY),
        }
        for value, expected in cases.items():
            with self.subTest(priority_mode=value):
                settings = self._load(
                    {"priority_mode": {"__type": "PriorityMode", "data": value}}
                )
                self.assertEqual((settings.game_selection, settings.campaign_order), expected)
                # the migrated file is written back without the old key
                settings.save()
                saved = json.loads(SETTINGS_PATH.read_text(encoding="utf8"))
                self.assertNotIn("priority_mode", saved)
                self.assertEqual(
                    self._load(saved).game_selection, expected[0]
                )

    def test_unknown_priority_mode(self) -> None:
        settings = self._load({"priority_mode": {"__type": "PriorityMode", "data": 99}})
        self.assertIs(settings.game_selection, default_settings["game_selection"])
        self.assertIs(settings.campaign_order, default_settings["campaign_order"])

    def test_tray_settings(self) -> None:
        settings = self._load({"tray_notifications": False, "autostart_tray": True})
        self.assertFalse(settings.claim_notifications)
        settings.save()
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf8"))
        self.assertNotIn("tray_notifications", saved)
        self.assertNotIn("autostart_tray", saved)
        self.assertFalse(saved["claim_notifications"])

    def test_new_settings_win(self) -> None:
        settings = self._load(
            {
                "priority_mode": {"__type": "PriorityMode", "data": 1},
                "game_selection": {"__type": "GameSelection", "data": "selected"},
                "campaign_order": {"__type": "CampaignOrder", "data": "as_listed"},
            }
        )
        self.assertIs(settings.game_selection, GameSelection.SELECTED)
        self.assertIs(settings.campaign_order, CampaignOrder.AS_LISTED)

    def test_unknown_enum_value_falls_back(self) -> None:
        settings = self._load(
            {"campaign_order": {"__type": "CampaignOrder", "data": "random"}}
        )
        self.assertIs(settings.campaign_order, default_settings["campaign_order"])


class GameRulesTests(unittest.TestCase):
    def rules(self, selection: GameSelection, order: CampaignOrder) -> GameRules:
        settings = types.SimpleNamespace(
            game_selection=selection,
            campaign_order=order,
            priority=["Game B", "game a"],
            exclude={"GAME C"},
        )
        return GameRules(settings)  # type: ignore[arg-type]

    def test_selected_games_only(self) -> None:
        rules = self.rules(GameSelection.SELECTED, CampaignOrder.AS_LISTED)
        self.assertTrue(rules.allows("Game A"))
        self.assertTrue(rules.allows(" game b "))
        self.assertFalse(rules.allows("Game D"))
        # the exclude list is not used in this mode
        self.assertFalse(rules.allows("Game C"))
        self.assertLess(rules.sort_key("Game B", None), rules.sort_key("Game A", None))

    def test_all_except_excluded(self) -> None:
        rules = self.rules(GameSelection.ALL_EXCEPT_EXCLUDED, CampaignOrder.AS_LISTED)
        self.assertTrue(rules.allows("Game D"))
        self.assertFalse(rules.allows("game c"))
        # "As listed" falls back to the end time: there is no list to follow
        self.assertIs(rules.order, CampaignOrder.ENDING_SOONEST)

    def test_orders(self) -> None:
        from datetime import datetime, timedelta, timezone

        soon = datetime.now(timezone.utc) + timedelta(hours=1)
        late = soon + timedelta(days=1)
        rules = self.rules(GameSelection.SELECTED, CampaignOrder.ENDING_SOONEST)
        self.assertLess(rules.sort_key("Game A", soon), rules.sort_key("Game B", late))
        rules = self.rules(GameSelection.SELECTED, CampaignOrder.LOW_AVAILABILITY)
        self.assertLess(
            rules.sort_key("Game B", late, 0.5), rules.sort_key("Game A", soon, 2.0)
        )


if __name__ == "__main__":
    unittest.main()
