"""Regression tests for the GUI development precheck."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import precheck


@unittest.skipUnless(shutil.which("npm"), "npm is required")
class NpmDependenciesTests(unittest.TestCase):
    def test_missing_or_stale_dependency_is_reported_before_gui_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            typescript = app / "node_modules" / "typescript"
            typescript.mkdir(parents=True)
            (typescript / "package.json").write_text(
                json.dumps({"name": "typescript", "version": "7.0.2"})
            )
            (app / "package.json").write_text(
                json.dumps(
                    {
                        "name": "dependency-preflight-regression",
                        "version": "1.0.0",
                        "dependencies": {"smol-toml": "^1.6.0"},
                        "devDependencies": {"typescript": "^7.0.0"},
                    }
                )
            )
            for version in (None, "1.5.0", "1.6.0"):
                with self.subTest(installed_version=version):
                    if version is not None:
                        package = app / "node_modules" / "smol-toml"
                        package.mkdir(parents=True, exist_ok=True)
                        (package / "package.json").write_text(
                            json.dumps({"name": "smol-toml", "version": version})
                        )
                    result = precheck.check_npm_dependencies(root)
                    self.assertEqual(result.passed, version == "1.6.0", result.detail)
                    if not result.passed:
                        self.assertIn("smol-toml", result.detail)
                        self.assertIn("npm --prefix gui/app ci", result.detail)
            (typescript / "package.json").unlink()
            typescript.rmdir()
            with patch.dict("os.environ", {"NODE_ENV": "production"}):
                result = precheck.check_npm_dependencies(root)
            self.assertFalse(result.passed)
            self.assertIn("typescript", result.detail)
            self.assertFalse((app / "package-lock.json").exists())

    def test_gui_run_commands_fail_with_repair_instructions_without_building(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tools = root / "tools"
            tools.mkdir()
            app = root / "app"
            app.mkdir()
            for script in ("tasks.py", "precheck.py"):
                shutil.copyfile(Path(precheck.__file__).parent / script, tools / script)
            (app / "package.json").write_text(
                json.dumps(
                    {
                        "name": "dependency-preflight-regression",
                        "dependencies": {"smol-toml": "^1.6.0"},
                        "scripts": {
                            "dev": "node -e \"console.log('BUILD_STARTED')\" --"
                        },
                    }
                )
            )
            for target in ("dev", "browser", "web"):
                with self.subTest(target=target):
                    result = subprocess.run(
                        [sys.executable, str(tools / "tasks.py"), "run", target],
                        cwd=root,
                        capture_output=True,
                        text=True,
                        timeout=60,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("smol-toml", result.stderr)
                    self.assertIn("npm --prefix gui/app ci", result.stderr)
                    self.assertNotIn("BUILD_STARTED", result.stdout)
            self.assertFalse((app / "node_modules").exists())
            package = app / "node_modules" / "smol-toml"
            package.mkdir(parents=True)
            (package / "package.json").write_text(
                json.dumps({"name": "smol-toml", "version": "1.6.0"})
            )
            result = subprocess.run(
                [sys.executable, str(tools / "tasks.py"), "run", "dev"],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("BUILD_STARTED", result.stdout)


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
