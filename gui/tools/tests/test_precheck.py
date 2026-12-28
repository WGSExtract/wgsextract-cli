"""Regression tests for the GUI development precheck."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import precheck


REPAIR = "npm --prefix gui/app ci --include=dev --include=optional"


def write_npm_project(
    app: Path, manifest: dict[str, object], packages: dict[str, dict[str, object]]
) -> None:
    (app / "package.json").write_text(json.dumps(manifest), encoding="utf-8")
    (app / "package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "packages": {"": manifest, **packages}}),
        encoding="utf-8",
    )


@unittest.skipUnless(shutil.which("npm"), "npm is required")
class NpmDependenciesTests(unittest.TestCase):
    def test_issue_1945_missing_or_stale_locked_dependency_blocks_gui_build(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="GUI source ") as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            typescript = app / "node_modules" / "typescript"
            typescript.mkdir(parents=True)
            (typescript / "package.json").write_text(
                json.dumps({"name": "typescript", "version": "7.0.2"})
            )
            write_npm_project(
                app,
                {
                    "name": "dependency-preflight-regression",
                    "dependencies": {"smol-toml": "^1.6.0"},
                    "devDependencies": {"typescript": "^7.0.0"},
                },
                {
                    "node_modules/smol-toml": {"version": "1.9.1"},
                    "node_modules/typescript": {"version": "7.0.2"},
                    "node_modules/optional-platform-tool": {
                        "version": "1.0.0",
                        "optional": True,
                        "os": ["!win32", "!linux", "!darwin"],
                    },
                },
            )
            lockfile = app / "package-lock.json"
            locked = lockfile.read_bytes()
            for version in (None, "1.5.0", "1.6.0", "1.9.1"):
                with self.subTest(installed_version=version):
                    if version is not None:
                        package = app / "node_modules" / "smol-toml"
                        package.mkdir(parents=True, exist_ok=True)
                        (package / "package.json").write_text(
                            json.dumps({"name": "smol-toml", "version": version})
                        )
                    result = precheck.check_npm_dependencies(root)
                    self.assertEqual(result.passed, version == "1.9.1", result.detail)
                    if not result.passed:
                        self.assertIn("smol-toml", result.detail)
            (typescript / "package.json").unlink()
            typescript.rmdir()
            with patch.dict(os.environ, {"NODE_ENV": "production"}):
                result = precheck.check_npm_dependencies(root)
            self.assertFalse(result.passed)
            self.assertIn("typescript", result.detail)
            self.assertIn(REPAIR, result.detail)
            self.assertEqual(lockfile.read_bytes(), locked)

    def test_issue_1945_missing_nested_locked_dependency_blocks_gui_build(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            direct = app / "node_modules" / "@example" / "tool"
            direct.mkdir(parents=True)
            (direct / "package.json").write_text(
                '{"version":"1.0.0"}', encoding="utf-8"
            )
            write_npm_project(
                app,
                {"devDependencies": {"@example/tool": "1.0.0"}},
                {
                    "node_modules/@example/tool": {"version": "1.0.0"},
                    "node_modules/@example/tool/node_modules/helper": {
                        "version": "2.0.0"
                    },
                },
            )
            result = precheck.check_npm_dependencies(root)
            self.assertFalse(result.passed)
            self.assertIn("node_modules/helper", result.detail)
            self.assertIn(REPAIR, result.detail)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_issue_1945_requires_only_the_host_typescript_compiler(self) -> None:
        host = subprocess.check_output(
            ["node", "-p", "`${process.platform}-${process.arch}`"],
            text=True,
            timeout=30,
        ).strip()
        native = f"@typescript/typescript-{host}"
        foreign = "@typescript/typescript-unsupported-x64"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            typescript = app / "node_modules" / "typescript"
            typescript.mkdir(parents=True)
            (typescript / "package.json").write_text(
                '{"version":"7.0.2"}', encoding="utf-8"
            )
            write_npm_project(
                app,
                {"devDependencies": {"typescript": "7.0.2"}},
                {
                    "node_modules/typescript": {
                        "version": "7.0.2",
                        "optionalDependencies": {native: "7.0.2", foreign: "7.0.2"},
                    },
                    f"node_modules/{native}": {"version": "7.0.2", "optional": True},
                    f"node_modules/{foreign}": {"version": "7.0.2", "optional": True},
                },
            )
            result = precheck.check_npm_dependencies(root)
            self.assertFalse(result.passed)
            self.assertIn(native, result.detail)
            self.assertNotIn(foreign, result.detail)
            self.assertIn(REPAIR, result.detail)

            installed = app / "node_modules" / native
            installed.mkdir(parents=True)
            (installed / "package.json").write_text(
                '{"version":"7.0.2"}', encoding="utf-8"
            )
            result = precheck.check_npm_dependencies(root)
            self.assertTrue(result.passed, result.detail)

    def test_issue_1945_run_commands_fail_with_repair_instructions_without_building(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="GUI source ") as temporary:
            root = Path(temporary)
            tools = root / "tools"
            tools.mkdir()
            app = root / "app"
            app.mkdir()
            for script in ("tasks.py", "precheck.py"):
                shutil.copyfile(Path(precheck.__file__).parent / script, tools / script)
            write_npm_project(
                app,
                {
                    "name": "dependency-preflight-regression",
                    "dependencies": {"smol-toml": "^1.6.0"},
                    "scripts": {"dev": "node -e \"console.log('BUILD_STARTED')\" --"},
                },
                {"node_modules/smol-toml": {"version": "1.6.0"}},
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
                    self.assertIn(REPAIR, result.stderr)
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


class ConfigProbeTests(unittest.TestCase):
    def test_app_data_name_matches_launcher(self):
        for name, expected in [
            ("   ", "WGSExtract-gui-dev"),
            (" é ", "bundle"),
            ("a😀b", "a--b"),
        ]:
            with (
                self.subTest(name=name),
                patch.dict(os.environ, {"WGSEXTRACT_GUI_APP_DATA_NAME": name}),
            ):
                self.assertEqual(precheck.app_support_dir().name, expected)

    @unittest.skipIf(os.name == "nt", "POSIX directory permissions")
    def test_config_probe_cleanup_failure_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            tmp_path = Path(temporary)
            probe = tmp_path / ".write-test-fixed"
            probe.touch()
            with (
                patch.object(precheck, "app_support_dir", return_value=tmp_path),
                patch.object(precheck.uuid, "uuid4", return_value="fixed"),
            ):
                tmp_path.chmod(0o555)
                try:
                    result = precheck.check_config_directory()
                    self.assertFalse(result.passed)
                    self.assertTrue(result.detail)
                finally:
                    tmp_path.chmod(0o755)
