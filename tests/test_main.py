from __future__ import annotations

import unittest
from unittest import mock

from tests import _bootstrap  # noqa: F401

from better_drops_miner import main


class GuiFlagTests(unittest.TestCase):
    def test_gui_is_on_by_default(self) -> None:
        parser = main.build_parser()
        self.assertTrue(parser.parse_args([]).gui)
        self.assertTrue(parser.parse_args(["--gui"]).gui)
        self.assertFalse(parser.parse_args(["--no-gui"]).gui)

    def test_open_browser_reports_failure(self) -> None:
        with mock.patch("webbrowser.open", return_value=True) as opened:
            main._open_browser("http://127.0.0.1:1")
        opened.assert_called_once_with("http://127.0.0.1:1")
        with mock.patch("webbrowser.open", side_effect=RuntimeError), mock.patch(
            "builtins.print"
        ) as printed:
            main._open_browser("http://127.0.0.1:1")  # must not raise
        self.assertIn("127.0.0.1:1", printed.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
