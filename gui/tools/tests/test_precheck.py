"""Regression tests for the GUI development precheck."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import precheck


class ConfigDirectoryTests(unittest.TestCase):
    def test_issue_1715_uses_cased_linux_app_data_paths(self) -> None:
        data_home = str(Path.cwd() / "out" / "precheck-data")
        with (
            patch.object(sys, "platform", "linux"),
            patch.dict("os.environ", {"XDG_DATA_HOME": data_home}, clear=True),
        ):
            self.assertEqual(
                precheck.app_support_dir(), Path(data_home) / "WGSExtract-gui-dev"
            )
            with patch.dict(
                "os.environ", {"WGSEXTRACT_GUI_APP_DATA_NAME": "WGSExtract-gui"}
            ):
                self.assertEqual(
                    precheck.app_support_dir(), Path(data_home) / "WGSExtract-gui"
                )
