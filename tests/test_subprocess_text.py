"""Capture tool output and clean up its subprocesses without getting stuck.

On Windows, Python runs in UTF-8 mode (pixi.toml), so text-mode pipes decode
UTF-8, strictly by default; but Windows' own messages, and some tools', come in
the console code page. A `tools check` died with "'utf-8' codec can't decode
byte 0xf6" that way. Text-mode subprocess calls pass errors= (the wrappers in
core.utils, popen and run_command, do it themselves).
"""

import ast
import os
import select
import signal
import subprocess
import sys
import threading
from contextlib import ExitStack, suppress
from pathlib import Path

import pytest

from tests.fake_tool_launchers import HOST_IS_WINDOWS_ARM64, python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fake_pixi as fake_pixi
from wgsextract_cli.commands.vcf import compare_inputs
from wgsextract_cli.core import dependency_checks, utils
from wgsextract_cli.core.process_registry import process_group_kwargs
from wgsextract_cli.core.utils import UsageError, popen, run_command, wait_with_cancel

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "wgsextract_cli"


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process groups")
def test_compare_1697_closes_stderr_after_launcher_has_exited(tmp_path, monkeypatch):
    timed_out = tmp_path / "child-kept-stderr-open"
    launcher = "import subprocess, sys; subprocess.Popen(sys.argv[1:])"
    child = (
        "import sys, time; from pathlib import Path; "
        "time.sleep(6); Path(sys.argv[1]).touch()"
    )

    def launch_reader(_command, *, stdout, stderr):
        process = popen(
            [sys.executable, "-c", launcher, sys.executable, "-c", child, timed_out],
            stdout=stdout,
            stderr=stderr,
        )
        assert process.wait(timeout=5) == 0
        return process

    monkeypatch.setattr(compare_inputs, "popen", launch_reader)
    with (
        pytest.raises(UsageError, match="Conflicting REF"),
        compare_inputs.vcf_stream(tmp_path / "normalized.bcf"),
    ):
        raise UsageError("Conflicting REF bases")
    assert not timed_out.exists(), "cleanup waited for the child to release stderr"


def test_compare_1697_preserves_usage_error_when_stderr_never_closes(
    tmp_path, monkeypatch
):
    class StuckDrain:
        daemon = False
        waited = False

        def start(self):
            pass

        def join(self, timeout=None):
            assert timeout is not None and 0 < timeout <= 30
            assert not self.waited, "cleanup kept waiting on a stuck reader"
            self.waited = True

        def is_alive(self):
            return True

    def launch_reader(_command, *, stdout, stderr):
        process = popen([sys.executable, "-c", "pass"], stdout=stdout, stderr=stderr)
        process.wait(timeout=5)
        return process

    drain = StuckDrain()
    original = UsageError("Conflicting REF bases")
    with ExitStack() as pipes:

        def start_drain(_target, *, args, daemon=False):
            nonlocal stderr
            stderr = pipes.enter_context(args[0])
            drain.daemon = daemon
            return drain

        stderr = None
        monkeypatch.setattr(compare_inputs, "context_thread", start_drain)
        monkeypatch.setattr(compare_inputs, "popen", launch_reader)
        with pytest.raises(UsageError) as error:
            with compare_inputs.vcf_stream(tmp_path / "normalized.bcf") as stdout:
                raise original
        assert error.value is original
        assert drain.waited
        assert drain.daemon
        assert stdout.closed
        assert stderr is not None and not stderr.closed


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX shell and waitpid")
def test_1213_wait_with_cancel_terminates_and_reaps_process_tree() -> None:
    cancel = threading.Event()
    with subprocess.Popen(
        ["sh", "-c", """trap 'wait; exit 143' TERM; sleep 30 & echo "$!"; wait"""],
        stdout=subprocess.PIPE,
        **process_group_kwargs(),
    ) as parent:
        assert parent.stdout is not None
        child_pid = int(parent.stdout.readline())
        try:
            os.kill(child_pid, 0)
            cancel.set()
            assert not wait_with_cancel(parent, cancel)
            with pytest.raises(ChildProcessError):
                os.waitpid(parent.pid, os.WNOHANG)
            # The sleeping descendant inherits stdout. EOF proves that it
            # exited without depending on when the OS reaps its PID (#1368).
            ready, _, _ = select.select([parent.stdout], [], [], 2)
            assert ready, "descendant still holds stdout after cancellation"
            assert parent.stdout.read(1) == b""
        finally:
            with suppress(ProcessLookupError):
                from wgsextract_cli.core.process_registry import safe_kill_pid

                safe_kill_pid(child_pid, signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal delivery")
@pytest.mark.parametrize(
    ("tool", "executable"),
    [
        ("samtools", "samtools"),
        ("java17", "java"),
        ("wgse-deepvariant", "wgse-deepvariant"),
    ],
)
def test_1766_ctrl_c_reaps_a_blocking_dependency_probe(
    fake_pixi: FakePixi, tmp_path: Path, tool: str, executable: str
) -> None:
    pid_file = tmp_path / "probe.pid"
    path = python_tool(
        fake_pixi.host_bin,
        executable,
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "os.kill(os.getppid(), signal.SIGINT)\n"
        "time.sleep(180)\n",
    )
    probe = (
        f"require({str(path)!r}, weights=False)"
        if tool == "wgse-deepvariant"
        else f"get_tool_version({tool!r})"
    )
    script = f"""
from wgsextract_cli.cli.bootstrap import signal_handlers
from wgsextract_cli.core.dependency_checks import get_tool_version
from wgsextract_cli.core.native_deepvariant import require
with signal_handlers():
    try:
        {probe}
    except KeyboardInterrupt:
        raise SystemExit(130)
"""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert proc.returncode == 130, proc.stderr
        pid = int(pid_file.read_text(encoding="utf-8"))
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        pid_file.unlink()
    finally:
        if pid_file.exists():
            raw = pid_file.read_text(encoding="utf-8").strip()
            if raw:
                with suppress(ProcessLookupError):
                    from wgsextract_cli.core.process_registry import safe_kill_pid

                    safe_kill_pid(int(raw), signal.SIGKILL)


@pytest.mark.parametrize(
    "inherits_output",
    [
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                HOST_IS_WINDOWS_ARM64,
                reason="the ARM64 stand-in launcher ends its child processes on exit",
            ),
        ),
        False,
    ],
)
def test_1766_version_probe_respects_wrapper_pipe_eof(
    fake_pixi: FakePixi, monkeypatch: pytest.MonkeyPatch, inherits_output: bool
) -> None:
    body = (
        "import subprocess, sys\n"
        "banner = 'import time; time.sleep(0.05); print(\"samtools 1.21\")'\n"
        "subprocess.Popen([sys.executable, '-S', '-c', banner])\n"
        if inherits_output
        else "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(60)'],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        'print("samtools 1.21")\n'
    )
    python_tool(fake_pixi.host_bin, "samtools", body)
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_TIMEOUT", 6)
    monkeypatch.setattr(dependency_checks, "VERSION_PROBE_RETRY_TIMEOUT", 10)

    assert dependency_checks.get_tool_version("samtools") == "samtools 1.21"


def _undecodable_text_calls(tree: ast.AST) -> list[int]:
    lines = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
        ):
            continue
        keywords = {k.arg: k.value for k in call.keywords}
        text = keywords.get("text", keywords.get("universal_newlines"))
        if (
            isinstance(text, ast.Constant)
            and text.value is True
            and "errors" not in keywords
        ):
            lines.append(call.lineno)
    return lines


def test_text_mode_subprocesses_tolerate_other_encodings() -> None:
    offenders = []
    for source in sorted(PACKAGE.rglob("*.py")):
        text = source.read_text(encoding="utf-8")
        if text.isascii() and (
            "subprocess" not in text
            or ("text" not in text and "universal_newlines" not in text)
        ):
            continue
        tree = ast.parse(text, str(source))
        offenders += [
            f"{source.relative_to(PACKAGE.parent)}:{line}"
            for line in _undecodable_text_calls(tree)
        ]
    assert not offenders, "text=True without errors=:\n" + "\n".join(offenders)


def test_checker_finds_each_form() -> None:
    tree = ast.parse(
        "subprocess.run(c, text=True)\n"
        "subprocess.Popen(c, universal_newlines=True)\n"
        "subprocess.run(c, text=True, errors='replace')\n"
        "subprocess.run(c)\n"
        "popen(c, text=True)\n"
        "helper(c, text=True)\n"
    )
    assert _undecodable_text_calls(tree) == [1, 2]


# A tool printing a cp1252 "ö" (0xf6), which isn't valid UTF-8.
_NOT_UTF8 = [
    sys.executable,
    "-c",
    "import sys; sys.stdout.buffer.write(b'K\\xf6ln\\n')",
]


def test_wrappers_replace_undecodable_bytes() -> None:
    result = run_command(_NOT_UTF8, capture_output=True)
    assert result.stdout == "K�ln\n"
    proc = popen(_NOT_UTF8, stdout=subprocess.PIPE, text=True)
    out, _ = proc.communicate()
    assert out == "K�ln\n"


@pytest.mark.parametrize("exit_code", [0, 2])
def test_1746_timed_wait_preserves_complete_output(monkeypatch, tmp_path, exit_code):
    original = subprocess.Popen
    children = []
    release = tmp_path / "release"

    def launch(*args, **kwargs):
        child = original(*args, **kwargs)
        children.append(child)
        communicate = child.communicate

        def bounded(*args, **kwargs):
            try:
                return communicate(*args, **kwargs)
            except subprocess.TimeoutExpired:
                release.touch()
                raise

        child.communicate = bounded
        return child

    monkeypatch.setattr(utils.subprocess, "Popen", launch)
    command = [
        Path(sys.executable),
        "-c",
        "import pathlib,sys,time;"
        "sys.stdout.buffer.write(('o'*200000+'☃').encode());sys.stdout.flush();"
        "sys.stderr.buffer.write(('e'*200000+'☃').encode());sys.stderr.flush();"
        "release=pathlib.Path(sys.argv[1]);deadline=time.monotonic()+10;"
        "\nwhile not release.exists() and time.monotonic()<deadline:time.sleep(0.01)"
        "\nassert release.exists(),'communicate timeout did not release child'; "
        "sys.exit(int(sys.argv[2]))",
        str(release),
        str(exit_code),
    ]
    try:
        if exit_code:
            with pytest.raises(utils.ToolExecutionError) as error:
                run_command(command, capture_output=True)
            result = error.value
        else:
            result = run_command(command, capture_output=True)
        assert result.stdout == "o" * 200000 + "☃"
        assert result.stderr == "e" * 200000 + "☃"
        assert result.returncode == exit_code
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def test_interrupted_launch_closes_raw_stderr_pipe(monkeypatch):
    from wgsextract_cli.core.process_registry import proc_registry

    descriptors = []
    original_pipe = os.pipe

    def pipe():
        pair = original_pipe()
        descriptors.extend(pair)
        return pair

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "pipe", pipe)
    monkeypatch.setattr(proc_registry, "spawn", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_command([sys.executable, "-c", "pass"])
    try:
        for descriptor in descriptors:
            with pytest.raises(OSError):
                os.fstat(descriptor)
    finally:
        for descriptor in descriptors:
            with suppress(OSError):
                os.close(descriptor)


@pytest.mark.parametrize("interrupt_at", ["spawn", "relay_setup"])
def test_interrupted_popen_launch_closes_terminal_relays(monkeypatch, interrupt_at):
    from wgsextract_cli.core import live_status
    from wgsextract_cli.core.process_registry import proc_registry

    descriptors = []
    original_pipe = os.pipe
    terminal_calls = 0

    def pipe():
        pair = original_pipe()
        descriptors.extend(pair)
        return pair

    def terminal_bound(*args):
        nonlocal terminal_calls
        terminal_calls += 1
        if interrupt_at == "relay_setup" and terminal_calls == 2:
            raise KeyboardInterrupt
        return True

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(os, "pipe", pipe)
    monkeypatch.setattr(live_status, "terminal_bound", terminal_bound)
    monkeypatch.setattr(proc_registry, "spawn", interrupt)
    with pytest.raises(KeyboardInterrupt):
        popen([sys.executable, "-c", "pass"])
    try:
        assert len(descriptors) == (4 if interrupt_at == "spawn" else 2)
        for descriptor in descriptors:
            with pytest.raises(OSError):
                os.fstat(descriptor)
    finally:
        for descriptor in descriptors:
            with suppress(OSError):
                os.close(descriptor)
