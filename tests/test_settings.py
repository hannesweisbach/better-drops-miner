from __future__ import annotations

import json
import types
import unittest

from tests import _bootstrap  # noqa: F401

from better_drops_miner.constants import SETTINGS_PATH
from better_drops_miner.settings import Settings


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

    def test_tray_settings(self) -> None:
        settings = self._load({"tray_notifications": False, "autostart_tray": True})
        self.assertFalse(settings.claim_notifications)
        settings.save()
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf8"))
        self.assertNotIn("tray_notifications", saved)
        self.assertNotIn("autostart_tray", saved)
        self.assertFalse(saved["claim_notifications"])


if __name__ == "__main__":
    unittest.main()
