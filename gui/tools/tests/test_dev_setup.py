"""Focused checks for shared setup prerequisite handling."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/dev_setup.py"
SPEC = importlib.util.spec_from_file_location("dev_setup", SCRIPT)
assert SPEC and SPEC.loader
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


@contextmanager
def smoke_server(replies: list[str]) -> Iterator[tuple[str, list[str]]]:
    """Serve real HTTP responses or disconnect during the response read."""
    received: list[str] = []
    stopped = threading.Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            self.request.settimeout(2)
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                request += chunk
            reply = replies[min(len(received), len(replies) - 1)]
            received.append(reply)
            if reply == "reset":
                # Windows uses shorts for linger; Unix uses ints.
                linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
                self.request.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                self.request.close()
            elif reply in ("disconnect", "stop"):
                self.request.shutdown(socket.SHUT_WR)
                if reply == "stop":
                    stopped.set()
            elif reply == "truncated":
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 18\r\n"
                    b"Connection: close\r\n\r\n<html>"
                )
                self.request.shutdown(socket.SHUT_WR)
            elif reply == "timeout":
                stopped.wait(1.2)
            else:
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 18\r\n"
                    b"Connection: close\r\n\r\n<html>probe</html>"
                )

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 0.05

        def serve() -> None:
            while not stopped.is_set():
                server.handle_request()
            server.server_close()

        thread = threading.Thread(target=serve)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}/", received
        finally:
            stopped.set()
            thread.join(timeout=5)


class BootstrapNodeVersionTests(unittest.TestCase):
    def test_dev_setup_scripts_pin_the_same_node_with_the_undici_tos_fix(self) -> None:
        versions: list[tuple[int, ...]] = []
        for name, pattern in (
            ("dev_setup.sh", r"^    version=(\d+\.\d+\.\d+)$"),
            ("dev_setup.ps1", r'^    \$version = "(\d+\.\d+\.\d+)"$'),
        ):
            with self.subTest(script=name):
                source = SCRIPT.with_name(name).read_text(encoding="utf-8")
                pins = re.findall(pattern, source, re.MULTILINE)
                self.assertEqual(len(pins), 1)
                version = tuple(int(part) for part in pins[0].split("."))
                # Node 24.22.3 first fixed uncaught setTypeOfService errors (#3085).
                self.assertGreaterEqual(version, (24, 22, 3))
                versions.append(version)
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[0], versions[1])


class DesktopPrerequisiteTests(unittest.TestCase):
    def test_issue_1154_closed_port_confirms_smoke_shutdown(self) -> None:
        with smoke_server(["html", "stop"]) as (url, received):
            source = f"print('Web UI: {url}', flush=True);import time; time.sleep(60)"
            setup.smoke([sys.executable, "-c", source])
            self.assertEqual(received, ["html", "stop"])

    def test_issue_1154_smoke_retries_startup_and_waits_for_real_shutdown(
        self,
    ) -> None:
        for failure in ("reset", "disconnect", "truncated"):
            with (
                self.subTest(failure=failure),
                smoke_server([failure, "html", failure, "stop"]) as (url, received),
            ):
                source = (
                    f"print('Web UI: {url}', flush=True);import time; time.sleep(60)"
                )
                setup.smoke([sys.executable, "-c", source])
                self.assertEqual(received, [failure, "html", failure, "stop"])

    def test_issue_1154_smoke_rejects_server_still_answering_after_cleanup(
        self,
    ) -> None:
        for failure in ("html", "reset", "disconnect", "truncated", "timeout"):
            with (
                self.subTest(failure=failure),
                smoke_server(["html", failure, "html"]) as (url, received),
            ):
                source = (
                    f"print('Web UI: {url}', flush=True);import time; time.sleep(60)"
                )
                with self.assertRaisesRegex(
                    RuntimeError, "remained alive after cleanup"
                ):
                    setup.smoke([sys.executable, "-c", source])
                self.assertIn("html", received[2:])

    def test_smoke_preserves_existing_app_files_and_removes_private_workspace(
        self,
    ) -> None:
        node = setup.shutil.which("node")
        if not node:
            self.skipTest("Node is required for the smoke probe")
        variable = (
            "LOCALAPPDATA"
            if sys.platform == "win32"
            else "HOME"
            if sys.platform == "darwin"
            else "XDG_DATA_HOME"
        )
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        for failing in (False, True):
            with (
                self.subTest(failing=failing),
                tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory,
            ):
                personal = Path(directory)
                original = personal / "personal-ui/state.json"
                original.parent.mkdir()
                original.write_text("keep", encoding="utf-8")
                source = (
                    'const fs = require("node:fs"), path = require("node:path");'
                    f"const root = process.env[{json.dumps(variable)}];"
                    "const name = process.env.WGSEXTRACT_GUI_APP_DATA_NAME;"
                    'const marker = path.join(root, name, "state.json");'
                    "fs.mkdirSync(path.dirname(marker), {recursive:true});"
                    'fs.writeFileSync(marker, "smoke");'
                    'console.log("SMOKE_STATE " + JSON.stringify({root, name, marker}));'
                )
                source += (
                    "process.exit(7);"
                    if failing
                    else 'const server = require("node:http").createServer((req, res) => res.end("<html>probe</html>"));'
                    'server.listen(0, "127.0.0.1", () => console.log("Web UI: http://127.0.0.1:" + server.address().port + "/"));'
                )
                with patch.dict(
                    setup.os.environ,
                    {
                        "WGSEXTRACT_GUI_APP_DATA_NAME": "personal-ui",
                        "HOME": str(personal),
                        "LOCALAPPDATA": str(personal),
                        "XDG_DATA_HOME": str(personal),
                    },
                ):
                    if failing:
                        with self.assertRaises(RuntimeError):
                            setup.smoke([node, "-e", source])
                    else:
                        setup.smoke([node, "-e", source])
                    self.assertEqual(
                        setup.os.environ["WGSEXTRACT_GUI_APP_DATA_NAME"], "personal-ui"
                    )
                line = next(
                    line
                    for line in (setup.ROOT / "tmp/dev-setup/dev-smoke.log")
                    .read_text()
                    .splitlines()
                    if line.startswith("SMOKE_STATE ")
                )
                state = json.loads(line.removeprefix("SMOKE_STATE "))
                self.assertNotEqual(state["name"], "personal-ui")
                self.assertTrue(
                    Path(state["root"]).is_relative_to(setup.ROOT / "tmp/dev-setup")
                )
                self.assertFalse(Path(state["root"]).exists())
                self.assertFalse(Path(state["marker"]).exists())
                self.assertEqual(original.read_text(), "keep")

    def test_windows_sdk_needs_um_and_ucrt_from_the_same_version(self) -> None:
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory:
            root = Path(directory)
            kernel = root / "10.0.1/um/x64/kernel32.lib"
            other_ucrt = root / "10.0.2/ucrt/x64/ucrt.lib"
            for library in (kernel, other_ucrt):
                library.parent.mkdir(parents=True)
                library.touch()
            self.assertFalse(setup.windows_sdk_installed(root, "x64"))
            ucrt = root / "10.0.1/ucrt/x64/ucrt.lib"
            ucrt.parent.mkdir(parents=True)
            ucrt.touch()
            self.assertTrue(setup.windows_sdk_installed(root, "x64"))
            self.assertFalse(setup.windows_sdk_installed(root, "arm64"))

    def test_loopback_smoke_uses_latest_port_without_the_users_http_proxy(self) -> None:
        node = setup.shutil.which("node")
        if not node:
            self.skipTest("Node is required for the smoke probe")
        source = (
            'console.log("Web UI: http://127.0.0.1:0/");'
            'const http = require("node:http");'
            'const server = http.createServer((req, res) => res.end("<html>probe</html>"));'
            'server.listen(0, "127.0.0.1", () => console.log('
            '"Web UI: http://127.0.0.1:" + server.address().port + "/"));'
        )
        with patch.dict(
            setup.os.environ,
            {
                "http_proxy": "http://127.0.0.1:1",
                "HTTP_PROXY": "http://127.0.0.1:1",
                "no_proxy": "",
                "NO_PROXY": "",
            },
        ):
            setup.smoke([node, "-e", source])

    def test_missing_desktop_prerequisites_fail_unless_web_only_is_requested(
        self,
    ) -> None:
        for flags, expected in [([], 1), (["--web-only"], 0)]:
            with (
                self.subTest(flags=flags),
                patch.object(sys, "argv", ["dev_setup.py", "--skip-smoke", *flags]),
                patch.object(
                    setup,
                    "desktop_prerequisites",
                    return_value=["Install system libraries"],
                ),
                chdir(Path.cwd()),
                patch.object(setup, "run"),
                patch.object(setup, "run_npm_ci"),
                patch.object(setup, "succeeds", return_value=True),
                patch.object(setup, "smoke") as smoke,
            ):
                self.assertEqual(setup.main(), expected)
                smoke.assert_not_called()

    def test_linux_missing_webkit_prints_admin_commands(self) -> None:
        with (
            patch.object(setup.sys, "platform", "linux"),
            patch.object(setup, "succeeds", return_value=False),
        ):
            instructions = setup.desktop_prerequisites()
        self.assertTrue(any("libwebkit2gtk-4.1-dev" in item for item in instructions))
        self.assertTrue(any("sudo dnf install" in item for item in instructions))

    def test_linux_with_libraries_but_no_compiler_is_not_ready(self) -> None:
        with (
            patch.object(setup.sys, "platform", "linux"),
            patch.object(setup, "succeeds", return_value=True),
            patch.object(setup.shutil, "which", return_value=None),
        ):
            self.assertTrue(setup.desktop_prerequisites())

    def test_macos_needs_working_clang_not_only_xcode_path(self) -> None:
        with (
            patch.object(setup.sys, "platform", "darwin"),
            patch.object(setup, "succeeds", side_effect=[True, False]),
        ):
            self.assertEqual(
                setup.desktop_prerequisites(),
                ["macOS: xcode-select --install (accept the installer dialog)."],
            )


class CompileCacheAdviceTests(unittest.TestCase):
    """New worktrees rebuild every Tauri crate unless sccache can share them."""

    ROOT = Path("/work/src/wgsextract-cli-feature")
    SCCACHE = '[build]\nrustc-wrapper = "sccache"\n'

    def advice(
        self,
        cargo: dict[str, str],
        *,
        sccache: bool = True,
        sccache_config: str | None = None,
        env_basedirs: str | None = None,
        root: Path | None = None,
    ) -> str | None:
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory,
            patch.dict(setup.os.environ, clear=False) as environ,
            patch.object(
                setup.shutil, "which", return_value="/bin/sccache" if sccache else None
            ),
        ):
            for name in (
                "RUSTC_WRAPPER",
                "CARGO_BUILD_RUSTC_WRAPPER",
                "SCCACHE_BASEDIRS",
            ):
                environ.pop(name, None)
            if env_basedirs is not None:
                environ["SCCACHE_BASEDIRS"] = env_basedirs
            home = Path(directory)
            for name, text in cargo.items():
                (home / name).write_text(text, encoding="utf-8")
            config = home / "sccache-config"
            if sccache_config is not None:
                config.write_text(sccache_config, encoding="utf-8")
            return setup.compile_cache_advice(home, root or self.ROOT, config)

    def basedirs(self, *dirs: Path) -> str:
        """A basedirs line as a user types it, Windows backslashes and all."""
        return "basedirs = [" + ", ".join(f"'{d}'" for d in dirs) + "]\n"

    def test_no_advice_once_sccache_strips_this_worktree_root(self) -> None:
        self.assertIsNone(
            self.advice(
                {"config.toml": self.SCCACHE}, sccache_config=self.basedirs(self.ROOT)
            )
        )

    def test_a_parent_folder_in_basedirs_covers_the_worktree(self) -> None:
        self.assertIsNone(
            self.advice(
                {"config.toml": self.SCCACHE},
                sccache_config=self.basedirs(Path("/elsewhere"), self.ROOT.parent),
            )
        )

    def test_a_wrapper_without_this_worktree_in_basedirs_is_not_enough(self) -> None:
        sibling = self.ROOT.parent / "wgsextract-cli"
        for config in (None, self.basedirs(sibling)):
            with self.subTest(config=config):
                advice = self.advice(
                    {"config.toml": self.SCCACHE}, sccache_config=config
                )
                assert advice is not None
                self.assertIn(f"basedirs = ['{self.ROOT}']", advice)

    def test_the_advised_basedirs_line_can_be_pasted_as_is(self) -> None:
        # Issue: a Windows path printed bare, pasted inside double quotes, is invalid TOML.
        # POSIX allows backslashes in a folder name, so this runs everywhere.
        windows_style = "C:\\Users\\me\\src"
        root = (
            Path(windows_style)
            if setup.os.name == "nt"
            else Path("/work", windows_style)
        )
        advice = self.advice({"config.toml": self.SCCACHE}, root=root)
        assert advice is not None
        line = re.search(r"basedirs = \[.*\]", advice)
        assert line is not None
        self.assertIsNone(
            self.advice(
                {"config.toml": self.SCCACHE},
                sccache_config=line.group() + "\n",
                root=root,
            )
        )

    def test_reports_an_sccache_config_that_does_not_parse(self) -> None:
        advice = self.advice(
            {"config.toml": self.SCCACHE},
            sccache_config='basedirs = ["C:\\Users\\me"]\n',
        )
        assert advice is not None
        self.assertIn("not valid TOML", advice)

    def test_sccache_basedirs_from_the_environment_replace_the_file(self) -> None:
        cargo = {"config.toml": self.SCCACHE}
        file_has_root = self.basedirs(self.ROOT)
        self.assertIsNotNone(
            self.advice(cargo, sccache_config=file_has_root, env_basedirs="/elsewhere")
        )
        self.assertIsNone(
            self.advice(
                cargo,
                sccache_config=None,
                env_basedirs=setup.os.pathsep.join(
                    ["/elsewhere", str(self.ROOT.parent)]
                ),
            )
        )

    def test_advises_the_config_file_cargo_actually_reads(self) -> None:
        # Cargo ignores config.toml when the legacy `config` file exists.
        advice = self.advice(
            {"config.toml": self.SCCACHE, "config": "[net]\nretry = 3\n"},
            sccache_config=self.basedirs(self.ROOT),
        )
        assert advice is not None
        self.assertIn('rustc-wrapper = "sccache"', advice)
        self.assertRegex(advice, r"[/\\]config,")

    def test_no_advice_for_another_rustc_wrapper(self) -> None:
        self.assertIsNone(
            self.advice({"config.toml": '[build]\nrustc-wrapper = "/usr/bin/ccache"\n'})
        )

    def test_advises_installing_sccache_when_missing(self) -> None:
        advice = self.advice({}, sccache=False)
        assert advice is not None
        self.assertIn("cargo install sccache", advice)
        self.assertIn("config.toml", advice)
        self.assertIn("basedirs", advice)

    def test_advises_only_configuring_when_sccache_is_installed(self) -> None:
        for cargo in (
            {},
            {"config.toml": "[net]\nretry = 3\n"},
            {"config.toml": "not = [valid toml"},
        ):
            with self.subTest(cargo=cargo):
                advice = self.advice(cargo)
                assert advice is not None
                self.assertIn('rustc-wrapper = "sccache"', advice)
                self.assertNotIn("cargo install", advice)


class NpmCiRetryTests(unittest.TestCase):
    """Bounded CI-only retry and diagnostics for Windows npm 0xC0000409 crashes (#2612)."""

    @staticmethod
    def fake_tool_output(*args: str) -> str:
        if args == ("node", "--version"):
            return "v24.15.0"
        if args == ("npm", "--version"):
            return "11.3.0"
        return "unavailable (unexpected)"

    def make_log_workspace(
        self, root: Path, *, fresh_text: str | None = None
    ) -> tuple[Path, Path, Path | None]:
        logs_dir = root / "_logs"
        logs_dir.mkdir()
        stale = logs_dir / "2026-01-01T00_00_00_000Z-debug-0.log"
        stale.write_text("stale log line\n", encoding="utf-8")
        old_time = time.time() - 3600
        os.utime(stale, (old_time, old_time))
        fresh: Path | None = None
        if fresh_text is not None:
            fresh = logs_dir / "2026-12-10T06_31_00_000Z-debug-0.log"
            fresh.write_text(fresh_text, encoding="utf-8")
        archive_dir = root / "archive"
        return logs_dir, archive_dir, fresh

    def invoke_npm_ci(
        self,
        *,
        platform: str,
        side_effect: list[object],
        retry_on_windows_crash: bool,
        fresh_log_text: str | None = "verbose stack trace line\n",
    ) -> tuple[int, str, str, list[Path], subprocess.CalledProcessError | None]:
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory:
            logs_dir, archive_dir, _ = self.make_log_workspace(
                Path(directory), fresh_text=fresh_log_text
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            raised: subprocess.CalledProcessError | None = None
            with (
                patch.object(setup.sys, "platform", platform),
                patch.object(setup, "run", side_effect=side_effect) as mock_run,
                patch.object(
                    setup, "capture_command_output", side_effect=self.fake_tool_output
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                try:
                    setup.run_npm_ci(
                        "app",
                        retry_on_windows_crash=retry_on_windows_crash,
                        log_dirs=[logs_dir],
                        archive_dir=archive_dir,
                    )
                except subprocess.CalledProcessError as error:
                    raised = error
            archived = sorted(archive_dir.glob("*.log")) if archive_dir.is_dir() else []
            return (
                mock_run.call_count,
                stdout.getvalue(),
                stderr.getvalue(),
                archived,
                raised,
            )

    def test_issue_2612_windows_stack_buffer_overrun_retries_once_and_logs_diagnostics(
        self,
    ) -> None:
        for code in (3221226505, -1073740791):
            with self.subTest(returncode=code):
                error = subprocess.CalledProcessError(
                    code, ["npm", "--prefix", "app", "ci"]
                )
                calls, stdout, stderr, archived, raised = self.invoke_npm_ci(
                    platform="win32",
                    side_effect=[error, None],
                    retry_on_windows_crash=True,
                )
                self.assertIsNone(raised)
                self.assertEqual(calls, 2)
                self.assertIn("0xC0000409", stdout)
                self.assertIn("node v24.15.0", stdout)
                self.assertIn("npm 11.3.0", stdout)
                self.assertIn("verbose stack trace line", stdout)
                self.assertNotIn("stale log line", stdout)
                self.assertEqual(stderr, "")
                self.assertEqual(len(archived), 1)

    def test_issue_2612_windows_stack_buffer_overrun_retry_is_bounded(self) -> None:
        for code in (3221226505, -1073740791):
            with self.subTest(returncode=code):
                error = subprocess.CalledProcessError(
                    code, ["npm", "--prefix", "app", "ci"]
                )
                calls, stdout, stderr, archived, raised = self.invoke_npm_ci(
                    platform="win32",
                    side_effect=[error, error, None],
                    retry_on_windows_crash=True,
                )
                self.assertIs(raised, error)
                self.assertEqual(calls, 2)
                self.assertIn("retrying once", stdout)
                self.assertIn("failing setup", stderr)
                self.assertIn("node v24.15.0", stderr)
                self.assertIn("npm 11.3.0", stderr)
                self.assertIn("verbose stack trace line", stderr)
                self.assertEqual(len(archived), 2)

    def test_issue_2612_non_crash_exit_code_does_not_retry(self) -> None:
        error = subprocess.CalledProcessError(1, ["npm", "--prefix", "app", "ci"])
        calls, stdout, stderr, _, raised = self.invoke_npm_ci(
            platform="win32",
            side_effect=[error, None],
            retry_on_windows_crash=True,
        )
        self.assertIs(raised, error)
        self.assertEqual(calls, 1)
        self.assertEqual(stdout, "")
        self.assertIn("failing setup", stderr)
        self.assertIn("node v24.15.0", stderr)
        self.assertIn("npm 11.3.0", stderr)

    def test_issue_2612_retry_disabled_fails_immediately_on_crash(self) -> None:
        for code in (3221226505, -1073740791):
            with self.subTest(returncode=code):
                error = subprocess.CalledProcessError(
                    code, ["npm", "--prefix", "app", "ci"]
                )
                calls, stdout, stderr, _, raised = self.invoke_npm_ci(
                    platform="win32",
                    side_effect=[error, None],
                    retry_on_windows_crash=False,
                    fresh_log_text=None,
                )
                self.assertIs(raised, error)
                self.assertEqual(calls, 1)
                self.assertEqual(stdout, "")
                self.assertIn("0xC0000409", stderr)
                self.assertIn("no recent npm debug log found", stderr)

    def test_issue_2612_non_windows_does_not_retry_even_when_enabled(self) -> None:
        error = subprocess.CalledProcessError(
            3221226505, ["npm", "--prefix", "app", "ci"]
        )
        calls, stdout, stderr, _, raised = self.invoke_npm_ci(
            platform="linux",
            side_effect=[error, None],
            retry_on_windows_crash=True,
        )
        self.assertIs(raised, error)
        self.assertEqual(calls, 1)
        self.assertEqual(stdout, "")
        self.assertIn("failing setup", stderr)

    def test_issue_2612_diagnostics_select_install_log_before_npm_diagnostics(
        self,
    ) -> None:
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory:
            root = Path(directory)
            cache_dir = root / "npm-cache"
            logs_dir = cache_dir / "_logs"
            logs_dir.mkdir(parents=True)
            archive_dir = root / "archive"
            events: list[str] = []
            clock = [time.time()]

            def write_log(name: str, body: str) -> Path:
                clock[0] += 0.05
                path = logs_dir / name
                path.write_text(body, encoding="utf-8")
                os.utime(path, (clock[0], clock[0]))
                return path

            def fake_capture(*args: str) -> str:
                events.append(" ".join(args))
                if args == ("npm", "config", "get", "cache"):
                    write_log(
                        "2026-12-10T06_30_00_000Z-debug-0.log",
                        "cache query diagnostic log\n",
                    )
                    return str(cache_dir)
                if args == ("node", "--version"):
                    return "v24.15.0"
                if args == ("npm", "--version"):
                    write_log(
                        "2026-12-10T06_32_00_000Z-debug-0.log",
                        "npm version diagnostic log\n",
                    )
                    return "11.3.0"
                return "unavailable (unexpected)"

            attempts = 0

            def fake_run(*args: str) -> None:
                nonlocal attempts
                attempts += 1
                events.append(f"run:{' '.join(args)}")
                if attempts == 1:
                    write_log(
                        "2026-12-10T06_31_00_000Z-debug-0.log",
                        "failed npm ci install log\n",
                    )
                    raise subprocess.CalledProcessError(3221226505, list(args))

            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.object(setup.sys, "platform", "win32"),
                patch.object(setup, "run", side_effect=fake_run),
                patch.object(setup, "capture_command_output", side_effect=fake_capture),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                setup.run_npm_ci(
                    "app",
                    retry_on_windows_crash=True,
                    archive_dir=archive_dir,
                )

            self.assertEqual(
                events,
                [
                    "npm config get cache",
                    "run:npm --prefix app ci",
                    "node --version",
                    "npm --version",
                    "run:npm --prefix app ci",
                ],
            )
            archived = sorted(archive_dir.glob("*.log"))
            self.assertEqual(len(archived), 1)
            self.assertEqual(
                archived[0].read_text(encoding="utf-8"),
                "failed npm ci install log\n",
            )
            out = stdout.getvalue()
            self.assertIn("failed npm ci install log", out)
            self.assertNotIn("cache query diagnostic log", out)
            self.assertNotIn("npm version diagnostic log", out)
            self.assertEqual(stderr.getvalue(), "")

    def test_issue_2612_crash_without_install_log_ignores_diagnostic_logs(
        self,
    ) -> None:
        (setup.ROOT / "tmp").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=setup.ROOT / "tmp") as directory:
            root = Path(directory)
            cache_dir = root / "npm-cache"
            logs_dir = cache_dir / "_logs"
            logs_dir.mkdir(parents=True)
            archive_dir = root / "archive"

            def fake_capture(*args: str) -> str:
                if args == ("npm", "config", "get", "cache"):
                    (logs_dir / "2026-12-10T06_30_00_000Z-debug-0.log").write_text(
                        "cache query diagnostic log\n", encoding="utf-8"
                    )
                    return str(cache_dir)
                if args == ("node", "--version"):
                    return "v24.15.0"
                if args == ("npm", "--version"):
                    (logs_dir / "2026-12-10T06_32_00_000Z-debug-0.log").write_text(
                        "npm version diagnostic log\n", encoding="utf-8"
                    )
                    return "11.3.0"
                return "unavailable (unexpected)"

            error = subprocess.CalledProcessError(
                3221226505, ["npm", "--prefix", "app", "ci"]
            )
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.object(setup.sys, "platform", "win32"),
                patch.object(setup, "run", side_effect=error),
                patch.object(setup, "capture_command_output", side_effect=fake_capture),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    setup.run_npm_ci(
                        "app",
                        retry_on_windows_crash=False,
                        archive_dir=archive_dir,
                    )

            archived = sorted(archive_dir.glob("*.log")) if archive_dir.is_dir() else []
            self.assertEqual(archived, [])
            err = stderr.getvalue()
            self.assertIn("no recent npm debug log found", err)
            self.assertNotIn("cache query diagnostic log", err)
            self.assertNotIn("npm version diagnostic log", err)

    def test_issue_2612_main_cli_flag_controls_npm_ci_retry(self) -> None:
        for flags, expected in [([], False), (["--retry-npm-crash"], True)]:
            with (
                self.subTest(flags=flags),
                patch.object(sys, "argv", ["dev_setup.py", "--skip-smoke", *flags]),
                patch.object(setup.os, "chdir"),
                patch.object(setup, "desktop_prerequisites", return_value=[]),
                patch.object(setup, "run"),
                patch.object(setup, "run_npm_ci") as mock_npm_ci,
                patch.object(setup, "succeeds", return_value=True),
                patch.object(setup, "compile_cache_advice", return_value=None),
            ):
                self.assertEqual(setup.main(), 0)
                self.assertEqual(
                    mock_npm_ci.call_args_list,
                    [
                        (("app",), {"retry_on_windows_crash": expected}),
                        (
                            ("next", "--ignore-scripts"),
                            {"retry_on_windows_crash": expected},
                        ),
                    ],
                )

    def test_go_version_parsing_and_pixi_dev_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            go_mod = root / "go.mod"
            go_mod.write_text("module example.invalid/test\n\ngo 1.27.0\n", "utf-8")
            self.assertEqual(
                setup.read_required_go_version(go_mod),
                ("1.27.0", (1, 27, 0, 1, 0, 0)),
            )

            short_mod = root / "short.mod"
            short_mod.write_text("module example.invalid/test\n\ngo 1.28\n", "utf-8")
            self.assertEqual(
                setup.read_required_go_version(short_mod),
                ("1.28", (1, 28, 0, 1, 0, 0)),
            )
            self.assertIsNone(setup.read_required_go_version(root / "missing.mod"))

            self.assertEqual(
                setup.parse_go_version("go version go1.26.4 linux/amd64"),
                ("1.26.4", (1, 26, 4, 1, 0, 0)),
            )
            self.assertEqual(
                setup.parse_go_version("go version go1.27 darwin/arm64"),
                ("1.27", (1, 27, 0, 1, 0, 0)),
            )
            self.assertEqual(
                setup.parse_go_version("go version go1.27rc1 linux/amd64"),
                ("1.27rc1", (1, 27, 0, 0, 3, 1)),
            )
            self.assertEqual(
                setup.parse_go_version("go version go1.27beta1 linux/amd64"),
                ("1.27beta1", (1, 27, 0, 0, 2, 1)),
            )
            self.assertEqual(
                setup.parse_go_version("go version go1.27.0-rc1 windows/amd64"),
                ("1.27.0-rc1", (1, 27, 0, 0, 3, 1)),
            )
            self.assertIsNone(setup.parse_go_version("not a go version"))
            self.assertIsNone(
                setup.parse_go_version("go version go1.27broken linux/amd64")
            )

            ordered = [
                "1.26.9",
                "1.27alpha1",
                "1.27alpha2",
                "1.27beta1",
                "1.27rc1",
                "1.27rc2",
                "1.27rc10",
                "1.27.0",
                "1.27.1-rc1",
                "1.27.1",
                "1.27.5",
            ]
            tuples = [setup.parse_go_version_tuple(item) for item in ordered]
            for idx in range(len(tuples) - 1):
                left, right = tuples[idx], tuples[idx + 1]
                self.assertIsNotNone(left)
                self.assertIsNotNone(right)
                self.assertLess(
                    left, right, f"Expected {ordered[idx]} < {ordered[idx + 1]}"
                )
            self.assertEqual(
                setup.parse_go_version_tuple("1.27"),
                setup.parse_go_version_tuple("1.27.0"),
            )
            self.assertEqual(
                setup.parse_go_version_tuple("go1.27rc1"),
                setup.parse_go_version_tuple("go1.27.0-rc1"),
            )

            # POSIX Pixi dev Go layout.
            self.assertIsNone(setup.pixi_dev_go_path(root, platform_name="linux"))
            posix_go = root / ".pixi" / "envs" / "dev" / "bin" / "go"
            posix_go.parent.mkdir(parents=True)
            posix_go.write_bytes(b"")
            self.assertEqual(
                setup.pixi_dev_go_path(root, platform_name="linux"), posix_go
            )

            # Windows Pixi dev Go layout prefers Library/bin/go.exe over bin/go.exe.
            win_bin_go = root / ".pixi" / "envs" / "dev" / "bin" / "go.exe"
            win_bin_go.write_bytes(b"")
            self.assertEqual(
                setup.pixi_dev_go_path(root, platform_name="win32"), win_bin_go
            )
            win_lib_go = root / ".pixi" / "envs" / "dev" / "Library" / "bin" / "go.exe"
            win_lib_go.parent.mkdir(parents=True)
            win_lib_go.write_bytes(b"")
            self.assertEqual(
                setup.pixi_dev_go_path(root, platform_name="win32"), win_lib_go
            )

    def test_ensure_daemon_runtime_requires_go_or_prebuilt_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon_dir = root / "daemon"
            daemon_dir.mkdir()
            (daemon_dir / "go.mod").write_text(
                "module example.invalid/daemon\n\ngo 1.27.0\n", "utf-8"
            )
            fake_bin = root / "wgsextractd"
            fake_bin.write_bytes(b"bin")

            # 1. Missing Go on PATH + absent Pixi dev Go fails with daemon/go.mod version.
            with (
                patch.object(setup.shutil, "which", return_value=None),
                patch.object(setup, "prebuilt_daemon_path", return_value=None),
                self.assertRaises(RuntimeError) as missing_err,
            ):
                setup.ensure_daemon_runtime(repo_root=root)
            msg = str(missing_err.exception)
            self.assertIn("Go 1.27.0 or newer", msg)
            self.assertIn("daemon/go.mod", msg)
            self.assertIn("pixi install -e dev", msg)
            self.assertIn("https://go.dev/dl/", msg)

            # 2. Prebuilt WGSEXTRACTD_BIN satisfies preflight without Go.
            with (
                patch.object(setup.shutil, "which", return_value=None),
                patch.dict(os.environ, {"WGSEXTRACTD_BIN": str(fake_bin)}, clear=False),
            ):
                setup.ensure_daemon_runtime(repo_root=root)

            # 3. Available Go on PATH satisfying daemon/go.mod succeeds directly.
            with (
                patch.object(setup.shutil, "which", return_value="/usr/bin/go"),
                patch.object(
                    setup,
                    "probe_go_version",
                    return_value=(
                        "1.27.5",
                        (1, 27, 5, 1, 0, 0),
                        "go version go1.27.5 linux/amd64",
                    ),
                ) as mock_probe,
            ):
                setup.ensure_daemon_runtime(repo_root=root)
                mock_probe.assert_called_once_with("/usr/bin/go", clear_goroot=False)

    def test_ensure_daemon_runtime_falls_back_to_pixi_dev_and_enforces_min_version(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            daemon_dir = root / "daemon"
            daemon_dir.mkdir()
            (daemon_dir / "go.mod").write_text(
                "module example.invalid/daemon\n\ngo 1.27.0\n", "utf-8"
            )
            pixi_go = (
                root / ".pixi" / "envs" / "dev" / "Library" / "bin" / "go.exe"
                if sys.platform == "win32"
                else root / ".pixi" / "envs" / "dev" / "bin" / "go"
            )

            # 1. Old Go (1.26.4) on PATH + absent Pixi dev Go -> rejected with actionable error.
            with (
                patch.object(setup.shutil, "which", return_value="/usr/bin/go"),
                patch.object(setup, "prebuilt_daemon_path", return_value=None),
                patch.object(
                    setup,
                    "probe_go_version",
                    return_value=(
                        "1.26.4",
                        (1, 26, 4, 1, 0, 0),
                        "go version go1.26.4 linux/amd64",
                    ),
                ),
                self.assertRaises(RuntimeError) as old_err,
            ):
                setup.ensure_daemon_runtime(repo_root=root)
            old_msg = str(old_err.exception)
            self.assertIn("Go 1.26.4", old_msg)
            self.assertIn("Go 1.27.0 or newer", old_msg)
            self.assertIn("daemon/go.mod", old_msg)
            self.assertIn("pixi install -e dev", old_msg)
            self.assertIn("https://go.dev/dl/", old_msg)

            # Install fake Pixi dev Go binary.
            pixi_go.parent.mkdir(parents=True)
            pixi_go.write_bytes(b"")

            # 2. Missing Go on PATH + present Pixi dev Go -> uses Pixi dev Go automatically.
            with (
                patch.object(setup.shutil, "which", return_value=None),
                patch.object(
                    setup,
                    "probe_go_version",
                    return_value=(
                        "1.27.5",
                        (1, 27, 5, 1, 0, 0),
                        "go version go1.27.5 linux/amd64",
                    ),
                ) as mock_probe,
            ):
                setup.ensure_daemon_runtime(repo_root=root)
                mock_probe.assert_called_once_with(str(pixi_go), clear_goroot=True)

            # 3. Old Go (1.26.4) on PATH + present Pixi dev Go (1.27.5) -> falls back to Pixi dev Go.
            def probe_side_effect(
                executable: str, *, clear_goroot: bool = False
            ) -> tuple[str, setup.GoVersionTuple, str] | None:
                if executable == "/usr/bin/go":
                    return (
                        "1.26.4",
                        (1, 26, 4, 1, 0, 0),
                        "go version go1.26.4 linux/amd64",
                    )
                if executable == str(pixi_go) and clear_goroot:
                    return (
                        "1.27.5",
                        (1, 27, 5, 1, 0, 0),
                        "go version go1.27.5 linux/amd64",
                    )
                return None

            with (
                patch.object(setup.shutil, "which", return_value="/usr/bin/go"),
                patch.object(
                    setup, "probe_go_version", side_effect=probe_side_effect
                ) as mock_probe,
            ):
                setup.ensure_daemon_runtime(repo_root=root)
                self.assertEqual(mock_probe.call_count, 2)
                self.assertEqual(
                    mock_probe.call_args_list[0].args,
                    ("/usr/bin/go",),
                )
                self.assertEqual(
                    mock_probe.call_args_list[1].args,
                    (str(pixi_go),),
                )
                self.assertTrue(mock_probe.call_args_list[1].kwargs["clear_goroot"])

    def test_ensure_daemon_runtime_rejects_prerelease_go_against_final_requirement(
        self,
    ) -> None:
        for prerelease in ("1.27rc1", "1.27beta1", "1.27.0-rc1"):
            with (
                self.subTest(prerelease=prerelease),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                daemon_dir = root / "daemon"
                daemon_dir.mkdir()
                (daemon_dir / "go.mod").write_text(
                    "module example.invalid/daemon\n\ngo 1.27.0\n", "utf-8"
                )
                pixi_go = (
                    root / ".pixi" / "envs" / "dev" / "Library" / "bin" / "go.exe"
                    if sys.platform == "win32"
                    else root / ".pixi" / "envs" / "dev" / "bin" / "go"
                )

                pre_output = f"go version go{prerelease} linux/amd64"
                parsed_pre = setup.parse_go_version(pre_output)
                self.assertIsNotNone(parsed_pre)
                assert parsed_pre is not None

                pixi_output = "go version go1.27.5 linux/amd64"
                parsed_pixi = setup.parse_go_version(pixi_output)
                self.assertIsNotNone(parsed_pixi)
                assert parsed_pixi is not None

                # 1. Without Pixi dev Go -> prerelease PATH Go does not satisfy 1.27.0.
                with (
                    patch.object(setup.shutil, "which", return_value="/usr/bin/go"),
                    patch.object(setup, "prebuilt_daemon_path", return_value=None),
                    patch.object(
                        setup,
                        "probe_go_version",
                        return_value=(parsed_pre[0], parsed_pre[1], pre_output),
                    ),
                    self.assertRaises(RuntimeError) as pre_err,
                ):
                    setup.ensure_daemon_runtime(repo_root=root)
                msg = str(pre_err.exception)
                self.assertIn(f"Go {prerelease}", msg)
                self.assertIn("Go 1.27.0 or newer", msg)
                self.assertIn("pixi install -e dev", msg)

                # 2. With Pixi dev Go (1.27.5) present -> prefers Pixi dev Go.
                pixi_go.parent.mkdir(parents=True)
                pixi_go.write_bytes(b"")

                def probe_prerelease_then_pixi(
                    executable: str,
                    *,
                    clear_goroot: bool = False,
                    pre: tuple[str, setup.GoVersionTuple] = parsed_pre,
                    pre_out: str = pre_output,
                    pixi: tuple[str, setup.GoVersionTuple] = parsed_pixi,
                    pixi_out: str = pixi_output,
                    pixi_path: Path = pixi_go,
                ) -> tuple[str, setup.GoVersionTuple, str] | None:
                    if executable == "/usr/bin/go":
                        return (pre[0], pre[1], pre_out)
                    if executable == str(pixi_path) and clear_goroot:
                        return (pixi[0], pixi[1], pixi_out)
                    return None

                with (
                    patch.object(setup.shutil, "which", return_value="/usr/bin/go"),
                    patch.object(
                        setup,
                        "probe_go_version",
                        side_effect=probe_prerelease_then_pixi,
                    ) as mock_probe,
                ):
                    setup.ensure_daemon_runtime(repo_root=root)
                    self.assertEqual(mock_probe.call_count, 2)
                    self.assertEqual(mock_probe.call_args_list[1].args, (str(pixi_go),))
                    self.assertTrue(mock_probe.call_args_list[1].kwargs["clear_goroot"])


class SmokeRuntimeTests(unittest.TestCase):
    def test_3161_smoke_passes_selected_prebuilt_daemon(self):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        daemon = (
            tmp_path / "out" / ("wgsextractd.exe" if os.name == "nt" else "wgsextractd")
        )
        daemon.parent.mkdir()
        daemon.touch()
        marker = tmp_path / "selected.txt"
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("WGSEXTRACTD_BIN", None)
        self.enterContext(patch.object(setup, "ROOT", tmp_path / "gui"))
        with (
            patch.object(setup.shutil, "which", return_value=None),
            patch.object(setup, "pixi_dev_go_path", return_value=None),
        ):
            fallback = setup.ensure_daemon_runtime(repo_root=tmp_path)
        self.assertEqual(fallback, daemon)
        with smoke_server(["html", "stop"]) as (url, _):
            source = (
                "import os,time,pathlib;"
                f"pathlib.Path({str(marker)!r}).write_text(os.environ.get('WGSEXTRACTD_BIN',''));"
                f"print('Web UI: {url}',flush=True);time.sleep(60)"
            )
            setup.smoke([sys.executable, "-c", source], prebuilt_daemon=fallback)
        self.assertEqual(marker.read_text(), str(daemon.resolve()))

    @unittest.skipIf(os.name == "nt", "POSIX listen backlog qualification")
    def test_3161_smoke_retries_real_full_backlog_timeout(self):
        tmp_path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        address = listener.getsockname()
        stop = threading.Event()
        fillers = []
        timeouts = []
        connect = socket.socket.connect

        def observed_connect(sock, target):
            try:
                return connect(sock, target)
            except TimeoutError:
                timeouts.append(target)
                raise

        def serve():
            first, _ = listener.accept()
            listener.settimeout(0.2)
            first.recv(8192)
            for _ in range(12):
                filler = socket.socket()
                filler.setblocking(False)
                filler.connect_ex(address)
                fillers.append(filler)
            first.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n<html>")
            first.close()
            stop.wait(2)
            while not stop.is_set():
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    continue
                with client:
                    client.settimeout(0.1)
                    try:
                        data = client.recv(8192)
                        if data:
                            client.sendall(
                                b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
                            )
                    except OSError:
                        pass

        thread = threading.Thread(target=serve)
        thread.start()
        self.enterContext(patch.object(socket.socket, "connect", observed_connect))
        self.enterContext(patch.object(setup, "ROOT", tmp_path))
        source = f"print('Web UI: http://127.0.0.1:{address[1]}/',flush=True);import time;time.sleep(60)"
        try:
            with self.assertRaisesRegex(RuntimeError, "remained alive"):
                setup.smoke([sys.executable, "-c", source])
            self.assertTrue(timeouts)
        finally:
            stop.set()
            thread.join(timeout=5)
            for filler in fillers:
                filler.close()
            listener.close()

    def test_3161_suitable_go_does_not_select_stale_prebuilt(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        daemon = (
            root / "out" / ("wgsextractd.exe" if os.name == "nt" else "wgsextractd")
        )
        daemon.parent.mkdir()
        daemon.write_bytes(b"stale build")
        marker = root / "selected.txt"
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("WGSEXTRACTD_BIN", None)
        self.enterContext(patch.object(setup, "ROOT", root / "gui"))
        self.enterContext(patch.object(setup.shutil, "which", return_value="go"))
        self.enterContext(
            patch.object(
                setup,
                "probe_go_version",
                return_value=("1.99.0", (1, 99, 0, 1, 0, 0), "go version go1.99.0"),
            )
        )
        fallback = setup.ensure_daemon_runtime(repo_root=root)
        self.assertIsNone(fallback)
        with smoke_server(["html", "stop"]) as (url, _):
            source = (
                "import os,time,pathlib;"
                f"pathlib.Path({str(marker)!r}).write_text(os.environ.get('WGSEXTRACTD_BIN',''));"
                f"print('Web UI: {url}',flush=True);time.sleep(60)"
            )
            setup.smoke([sys.executable, "-c", source], prebuilt_daemon=fallback)
        self.assertEqual(marker.read_text(), "")

    @unittest.skipUnless(os.name == "nt", "Windows closed-port timeout behavior")
    def test_3161_windows_closed_port_timeouts_retry_until_deadline(self):
        connect = socket.socket.connect
        timeouts = []

        def observe_connect(sock, address):
            try:
                return connect(sock, address)
            except TimeoutError:
                timeouts.append(address)
                raise

        with (
            smoke_server(["html", "stop"]) as (url, received),
            patch.object(socket.socket, "connect", observe_connect),
        ):
            source = f"print('Web UI: {url}',flush=True);import time;time.sleep(60)"
            setup.smoke([sys.executable, "-c", source])
        self.assertEqual(received, ["html", "stop"])
        self.assertGreaterEqual(len(timeouts), 2)


if __name__ == "__main__":
    unittest.main()
