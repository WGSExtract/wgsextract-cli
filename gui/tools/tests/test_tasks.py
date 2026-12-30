from __future__ import annotations

import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tasks  # noqa: E402


class TaskResolutionTests(unittest.TestCase):
    def test_lint_runs_standalone_ruff_from_the_locked_environment(self):
        commands = tasks.lint("")
        self.assertIn(["ruff", "check", "tools", "scripts", "tests"], commands)
        self.assertFalse(
            any(command[:3] == [tasks.PYTHON, "-m", "ruff"] for command in commands)
        )

    def test_explicit_test_concurrency_keeps_both_ui_suites_and_python_tests(
        self,
    ) -> None:
        calls = []
        with mock.patch.object(
            tasks, "execute", side_effect=lambda command: calls.append(command) or 0
        ):
            self.assertEqual(tasks.main(["test", "--test-concurrency", "2"]), 0)
        original = tasks.resolve("test", None)
        self.assertEqual(len(calls), len(original))
        for before, after in zip(original, calls, strict=True):
            if before[0] == "npm":
                self.assertEqual(after[-2:], ["--", "--test-concurrency=2"])
                self.assertEqual(after[:-2], before)
            else:
                self.assertEqual(after, before)

    def test_next_checkout_keeps_formatter_line_endings_with_autocrlf(self) -> None:
        """A normal Windows clone must pass Prettier without rewriting its sources."""
        root = Path(__file__).resolve().parents[3]
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            (checkout / ".gitattributes").write_bytes(
                (root / ".gitattributes").read_bytes()
            )
            paths = [
                checkout / "gui/next" / name
                for name in (
                    "src/check.ts",
                    "src/View.svelte",
                    "tests/check.mjs",
                    "package.json",
                    "README.md",
                )
            ]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"first line\nsecond line\n")
            for arguments in (["init", "-q"], ["add", "."]):
                subprocess.run(
                    ["git", "-c", "core.autocrlf=true", *arguments],
                    cwd=checkout,
                    check=True,
                    capture_output=True,
                )
            for path in paths:
                path.unlink()
            subprocess.run(
                ["git", "-c", "core.autocrlf=true", "checkout-index", "--all"],
                cwd=checkout,
                check=True,
                capture_output=True,
            )
            for path in paths:
                self.assertEqual(
                    path.read_bytes(),
                    b"first line\nsecond line\n",
                    str(path.relative_to(checkout)),
                )

    def test_cached_hook_retains_every_check_and_ci_keeps_uncached_lint(self) -> None:
        full = tasks.resolve("lint", None)
        cached = tasks.resolve("lint-cached", None)
        self.assertEqual(len(cached), len(full))
        for original, local in zip(full, cached, strict=True):
            if original == tasks.npm_next("run", "lint"):
                self.assertEqual(local, tasks.npm_next("run", "lint:cached"))
            else:
                self.assertEqual(local, original)
        self.assertIn(tasks.npm_next("run", "lint"), tasks.resolve("ci", None))
        self.assertNotIn(
            tasks.npm_next("run", "lint:cached"), tasks.resolve("ci", None)
        )

    def changed(self, *files: str) -> list[tasks.Command]:
        calls: list[tasks.Command] = []
        with mock.patch.object(
            tasks, "execute", side_effect=lambda command: calls.append(command) or 0
        ):
            self.assertEqual(tasks.main(["lint-cached", "--files", *files]), 0)
        return calls

    def slow_checks(
        self, *files: str, commands: list[tasks.Command] | None = None
    ) -> set[str]:
        """Names of the narrowed checks that run; every other check must be present."""
        names = {
            "run check": "build",
            "run format:changed": "format",
            "run lint:changed": "eslint",
            "run typecheck": "types",
        }
        slow, rest = set(), []
        for command in self.changed(*files) if commands is None else commands:
            name = names.get(" ".join(command[3:5]))
            if "validate-bundle" in command:
                name = "bundles"
            if name:
                slow.add(name)
            else:
                rest.append(command)
        self.assertEqual(rest, tasks.lint("")[5:])
        return slow

    def test_only_the_changed_next_file_is_linted_and_formatted(self) -> None:
        for name in ("src/library.ts", "src/App.svelte"):
            with self.subTest(name):
                commands = self.changed(f"gui/next/{name}", "gui/docs/library.md")
                for script in ("format:changed", "lint:changed"):
                    self.assertIn(tasks.npm_next("run", script, "--", name), commands)
                self.assertEqual(
                    self.slow_checks(commands=commands),
                    {"build", "format", "eslint", "types"},
                )

    def test_changed_files_select_the_slow_checks_they_can_affect(self) -> None:
        cases = {
            "gui/next/scripts/dev.mjs": {"build", "format", "eslint"},
            "gui/next/scripts/dev-build-info.d.mts": {"build", "format", "types"},
            "gui/next/README.md": {"format"},
            "gui/app/shared/types.ts": {"build", "types"},
            "gui/app/scripts/dev.mjs": {"build", "bundles"},
            "gui/examples/WGSExtract/manifest.json": {"bundles"},
            "gui/resources/BuiltinStrings/strings.en.toml": {"build", "bundles"},
            "gui/tools/localization/lint_locales.py": set(),
        }
        for file, expected in cases.items():
            with self.subTest(file):
                self.assertEqual(self.slow_checks(file), expected)

    def test_prose_changes_run_no_checks(self) -> None:
        self.assertEqual(self.changed("gui/docs/library.md", "gui/AGENTS.md"), [])

    def test_lint_configuration_and_large_changes_run_every_check(self) -> None:
        complete = tasks.lint_cached("")
        for name in sorted(tasks.COMPLETE_LINT_INPUTS):
            with self.subTest(name):
                self.assertTrue((tasks.REPO_ROOT / name).is_file())
                self.assertEqual(self.changed(f"gui/{name}"), complete)
        many = [f"gui/next/src/generated-{index:04}.ts" for index in range(200)]
        self.assertEqual(self.changed(*many), complete)

    def test_changed_files_are_rejected_for_the_complete_check(self) -> None:
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            tasks.main(["lint", "--files", "gui/next/src/library.ts"])

    def test_build_defaults_to_web(self) -> None:
        self.assertEqual(
            tasks.resolve("build", None),
            [["npm", "--prefix", tasks.APP_DIR, "run", "build"]],
        )

    def test_run_web_passes_bundle_and_port(self) -> None:
        with mock.patch.dict(
            "os.environ", {"BUNDLE": "examples/GitHelper", "PORT": "9000"}
        ):
            [command] = tasks.resolve("run", "web")
        self.assertEqual(
            command[-4:-2], ["--bundle", str(Path("examples/GitHelper").resolve())]
        )
        self.assertEqual(command[-2:], ["--port", "9000"])

    def test_run_browser_opens_dev_server(self) -> None:
        with mock.patch.dict(
            "os.environ", {"BUNDLE": "examples/GitHelper", "PORT": "9000"}
        ):
            [command] = tasks.resolve("run", "browser")
            [dev_command] = tasks.resolve("run", "dev")
        self.assertEqual(command, [*dev_command, "--open"])

    def test_lint_validates_every_example_bundle(self) -> None:
        validate = next(
            command for command in tasks.lint("") if "validate-bundle" in command
        )
        self.assertIn("examples/WGSExtract", validate)
        self.assertIn("tests/conformance/basic-bundle", validate)

    def test_unknown_target_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            tasks.resolve("build", "swiftui")

    def test_targetless_action_rejects_target(self) -> None:
        with self.assertRaises(SystemExit):
            tasks.resolve("lint", "web")

    def test_ci_runs_web_and_native_checks(self) -> None:
        commands = tasks.resolve("ci", None)
        self.assertEqual(
            commands,
            [
                *tasks.resolve("lint", None),
                *tasks.resolve("test", None),
                *tasks.resolve("tauri-check", None),
            ],
        )

    def test_windows_package_uses_powershell_script(self) -> None:
        with mock.patch.object(tasks, "IS_WINDOWS", True):
            [command] = tasks.resolve("package", "tauri")
        self.assertEqual(command[-1], "tools/packaging/windows/package_tauri.ps1")


if __name__ == "__main__":
    unittest.main()
