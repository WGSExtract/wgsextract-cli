"""Installed runtime fallback keeps the selected environment explicit."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[2] / "examples/WGSExtract/scripts/installed_cli.py"
)


class InstalledCliEnvironmentTests(unittest.TestCase):
    def test_missing_activation_falls_back_to_default_environment(self):
        spec = importlib.util.spec_from_file_location("installed_cli", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temp:
            with (
                patch("os.execv", side_effect=SystemExit(0)) as execv,
                patch("subprocess.call", return_value=0) as call,
            ):
                with self.assertRaises(SystemExit) as exited:
                    module.launch(Path(temp) / "missing.json", "pixi", ["--version"])
                self.assertEqual(exited.exception.code, 0)
                command = (
                    execv.call_args.args[1] if execv.called else call.call_args.args[0]
                )
                self.assertEqual(command[command.index("--environment") + 1], "default")
                self.assertIn("--no-install", command)
                self.assertIn("--frozen", command)
