"""Issue #1230: the app (wgsextractd) and the CLI saving config.toml at once keep every change.

Both read the file, merge their change and write it back. Without a lock they
share, a save that read the file before the other's write silently undid it.
This runs wgsextractd's real POST /api/config/save against the CLI's real
save_config, started together, many times over.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import sys
import shutil
import subprocess
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from test_bundle_cli_args import CLI_ENV, CLI_ROOT, REPO_ROOT, find_cli_python

SAVES = 100
CLI_KEYS = ("reference_library", "output_directory", "temp_directory", "log_dir")
API_TOKEN = "interop-settings-lock-token-0123456789abcdef"

APP_SAVER = """
import json, sys, urllib.request
url, token, file_path, count = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
print("ready", flush=True)
sys.stdin.readline()
for index in range(count):
    key = f"app_{index}"
    body = json.dumps({"controlID": "settings", "path": file_path, "values": {key: "saved"}}).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/api/config/save",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-GFC-Token": token},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        assert resp.status == 200, resp.status
"""
CLI_SAVER = """
import json, logging, sys
from wgsextract_cli.core import config
logging.disable(logging.WARNING)  # the app's keys are unknown settings to the CLI
file, count, keys = sys.argv[1], int(sys.argv[2]), json.loads(sys.argv[3])
config.set_config_path(file)
print("ready", flush=True)
sys.stdin.readline()
for index in range(count):
    config.save_config({keys[index % len(keys)]: f"/cli/{index}"})
"""


def _stop_child(process: subprocess.Popen[str]) -> None:
    try:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()


def _start_child(test: unittest.TestCase, *args, **kwargs) -> subprocess.Popen[str]:
    process = subprocess.Popen(*args, **kwargs)
    test.addCleanup(_stop_child, process)
    return process


def _wait_ready(process: subprocess.Popen[str], timeout: float = 20) -> str:
    assert process.stdout is not None
    lines: queue.Queue[str] = queue.Queue()
    reader = threading.Thread(
        target=lambda: lines.put(process.stdout.readline()), daemon=True
    )
    reader.start()
    try:
        return lines.get(timeout=timeout)
    except queue.Empty as error:
        raise TimeoutError("child did not report ready") from error


def _find_or_build_daemon() -> Path | None:
    env_bin = os.environ.get("WGSEXTRACTD_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    name = "wgsextractd.exe" if os.name == "nt" else "wgsextractd"
    dist_bin = REPO_ROOT / "app" / "dist" / name
    if dist_bin.is_file():
        return dist_bin
    go = shutil.which("go")
    if not go:
        return None
    dist_bin.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [go, "build", "-trimpath", "-o", str(dist_bin), "./cmd/wgsextractd"],
        cwd=CLI_ROOT / "daemon",
        env={**os.environ, "CGO_ENABLED": "0"},
        check=True,
    )
    return dist_bin


class SettingsLockInteropTests(unittest.TestCase):
    def test_1230_app_and_cli_saves_at_once_keep_every_change(self) -> None:
        python = find_cli_python()
        if python is None:
            message = f"no Python can import the CLI from {CLI_ROOT / 'src'}"
            if os.environ.get("CI"):
                self.fail(message)
            self.skipTest(message)
        daemon_bin = _find_or_build_daemon()
        if daemon_bin is None:
            self.skipTest("wgsextractd binary not built and go toolchain not found")
        with tempfile.TemporaryDirectory(prefix="wgsextract-1230-") as folder:
            root = Path(folder)
            file = root / "config.toml"
            bundle = root / "bundle"
            bundle.mkdir()
            manifest = {
                "id": "lock-interop",
                "displayName": "Lock Interop",
                "summary": "Interop fixture",
                "pages": [
                    {
                        "id": "main",
                        "title": "Main",
                        "sections": [
                            {
                                "id": "cfg",
                                "controls": [
                                    {
                                        "id": "settings",
                                        "kind": "configEditor",
                                        "label": "Settings",
                                        "configFile": {"path": str(file)},
                                        "settings": [
                                            {
                                                "id": f"app_{i}",
                                                "key": f"app_{i}",
                                                "kind": "text",
                                                "label": f"app_{i}",
                                            }
                                            for i in range(SAVES)
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
            (bundle / "manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            port_file = root / "daemon.port"
            daemon = _start_child(
                self,
                [
                    str(daemon_bin),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--bundle",
                    str(bundle),
                    "--workspace-dir",
                    str(root),
                    "--config-file",
                    str(file),
                ],
                env={
                    **os.environ,
                    "GFC_API_TOKEN": API_TOKEN,
                    "GFC_PORT_FILE": str(port_file),
                },
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            port = 0
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if daemon.poll() is not None:
                    self.fail(
                        f"wgsextractd exited early: {daemon.stderr.read() if daemon.stderr else ''}"
                    )
                if port_file.is_file():
                    raw = port_file.read_text(encoding="utf-8").strip()
                    if raw.isdigit():
                        port = int(raw)
                        break
                time.sleep(0.05)
            self.assertGreater(port, 0, "wgsextractd did not report its listen port")
            base_url = f"http://127.0.0.1:{port}"

            savers = [
                _start_child(
                    self,
                    [
                        str(python),
                        "-c",
                        APP_SAVER,
                        base_url,
                        API_TOKEN,
                        str(file),
                        str(SAVES),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                ),
                _start_child(
                    self,
                    [
                        str(python),
                        "-c",
                        CLI_SAVER,
                        str(file),
                        str(SAVES),
                        json.dumps(CLI_KEYS),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    env=CLI_ENV,
                    text=True,
                ),
            ]
            for saver in savers:
                assert saver.stdout is not None
                self.assertEqual(_wait_ready(saver), "ready\n")
            for saver in savers:
                assert saver.stdin is not None
                saver.stdin.write("go\n")
                saver.stdin.close()
            for saver in savers:
                self.assertEqual(saver.wait(timeout=120), 0)
                assert saver.stdout is not None
                saver.stdout.close()

            saved = tomllib.loads(file.read_text(encoding="utf-8"))
            lost = [
                f"app_{index}" for index in range(SAVES) if f"app_{index}" not in saved
            ]
            self.assertEqual(lost, [], "the app's saves the CLI overwrote")
            last = {
                CLI_KEYS[index % len(CLI_KEYS)]: f"/cli/{index}"
                for index in range(SAVES - len(CLI_KEYS), SAVES)
            }
            self.assertEqual({key: saved.get(key) for key in CLI_KEYS}, last)
            self.assertEqual(
                sorted(
                    path.name
                    for path in root.iterdir()
                    if path.name.startswith("config.toml")
                ),
                ["config.toml"],
            )


class ChildLifecycleTests(unittest.TestCase):
    def test_stalled_readiness_is_bounded_and_child_is_reaped(self):
        process = _start_child(
            self,
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        watchdog = threading.Timer(5, process.kill)
        watchdog.start()
        try:
            with self.assertRaises(TimeoutError):
                _wait_ready(process, timeout=0.1)
            _stop_child(process)
            self.assertIsNotNone(process.returncode)
            for stream in (process.stdin, process.stdout, process.stderr):
                self.assertTrue(stream.closed)
        finally:
            watchdog.cancel()
            watchdog.join()


if __name__ == "__main__":
    unittest.main()
