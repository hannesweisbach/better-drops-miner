from __future__ import annotations

import os
import subprocess
import sys
import unittest

from tests import _bootstrap
from tests._bootstrap import ROOT, SRC

from better_drops_miner import __version__
from better_drops_miner.constants import LANG_PATH, SETTINGS_PATH, WEB_DIR, WORKING_DIR
from better_drops_miner.translate import _


class ProjectTests(unittest.TestCase):
    def test_version_is_exposed(self) -> None:
        self.assertTrue(__version__)

    def test_paths_live_in_data_directory(self) -> None:
        self.assertEqual(WORKING_DIR, _bootstrap.DATA_DIR.resolve())
        self.assertEqual(SETTINGS_PATH.parent, WORKING_DIR)

    def test_package_resources_are_present(self) -> None:
        self.assertTrue((LANG_PATH / "English.json").is_file())
        self.assertTrue((WEB_DIR / "index.html").is_file())
        self.assertTrue((WEB_DIR / "static" / "app.js").is_file())
        self.assertTrue((WEB_DIR / "static" / "style.css").is_file())
        self.assertGreaterEqual(len(list(_.languages)), 20)

    def test_every_language_resolves_core_labels(self) -> None:
        languages = list(_.languages)
        try:
            for language in languages:
                _.set_language(language)
                self.assertTrue(_("gui", "login", "name"))
                self.assertTrue(_("gui", "settings", "general", "name"))
        finally:
            _.set_language("English")

    def test_imports_do_not_require_gui_dependencies(self) -> None:
        script = """
import importlib
import importlib.abc
import os
import sys

forbidden = {"tkinter", "PIL", "pystray", "gi"}

class Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in forbidden or any(fullname.startswith(name + ".") for name in forbidden):
            raise ImportError(f"Blocked GUI dependency: {fullname}")
        return None

sys.meta_path.insert(0, Blocker())

for name in (
    "constants",
    "exceptions",
    "utils",
    "settings",
    "translate",
    "channel",
    "inventory",
    "websocket",
    "twitch",
    "webgui",
    "main",
):
    importlib.import_module("better_drops_miner." + name)

loaded = forbidden.intersection(sys.modules)
if loaded:
    raise SystemExit(f"forbidden modules loaded: {sorted(loaded)}")
print("OK")
"""
        env = os.environ.copy()
        env["DROPS_MINER_DATA_DIR"] = str(_bootstrap.DATA_DIR)
        env["PYTHONPATH"] = str(SRC)
        env["DISPLAY"] = ""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_cli_version(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC)
        proc = subprocess.run(
            [sys.executable, "-m", "better_drops_miner", "--version"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(__version__, proc.stdout)


if __name__ == "__main__":
    unittest.main()
