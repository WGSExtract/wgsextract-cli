import codecs
import contextlib
import functools
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from os import PathLike
from pathlib import Path
from typing import (
    IO,
    Concatenate,
    Literal,
    ParamSpec,
    TypeAlias,
    TypeVar,
    overload,
)

from wgsextract_cli.core import execution_context, live_status, stop
from wgsextract_cli.core._managed_popen import ManagedPopen
from wgsextract_cli.core._resource_budget import (
    get_resource_defaults as _get_resource_defaults,
)
from wgsextract_cli.core._resource_budget import (
    get_resource_threads as get_resource_threads,
)
from wgsextract_cli.core._run_log_state import active_run_log, record_command
from wgsextract_cli.core.download_progress import CancelEvent, redact_urls
from wgsextract_cli.core.errors import (
    MissingDependencyError as MissingDependencyError,
)
from wgsextract_cli.core.errors import ToolLaunchError as ToolLaunchError
from wgsextract_cli.core.errors import UsageError as UsageError
from wgsextract_cli.core.errors import WGSExtractError as WGSExtractError
from wgsextract_cli.core.paths import PathInput, command_is_path, expand_path
from wgsextract_cli.core.pipeline_status import check_pipeline, wait_for_pipeline
from wgsextract_cli.core.process_registry import (
    cleanup_processes as cleanup_processes,
)
from wgsextract_cli.core.process_registry import (
    close_pipes,
    proc_registry,
    process_group_kwargs,
    terminate_trees,
)
from wgsextract_cli.core.process_registry import (
    wait_with_cancel as wait_with_cancel,
)
from wgsextract_cli.core.progress import Heartbeat, Worker, process_cpu_seconds
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.runtime import (
    default_thread_tuning_profile as default_thread_tuning_profile,
)
from wgsextract_cli.core.windows_app_control import blocked_child, launch_error_message

_process_group_kwargs = process_group_kwargs

ProcessStream: TypeAlias = int | IO[bytes] | IO[str] | None


# Set while a library (wgsextract_cli.api) call runs, so tools that would
# inherit stdout write to stderr instead and the caller's stdout stays clean.
# A process-wide flag rather than a contextvar because commands start tools
# from worker threads, which do not inherit context; api calls are serialised.
@contextlib.contextmanager
def child_stdout_to_stderr() -> Iterator[None]:
    """Send the stdout of tools started without an explicit stdout to stderr."""
    with execution_context.bound(child_stdout_to_stderr=True):
        yield


def _child_stdout(stdout: ProcessStream) -> ProcessStream:
    """The stdout to give a tool: ``stdout`` itself unless it would inherit
    ours while ``child_stdout_to_stderr`` is active."""
    if stdout is not None or not execution_context.current().child_stdout_to_stderr:
        return stdout
    try:
        if sys.stderr is not None:
            sys.stderr.flush()
            return sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        pass
    try:
        os.fstat(2)
        return 2
    except OSError:
        return subprocess.DEVNULL


class ToolExecutionError(WGSExtractError, subprocess.CalledProcessError):
    """Keep subprocess exception attributes for callers' existing recovery paths."""

    def __str__(self) -> str:
        output = self.stderr or ""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        if block := blocked_child(output):
            return block
        tail = "\n".join(redact_urls(str(output)).strip().splitlines()[-8:])[-2000:]
        tool = Path(str(self.cmd[0])).name if self.cmd else "Tool"
        return f"{tool} failed (exit {self.returncode}): {tail or 'no error output'}"


def get_resource_defaults(
    threads_arg: int | str | None = None,
    memory_arg: str | None = None,
    *,
    stage: Literal["sort", "markdup", "compression", "calling"] = "sort",
) -> tuple[str, str]:
    """Calculate default CPU threads and memory if not provided."""
    return _get_resource_defaults(
        threads_arg, memory_arg, default_thread_tuning_profile, stage=stage
    )


def _normalize_subprocess_cmd(cmd: PathInput | Sequence[object]) -> list[str]:
    """Return the argument list for display, without the OS application name."""
    return _prepare_subprocess_cmd(cmd)[0]


def _prepare_subprocess_cmd(
    cmd: PathInput | Sequence[object],
) -> tuple[list[str], str | None]:
    """Expand shell-style command strings and configured Pixi tool wrappers."""
    # Wrapper commands are built with each platform's quoting (list2cmdline on
    # Windows), so split them the same way; POSIX shlex drops Windows backslashes.
    from wgsextract_cli.core.tool_commands import (
        _tool_command_parts,
        windows_gatk_java_options,
    )

    def split_wrapper_or_keep(value: str) -> list[str]:
        value = expand_path(value)
        if command_is_path(value):
            return [value]
        if "pixi run" in value or " " in value:
            return _tool_command_parts(value)
        return [value]

    literal_executable = isinstance(cmd, PathLike)
    if isinstance(cmd, PathLike):
        cmd_list = [expand_path(cmd)]
    elif isinstance(cmd, str):
        cmd_list = [expand_path(part) for part in shlex.split(cmd)]
    else:
        cmd_list = []
        for index, item in enumerate(cmd):
            if index == 0 and isinstance(item, PathLike):
                literal_executable = True
                cmd_list.append(expand_path(item))
            elif index == 0 and isinstance(item, str):
                cmd_list.extend(split_wrapper_or_keep(item))
            else:
                cmd_list.append(
                    expand_path(item)
                    if isinstance(item, (str, PathLike))
                    else str(item)
                )

    if cmd_list and isinstance(cmd_list[0], str):
        executable = cmd_list[0]
        if (
            not literal_executable
            and executable
            and " " in executable
            and not command_is_path(executable)
        ):
            cmd_list = _tool_command_parts(executable) + cmd_list[1:]
            executable = cmd_list[0]

        if (
            executable
            and Path(executable).name == executable
            and shutil.which(executable) is None
        ):
            from wgsextract_cli.core.dependencies import get_tool_path

            resolved = get_tool_path(executable)
            if resolved:
                if command_is_path(resolved):
                    cmd_list = [resolved] + cmd_list[1:]
                else:
                    cmd_list = _tool_command_parts(resolved) + cmd_list[1:]

    if "--java-options" in cmd_list:
        pixi_mod = sys.modules.get(f"{__package__}.pixi_tools")
        patched_gatk_options = (
            getattr(pixi_mod, "windows_gatk_java_options", None)
            if pixi_mod is not None
            else None
        )
        gatk_options_fn = (
            patched_gatk_options
            if callable(patched_gatk_options)
            else windows_gatk_java_options
        )
        try:
            cmd_list = gatk_options_fn(cmd_list)
        except ValueError as e:
            raise WGSExtractError(str(e)) from e
    if cmd_list:
        from wgsextract_cli.core.windows_arm64 import check_windows_arm64_launch

        try:
            return cmd_list, check_windows_arm64_launch(cmd_list)
        except FileNotFoundError as error:
            raise ToolLaunchError(str(error)) from error
        except (OSError, ValueError) as error:
            raise WGSExtractError(str(error)) from error
    return cmd_list, None


_P = ParamSpec("_P")
_R = TypeVar("_R")
_SUBCOMMAND = re.compile(r"[a-z][a-z0-9_-]*")


def _caller_args(cmd: PathInput | Sequence[object]) -> list[str]:
    """cmd's words as the caller wrote them, before any wrapping."""
    if isinstance(cmd, PathLike):
        return [expand_path(cmd)]
    if isinstance(cmd, str):
        return shlex.split(cmd)
    return [str(a) for a in cmd]


def step_label(args: Sequence[str]) -> str:
    """'samtools view' for a tool and its subcommand, else the tool's name."""
    if not args:
        return "?"
    words = [Path(args[0]).stem]
    if len(args) > 1 and _SUBCOMMAND.fullmatch(args[1]):
        words.append(args[1])
    return " ".join(words)


def _shows_step(
    func: Callable[Concatenate[PathInput | Sequence[object], _P], _R],
) -> Callable[Concatenate[PathInput | Sequence[object], _P], _R]:
    """Name the tool a function runs on the terminal's progress line."""

    @functools.wraps(func)
    def wrapper(
        cmd: PathInput | Sequence[object], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        with live_status.step(step_label(_caller_args(cmd))):
            return func(cmd, *args, **kwargs)

    return wrapper


def _tee_stderr(
    fd: int,
    tail: bytearray,
    target: IO[str] | None,
    redact_output_urls: bool = False,
    sources: Sequence[str] = (),
    on_line: Callable[[str], None] | None = None,
) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    binary = getattr(target, "buffer", None)
    pending = ""
    unread = b""
    with os.fdopen(fd, "rb") as stream:
        while chunk := stream.read1(65536):
            tail.extend(chunk)
            del tail[:-65536]
            if on_line is not None:
                *complete, unread = (unread + chunk).replace(b"\r", b"\n").split(b"\n")
                for text in complete:
                    on_line(text.decode(errors="replace"))
            if target is None:  # no stderr (a windowed GUI): keep the tail only
                continue
            if redact_output_urls:
                pending += decoder.decode(chunk)
                lines = pending.splitlines(keepends=True)
                pending = ""
                for line in lines:
                    if line.endswith(("\n", "\r")):
                        target.write(redact_urls(line, sources=sources))
                        target.flush()
                    else:
                        pending = line
                continue
            if binary is not None:
                binary.write(chunk)
                binary.flush()
            else:
                target.write(decoder.decode(chunk))
                target.flush()
        if on_line is not None and unread:
            on_line(unread.decode(errors="replace"))
        if target is None:
            return
        if redact_output_urls:
            target.write(
                redact_urls(pending + decoder.decode(b"", final=True), sources=sources)
            )
            target.flush()
        elif binary is None:
            target.write(decoder.decode(b"", final=True))


_Relay = tuple[int, int, str]


def _relay_if_terminal(
    stream: ProcessStream, inherited_fd: int, target: str, relays: list[_Relay]
) -> ProcessStream:
    """A pipe instead of ``stream`` when the child would write straight to the
    terminal under the progress line; _start_relays copies it to sys.<target>,
    which clears the line first."""
    if not live_status.terminal_bound(stream, inherited_fd):
        return stream
    read_fd, write_fd = os.pipe()
    relays.append((read_fd, write_fd, target))
    return write_fd


def _start_relays(relays: list[_Relay], launched: bool) -> list[threading.Thread]:  # noqa: TID251 -- an annotation
    threads = []
    for read_fd, write_fd, target in relays:
        os.close(write_fd)
        if not launched:
            os.close(read_fd)
            continue
        thread = execution_context.context_thread(
            target=_tee_stderr,
            args=(read_fd, bytearray(), getattr(sys, target)),
            daemon=True,
        )
        thread.start()
        threads.append(thread)
    return threads


@_shows_step
def run_command(
    cmd: PathInput | Sequence[object],
    capture_output: bool = False,
    check: bool = True,
    env: Mapping[str, str] | None = None,
    stdin: IO[bytes] | IO[str] | int | None = None,
    stdout: IO[bytes] | IO[str] | int | None = None,
    cwd: PathInput | None = None,
    *,
    redact_output_urls: bool = False,
    private_arguments: bool = False,
    on_stderr_line: Callable[[str], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a registered subprocess; private arguments also hide raw errors.

    ``on_stderr_line`` is called, on another thread, with each line the tool
    writes to stderr as it runs. It needs ``check`` and no ``capture_output``."""
    stop.checkpoint()
    capture_output = capture_output or private_arguments
    cmd_list, executable = _prepare_subprocess_cmd(cmd)
    display_cmd = (
        [*cmd_list[:2], "<private arguments>"]
        if private_arguments
        else [redact_urls(part) for part in cmd_list]
    )
    record_command(display_cmd)

    cmd_str = " ".join(display_cmd)
    logging.debug(f"Running: {cmd_str}")

    proc_stdout = (
        stdout
        if stdout is not None
        else (subprocess.PIPE if capture_output else _child_stdout(None))
    )
    stderr_read, stderr_write = (
        os.pipe() if check and not capture_output else (None, None)
    )
    stderr_tail = bytearray()
    stderr_thread = None
    relays: list[_Relay] = []
    text_mode = capture_output or stdout is None
    try:
        proc_stdout = _relay_if_terminal(proc_stdout, 1, "stdout", relays)
        proc_stderr = _relay_if_terminal(
            subprocess.PIPE if capture_output else stderr_write, 2, "stderr", relays
        )
        process = proc_registry.spawn(
            cmd_str,
            cmd_list,
            executable=executable,
            private_arguments=private_arguments,
            stdout=proc_stdout,
            stderr=proc_stderr,
            stdin=stdin,
            text=text_mode,
            encoding="utf-8" if text_mode else None,
            errors="replace" if text_mode else None,
            env=restricted_hts_env(cmd_list, env),
            cwd=cwd,
        )
    except BaseException as error:
        for fd in (stderr_read, stderr_write):
            if fd is not None:
                os.close(fd)
        _start_relays(relays, launched=False)
        if isinstance(error, OSError):
            raise ToolLaunchError(launch_error_message(cmd_list[0], error)) from error
        raise

    relay_threads = _start_relays(relays, launched=True)
    if stderr_read is not None:
        assert stderr_write is not None
        os.close(stderr_write)
        stderr_thread = execution_context.context_thread(
            target=_tee_stderr,
            args=(
                stderr_read,
                stderr_tail,
                sys.stderr,
                redact_output_urls,
                cmd_list,
                on_stderr_line,
            ),
            daemon=True,
        )
        stderr_thread.start()
    try:
        while True:
            stop.checkpoint()
            try:
                res_stdout, res_stderr = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
        for thread in [stderr_thread, *relay_threads]:
            if thread is None:
                continue
            while thread.is_alive():
                stop.checkpoint()
                thread.join(timeout=0.1)
        stop.checkpoint()
        if check and process.returncode != 0:
            if stderr_read is not None:
                res_stderr = "\n".join(
                    stderr_tail.decode(errors="replace").splitlines()[-20:]
                )
            raise ToolExecutionError(
                process.returncode,
                display_cmd,
                None if private_arguments else res_stdout,
                None
                if private_arguments
                else (
                    redact_urls(res_stderr, sources=cmd_list)
                    if isinstance(res_stderr, str)
                    else res_stderr
                ),
            )
        return subprocess.CompletedProcess(
            cmd_list, process.returncode, res_stdout, res_stderr
        )
    except BaseException:
        terminate_trees([process])
        raise
    finally:
        close_pipes(process)
        proc_registry.unregister_process(cmd_str, process)
        if stderr_thread:
            stderr_thread.join(timeout=0.1)


@overload
def popen(
    cmd: PathInput | Sequence[object],
    stdout: ProcessStream = None,
    stderr: ProcessStream = None,
    stdin: ProcessStream = None,
    text: Literal[False] = False,
    env: Mapping[str, str] | None = None,
    cwd: PathInput | None = None,
) -> subprocess.Popen[bytes]: ...


@overload
def popen(
    cmd: PathInput | Sequence[object],
    stdout: ProcessStream = None,
    stderr: ProcessStream = None,
    stdin: ProcessStream = None,
    text: Literal[True] = True,
    env: Mapping[str, str] | None = None,
    cwd: PathInput | None = None,
) -> subprocess.Popen[str]: ...


def popen(
    cmd: PathInput | Sequence[object],
    stdout: ProcessStream = None,
    stderr: ProcessStream = None,
    stdin: ProcessStream = None,
    text: bool = False,
    env: Mapping[str, str] | None = None,
    cwd: PathInput | None = None,
) -> subprocess.Popen[str] | subprocess.Popen[bytes]:
    """
    Start a registered subprocess without waiting for it.
    Default text=False to allow binary pipes (BAM/BCF).
    """
    stop.checkpoint()
    cmd_list, executable = _prepare_subprocess_cmd(cmd)
    display_cmd = [redact_urls(part) for part in cmd_list]
    record_command(display_cmd)

    cmd_str = " ".join(display_cmd)
    logging.debug(f"Popen: {cmd_str}")

    relays: list[_Relay] = []
    child_stdout = _relay_if_terminal(_child_stdout(stdout), 1, "stdout", relays)
    child_stderr = _relay_if_terminal(stderr, 2, "stderr", relays)
    interruptible = stop.checkpoints_enabled()
    try:
        process = proc_registry.spawn(
            cmd_str,
            cmd_list,
            executable=executable,
            factory=ManagedPopen if relays or interruptible else None,
            stdout=child_stdout,
            stderr=child_stderr,
            stdin=stdin,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            env=restricted_hts_env(cmd_list, env),
            cwd=cwd,
        )
    except (OSError, WGSExtractError) as error:
        _start_relays(relays, launched=False)
        if isinstance(error, OSError):
            raise ToolLaunchError(launch_error_message(cmd_list[0], error)) from error
        raise
    if isinstance(process, ManagedPopen):
        if interruptible:
            process.make_pipes_interruptible()
        process.relays = _start_relays(relays, launched=True)

    def _unregister_finished_process() -> None:
        process.wait()
        proc_registry.unregister_process(cmd_str, process)

    execution_context.context_thread(
        target=_unregister_finished_process, daemon=True
    ).start()
    return process


# The path by which a stage run with ``first_writes_to_stdin`` opens its output.
STDIN_PIPE_PATH = "/dev/fd/0"


def can_write_to_stdin_pipe() -> bool:
    """Whether tools here can open ``STDIN_PIPE_PATH`` (not on Windows)."""
    return os.name == "posix" and os.path.isdir("/dev/fd")


def _running(proc: subprocess.Popen[bytes]) -> bool:
    return proc.poll() is None


def run_pipeline(
    stages: Sequence[PathInput | Sequence[object]],
    *,
    stdin: ProcessStream = None,
    stdout: ProcessStream = None,
    env: Mapping[str, str] | None = None,
    description: str = "Pipeline",
    cancel_event: CancelEvent | None = None,
    stderr_dir: PathInput | None = None,
    heartbeat: bool = False,
    expected_reads: int | None = None,
    estimate: Callable[[], tuple[float, float]] | None = None,
    keep_stderr: Mapping[int, PathInput] | None = None,
    fail_fast: bool = False,
    cwd: PathInput | None = None,
    first_writes_to_stdin: bool = False,
    require_full_stream: bool = False,
) -> None:
    """
    Run commands connected stdout-to-stdin, wait for every stage, and raise
    WGSExtractError naming the failed stages, omitting secondary pipe errors.

    Each stage's stderr is spooled to a temp file so a chatty stage cannot fill
    an unread pipe and deadlock the pipeline; a failing stage's stderr tail is
    included in the error. An upstream SIGPIPE is secondary when a downstream
    stage failed or all downstream stages succeeded and stopped reading early.
    Cancellation kills and reaps every started stage before closing its files.
    On a real stage failure, ``fail_fast`` briefly collects concurrent exits
    before stopping live stages that may wait indefinitely for input.
    ``estimate`` returns the shares of the input read and output written,
    which the heartbeat shows until a stage reports its read count.
    ``keep_stderr`` maps a stage's index to a file that receives its whole
    stderr and is kept, for callers that read a tool's report.
    ``first_writes_to_stdin`` gives the first stage the pipe's write end as its
    stdin, for a tool that prints text to stdout but can write its data to
    ``STDIN_PIPE_PATH``; its stdout then goes to its stderr file. It implies
    ``require_full_stream``: every stage must read all its input, so even a closed
    pipe is a failure, and so is BAM data, piped or in a file, that samtools
    reports as lacking its end marker.
    """
    if not stages:
        raise ValueError("run_pipeline requires at least one stage")
    if first_writes_to_stdin and (len(stages) < 2 or stdin is not None):
        raise ValueError("first_writes_to_stdin needs a next stage and no stdin")
    require_full_stream = require_full_stream or first_writes_to_stdin

    kept = {index: os.fspath(path) for index, path in (keep_stderr or {}).items()}
    procs: list[subprocess.Popen[bytes]] = []
    pipeline_step = contextlib.ExitStack()
    stderr_files: list[IO[bytes]] = []
    stdin_pipe: IO[bytes] | None = None
    readers: list[tuple[IO[bytes], bool]] = []
    partials: list[bytes] = []
    monitor: Heartbeat | None = None
    names: list[str] = []
    progress_args = (
        [_normalize_subprocess_cmd(stage) for stage in stages]
        if heartbeat or active_run_log()
        else []
    )

    def aligner_name(args: Sequence[str]) -> str | None:
        for arg in args:
            name = Path(arg).stem
            if name in {
                "bwa",
                "bwa-mem2",
                "bwa-mem3",
                "minimap2",
                "wgse-bwa",
                "wgse-bwa-mem2",
                "wgse-bwa-mem3",
                "wgse-bwa-mem3-compact",
                "wgse-minimap2",
            }:
                return name
        return None

    aligners = [aligner_name(args) for args in progress_args]
    has_aligner = any(aligners)

    estimator = estimate

    def scan() -> None:
        nonlocal estimator
        if estimator and monitor:
            try:
                monitor.estimate(*estimator())
            except (OSError, ValueError) as error:
                # Keep reading stderr: the tool's own final count still matters.
                logging.debug("Progress estimate unavailable: %s", error)
                estimator = None
        for index, (reader, aligner) in enumerate(readers):
            while chunk := reader.read(65536):
                logging.debug(
                    "%s stderr: %s", names[index], chunk.decode(errors="replace")
                )
                if aligner and monitor:
                    data = partials[index] + chunk
                    lines = data.split(b"\n")
                    partials[index] = lines.pop()[-65536:]
                    for line in lines:
                        monitor.read_line(line.decode(errors="replace"))

    failed = True
    try:
        upstream: ProcessStream = stdin
        for index, stage in enumerate(stages):
            to_stdin = first_writes_to_stdin and index == 0
            if cancel_event and cancel_event.is_set():
                raise WGSExtractError(f"{description} cancelled")
            is_last = index == len(stages) - 1
            err_file: IO[bytes]
            if index in kept:
                err_file = open(kept[index], "w+b")
            elif heartbeat or active_run_log():
                err_file = tempfile.NamedTemporaryFile(delete=False, dir=stderr_dir)
            else:
                err_file = tempfile.TemporaryFile(dir=stderr_dir)
            stderr_files.append(err_file)
            if heartbeat or active_run_log():
                args = progress_args[index]
                name = Path(args[0]).stem if args else "?"
                names.append(name)
                readers.append(
                    (
                        open(err_file.name, "rb"),
                        (
                            not has_aligner
                            and any(
                                Path(arg).stem == "samtools"
                                and args[position + 1] == "fastq"
                                for position, arg in enumerate(args[:-1])
                            )
                        )
                        or aligners[index] is not None,
                    )
                )
                partials.append(b"")
            if to_stdin:
                read_fd, write_fd = os.pipe()
                stdin_pipe = open(read_fd, "rb", buffering=0)
                upstream = write_fd
            try:
                proc = popen(
                    stage,
                    stdin=upstream,
                    stdout=err_file
                    if to_stdin
                    else stdout
                    if is_last
                    else subprocess.PIPE,
                    stderr=err_file,
                    env=env,
                    cwd=cwd,
                )
            finally:
                if to_stdin:
                    os.close(write_fd)
            # Close our copy of the previous stage's output so it sees SIGPIPE
            # if this stage exits early.
            if procs and procs[-1].stdout:
                procs[-1].stdout.close()
            if stdin_pipe and not to_stdin:
                stdin_pipe.close()
            procs.append(proc)
            upstream = stdin_pipe if to_stdin else proc.stdout

        pipeline_step.enter_context(
            live_status.step(
                " | ".join(step_label(_caller_args(stage)) for stage in stages)
            )
        )
        if heartbeat or active_run_log():
            aligner = next(
                (
                    (index, name)
                    for index, name in enumerate(aligners)
                    if name is not None
                ),
                None,
            )
            monitor = Heartbeat(
                description,
                expected_reads,
                scan=scan,
                emit=heartbeat,
                step=f"tool:{aligner[1]}" if aligner else None,
                worker=(
                    Worker(
                        names[aligner[0]],
                        functools.partial(_running, procs[aligner[0]]),
                        functools.partial(
                            process_cpu_seconds, *(proc.pid for proc in procs)
                        ),
                    )
                    if aligner
                    else None
                ),
            )
            monitor.__enter__()
        status = wait_for_pipeline(
            procs,
            cancel_event,
            description,
            fail_fast=fail_fast,
            require_full_stream=require_full_stream,
        )
        if monitor:
            monitor.__exit__()
            monitor = None
        check_pipeline(
            status,
            [_caller_args(stage) for stage in stages],
            stderr_files,
            description,
            require_full_stream=require_full_stream,
        )
        failed = False
    finally:
        if failed or any(proc.poll() is None for proc in procs):
            terminate_trees(procs)
        for proc in procs:
            close_pipes(proc)
        if stdin_pipe:
            stdin_pipe.close()
        if monitor:
            monitor.__exit__()
        pipeline_step.close()
        for reader, _ in readers:
            reader.close()
        for err_file in stderr_files:
            name = err_file.name
            err_file.close()
            if isinstance(name, str) and name not in kept.values():
                Path(name).unlink(missing_ok=True)
