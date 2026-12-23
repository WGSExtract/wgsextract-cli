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

    def test_failed_capture_preserves_saved_activation(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as temp:
            record = Path(temp) / "activation.json"
            record.write_text('{"prefix":"chosen environment"}', encoding="utf-8")
            before = record.read_bytes()
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "capture", str(record)],
                input='{"environment_variables": {"CONDA_PREFIX": "missing"}}',
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(record.read_bytes(), before)

    def test_capture_replaces_stale_record_after_validation(self):
        import json
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as temp:
            record = Path(temp) / "activation.json"
            record.write_text('{"prefix":"previous dev"}', encoding="utf-8")
            variables = json.loads(
                (SCRIPT.parents[4] / "tests/fixtures/pixi-dev-shell.json").read_text()
            )
            variables = {
                k: v.format(app=temp, pixi="pixi") for k, v in variables.items()
            }
            variables.update(
                CONDA_PREFIX=sys.prefix,
                PATH=str(Path(sys.executable).parent),
                PIXI_ENVIRONMENT_NAME="default",
            )
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "capture", str(record)],
                input=json.dumps({"environment_variables": variables}),
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(record.read_text())["prefix"],
                str(Path(sys.prefix).resolve()),
            )
            self.assertEqual(result.stderr.count("Replaced saved environment"), 1)
            self.assertFalse(record.with_suffix(".pending").exists())

    def test_capture_retries_transient_replace_and_preserves_record_on_exhaustion(self):
        import io
        import json
        import sys

        spec = importlib.util.spec_from_file_location("installed_cli", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        payload = json.dumps(
            {
                "environment_variables": {
                    "CONDA_PREFIX": sys.prefix,
                    "PATH": str(Path(sys.executable).parent),
                }
            }
        ).encode()
        original_replace = Path.replace
        for failures in (1, 3):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as temp:
                record = Path(temp) / "activation.json"
                record.write_text('{"prefix":"old dev"}')
                calls = []

                def replace(source, target):
                    calls.append(target)
                    if len(calls) <= failures:
                        raise PermissionError("reader holds old record")
                    return original_replace(source, target)

                with (
                    patch("pathlib.Path.replace", replace),
                    patch("time.sleep") as sleep,
                    patch("sys.stdin", io.TextIOWrapper(io.BytesIO(payload))),
                ):
                    if failures == 3:
                        with self.assertRaises(PermissionError):
                            module.capture(record)
                        self.assertEqual(
                            json.loads(record.read_text())["prefix"], "old dev"
                        )
                    else:
                        module.capture(record)
                        self.assertEqual(
                            json.loads(record.read_text())["prefix"],
                            str(Path(sys.prefix).resolve()),
                        )
                self.assertEqual(len(calls), min(failures + 1, 3))
                self.assertEqual(sleep.call_count, min(failures, 2))

    def test_posix_failed_capture_with_saved_record_requests_setup(self):
        import shutil
        import subprocess

        if not shutil.which("sh"):
            self.skipTest("POSIX shell unavailable")
        source = (SCRIPT.parent / "posix/setup-wgsextract-pixi.sh").read_text()
        block = source.split(
            'WGSEXTRACT_APP_DIR="$APP_DIR" sh "$script_dir/run-wgsextract-env.sh"', 1
        )[1].split("# Once the runtime", 1)[0]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".pixi").mkdir()
            record = root / ".pixi/wgsextract-activation.json"
            record.write_text('{"prefix":"old dev"}')
            (root / "run-wgsextract-env.sh").write_text("exit 1\n")
            script = 'APP_DIR="$1"; script_dir="$1"; log() { printf "%s\\n" "$*"; };\n'
            script += (
                'WGSEXTRACT_APP_DIR="$APP_DIR" sh "$script_dir/run-wgsextract-env.sh"'
                + block
            )
            result = subprocess.run(
                ["sh", "-c", script, "fixture", str(root)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Run Setup again", result.stdout)
            self.assertNotIn("continue to run through Pixi", result.stdout)
            self.assertEqual(record.read_text(), '{"prefix":"old dev"}')
