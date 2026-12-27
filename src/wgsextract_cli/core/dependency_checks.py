import contextlib
import errno
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import as_completed
from pathlib import Path
from typing import Any

from wgsextract_cli.core._pixi_env import _is_relative_to
from wgsextract_cli.core.errors import MissingDependencyError, WGSExtractError
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.native_support import (
    is_arm64_docker_host,
    require_native_tool,
    tool_unsupported_reason,
)
from wgsextract_cli.core.operation_signals import report as report_progress
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.pixi_tools import (
    pixi_install_command,
    pixi_run_install_stamp,
)
from wgsextract_cli.core.windows_app_control import blocked_child, blocked_launch
from wgsextract_cli.core.windows_arm64 import (
    assert_native_windows_command,
    unsupported_windows_arm64_tool,
)

from .dependencies import (
    _which_tool,
    check_dependencies,
    get_tool_path,
    get_tool_runtime,
    tool_versions,
)
from .tool_catalog import (
    INSTALL_HINTS,
    OPTIONAL_TOOLS,
    PIXI_SETUP_HINTS,
    PIXI_TOOL_ENVS,
    optional_dependency_tools,
    required_dependency_tools,
)
from .tool_commands import _tool_command_parts


def _pixi_alt_env(tool: str, path: str | None) -> str | None:
    env = PIXI_TOOL_ENVS.get(tool)
    if not path or not env or env == "default":
        return None
    if get_tool_runtime(path) != "pixi":
        return None
    return env


def _pixi_run_env(command: list[str]) -> str | None:
    """The environment of a `pixi run ...` command (including `default`)."""
    if not command or "run" not in command[:2]:
        return None
    if not re.split(r"[\\/]", command[0])[-1].lower().startswith("pixi"):
        return None
    run_idx = command.index("run")
    for index in range(run_idx + 1, len(command)):
        token = command[index]
        if token == "--":
            break
        if token in ("-e", "--environment"):
            return command[index + 1] if index + 1 < len(command) else None
        if token.startswith("--environment="):
            value = token.partition("=")[2]
            return value or None
    return "default"


def _optional_pixi_env(command: list[str]) -> str | None:
    """The environment of a `pixi run ... -e <env> <tool>` command, unless default."""
    env = _pixi_run_env(command)
    return None if env in (None, "default") else env


# Windows' exit codes for a process the system ended (NTSTATUS errors).
_NTSTATUS_CRASHES = {
    0xC0000005: "access violation",
    0xC000001D: "illegal instruction",
    0xC0000094: "integer division by zero",
    0xC00000FD: "stack overflow",
    0xC0000409: "fast fail",
    0xC0000135: "a DLL it needs was not found",
    0xC0000139: "a DLL lacks a function it needs",
    0xC0000142: "a DLL failed to initialize",
    0xC000007B: "not a valid Windows program for this machine",
}


def crash_description(returncode: int) -> str | None:
    """Describe a death by signal (negative code, or 128+N from a wrapper shell),
    or on Windows by an NTSTATUS error."""
    if returncode >= 0xC0000000:
        name = _NTSTATUS_CRASHES.get(returncode, f"NTSTATUS 0x{returncode:08X}")
        return f"crashed ({name})"
    if sys.platform == "win32":
        return None
    signum = -returncode if returncode < 0 else returncode - 128
    if returncode < 0 or 128 < returncode < 160:
        try:
            return f"crashed ({signal.Signals(signum).name})"
        except ValueError:
            return f"crashed (signal {signum})"
    return None


def _launch_failure(tool: str, returncode: int, output: str) -> str | None:
    """Describe a tool that couldn't start: exit 127 (not found, or the
    loader failed) or glibc's missing-library error."""
    if returncode != 127 and "error while loading shared libraries" not in output:
        return None
    first_line = output.splitlines()[0] if output else None
    return f"Error: {first_line or f'{tool} could not be started (exit 127)'}"


_USAGE_RE = re.compile(r"^\s*usage:", re.IGNORECASE | re.MULTILINE)

# A version probe's time limit. A tool's first start on a freshly installed
# Windows PC can take far longer than later ones (Python compiles its bytecode,
# Defender scans every new file): Yleaf's `--help` took 24 s there, then 1 s.
# A loaded Windows CI runner also stalls a process for a minute or two at times.
# A probe that times out is retried once with the longer limit.
VERSION_PROBE_TIMEOUT = 60
VERSION_PROBE_RETRY_TIMEOUT = 180
SLOW_TO_START = "is slow to start"


class _SlowToStart(Exception):
    pass


def _run_probe(
    tool: str, cmd: list[str], cwd: str | None, executable: str | None
) -> subprocess.CompletedProcess[str]:
    """Run a probe command, retrying once with a longer limit on a timeout."""
    from wgsextract_cli.core.operation_signals import checkpoint
    from wgsextract_cli.core.process_registry import run_captured_pipes

    for timeout in (VERSION_PROBE_TIMEOUT, VERSION_PROBE_RETRY_TIMEOUT):
        try:
            return run_captured_pipes(
                cmd,
                executable=executable,
                timeout=timeout,
                cwd=cwd,
                checkpoint=checkpoint,
            )
        except subprocess.TimeoutExpired:
            logging.debug(f"{cmd} timed out after {timeout} seconds")
    raise _SlowToStart(
        f"{tool} {SLOW_TO_START}: {subprocess.list2cmdline(cmd)} did not finish "
        f"in {VERSION_PROBE_TIMEOUT} seconds, nor in "
        f"{VERSION_PROBE_RETRY_TIMEOUT} on a retry"
    )


def _version_output(stdout: str, stderr: str) -> str:
    """Return the version text, without blank and debug lines."""
    lines = []
    for stream_text in (stdout, stderr):
        for line in stream_text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("DEBUG:"):
                continue
            lines.append(stripped)
    return "\n".join(lines)


# Tools whose version isn't printed by --version (bwa-mem2 prints its usage).
# Help-only tools can be available without reporting a version.
VERSION_ARGS = {
    "bwa-mem2": "version",
    "bwa-mem3": "version",
    "vep-cache-builder": "--help",
    "granite": "--help",
    "cnvpytor": "--help",
    "spectre": "version",
}
# samtools 1.10 added --write-index and the file##idx##index output name.
MINIMUM_VERSIONS = {"bcftools": (1, 0), "samtools": (1, 10)}
# Version gates and journaled annotation aliases must not use a dependency banner.
NAMED_VERSION_TOOLS = frozenset(
    {
        *MINIMUM_VERSIONS,
        "bonefish",
        "bwa-mem3",
        "fastvep",
        "run_clair3.sh",
        "gatk",
        "rgatk",
        "samblaster",
        "vep",
        "vep-rs",
    }
)
# Aliases needed for version gates, multiword/usage banners, or undotted Java.
VERSION_BANNER_NAMES = {
    "haplogrep3": "haplogrep 3",
    "java": "openjdk|java",
    "java17": "openjdk|java",
    "run-t1k": "t1k",
    "run_clair3.sh": "clair3",
    "vep": "ensembl-vep|vep",
    "vep-rs": "vep",
    "gatk": "gatk|rgatk|(?:the )?genome analysis toolkit",
}
UNKNOWN_TOOL_VERSION = "Unknown"


def reported_tool_version(version: object) -> str | None:
    """Version text without current or legacy unknown-version markers.

    Keep raw probe values for availability checks; normalize only at display
    and provenance boundaries.
    """
    if not isinstance(version, str) or version.strip() in (
        "",
        UNKNOWN_TOOL_VERSION,
        "Available",
    ):
        return None
    return version


def _version_banner(tool: str, output: str) -> str:
    """Prefer named, then labelled versions, then a plain dotted banner.

    Keep subsequent lines for callers requesting bundled-library versions.
    """
    name = VERSION_BANNER_NAMES.get(tool, re.escape(tool))
    number = r"v?\d+(?:\.\d+)+[\w.+-]*"
    label = r"(?:version|release|ver)\s*[:=]?\s*[\"']?"
    labelled = rf"{label}v?\d[\w.+-]*"
    named_number = number
    if tool in {"java", "java17"}:
        named_number = rf"(?:{number}|\d+(?=\s+\d{{4}}-\d{{2}}-\d{{2}}(?:\s|$)))"
    named = (
        rf"(?:{name})(?:\s+\([^)]*\))?[\s,:]+"
        rf"(?:{labelled}|[(\"']?{named_number})"
    )
    pattern = re.compile(
        rf"(?:^|>\s+|(?P<starting>\[Starting\s+))(?P<banner>{named}.*)",
        re.IGNORECASE,
    )
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if match := pattern.search(line):
            banner = match.group("banner")
            if match.group("starting"):
                banner = banner.removesuffix("]")
            return "\n".join([banner, *lines[index + 1 :]])

    labelled_pattern = re.compile(rf"^{labelled}.*", re.IGNORECASE)
    for index, line in enumerate(lines):
        if labelled_pattern.match(line):
            return "\n".join(lines[index:])

    for index, line in enumerate(lines):
        if re.fullmatch(number, line):
            return "\n".join(lines[index:])
    if tool in NAMED_VERSION_TOOLS:
        return UNKNOWN_TOOL_VERSION

    # Plain banners allow up to four words/one qualifier before a dotted version,
    # but not path/URL/timestamp prefixes or diagnostic words anywhere in the line.
    plain = re.compile(
        rf"^(?:[a-z][\w-]*(?:[ \t]+[a-z][\w-]*){{0,3}}"
        rf"(?:\s+\([^)]*\))?[\s,:]+)?"
        rf"(?:{label})?[(\"']?{number}(?=$|[\s)\"',;]).*",
        re.IGNORECASE,
    )
    diagnostic = re.compile(
        r"\b(?:requires?|required|warning|warn|error|failed|failure|traceback|"
        r"usage|exception|missing|using|loading|building|compiled|preparing|"
        r"install|installed)\b"
        r"|^\d{4}\.\d{1,2}\.\d{1,2}(?:\s|$)",
        re.IGNORECASE,
    )
    for index, line in enumerate(lines):
        if plain.fullmatch(line) and not diagnostic.search(line):
            return "\n".join(lines[index:])
    return UNKNOWN_TOOL_VERSION


def get_tool_version(tool: str, *, full_banner: bool = False) -> str | None:
    """Attempt to get the version of a tool by running it.

    Successful probes are cached per process, by command. Return the first
    line unless the caller needs a bundled library's version too."""
    if reason := (
        unsupported_windows_arm64_tool(tool) or tool_unsupported_reason(tool)
    ):
        return f"Error: {reason}"
    # Use the path/command from get_tool_path to handle pixi correctly
    cmd_base = get_tool_path(tool)
    if not cmd_base:
        return None
    return _tool_version_at(tool, cmd_base, full_banner=full_banner)


def bcftools_at_least(major: int, minor: int) -> bool:
    """Compare the leading major and minor numbers from the bcftools banner."""
    version = get_tool_version("bcftools") or ""
    match = re.match(r"bcftools (\d+)\.(\d+)", version)
    return bool(match and (int(match[1]), int(match[2])) >= (major, minor))


_VERSION_CACHE_SCHEMA = "wgsextract.tool-versions/1"
_VERSION_CACHE_LOCK = threading.Lock()


def _persistent_version_cache_path() -> Path:
    """In the state directory, which is removed with the install."""
    from wgsextract_cli.core.last_run import state_directory

    return state_directory() / "tool-versions.json"


def _remove_old_version_caches() -> None:
    """Drop the caches that 0.18.0 and 0.18.1 kept for this install in the
    user's cache folder, which no uninstaller removes. Other installs' stay."""
    from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root

    folder = wgsextract_cache_root() / "tool-versions"
    for path in folder.glob("*.json"):
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
            fingerprints = [entry["fp"] for entry in entries.values()]
            # The tool itself, or the environment `pixi run` starts it in.
            used = [fp[0] for fp in fingerprints]
            used += [fp[2][1] for fp in fingerprints if fp[2]]
        except (OSError, ValueError, LookupError, TypeError, AttributeError):
            continue
        if any(_is_relative_to(str(item), sys.prefix) for item in used):
            with contextlib.suppress(OSError):
                path.unlink()
    for empty in (folder, folder.parent):
        with contextlib.suppress(OSError):
            empty.rmdir()


def _persistent_version_key(key: tuple[str, ...]) -> str:
    """The on-disk entry key: the probe command plus the platform identity.

    Unlike the in-memory cache, the file is shared by every process that uses
    this cache root, which can run under another architecture (Rosetta, x64
    emulation on Windows on Arm)."""
    return json.dumps([sys.platform, platform.machine(), *key], separators=(",", ":"))


def _serialize_fingerprint(fingerprint: tuple[object, ...]) -> list[object]:
    def _encode(value: object) -> object:
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, tuple):
            return [_encode(item) for item in value]
        return value

    return [_encode(item) for item in fingerprint]


def _load_persistent_version(
    key: tuple[str, ...], fingerprint: tuple[object, ...]
) -> str | None:
    path = _persistent_version_cache_path()
    try:
        with _VERSION_CACHE_LOCK:
            if not path.is_file():
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != _VERSION_CACHE_SCHEMA:
        return None
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return None
    serialized_key = _persistent_version_key(key)
    entry = entries.get(serialized_key)
    if not isinstance(entry, dict):
        return None
    if entry.get("fp") != _serialize_fingerprint(fingerprint):
        return None
    version = entry.get("version")
    return (
        version
        if isinstance(version, str) and not version.startswith("Error:")
        else None
    )


def _store_persistent_version(
    key: tuple[str, ...], fingerprint: tuple[object, ...], version: str
) -> None:
    from wgsextract_cli.core.atomic_output import atomic_write

    path = _persistent_version_cache_path()
    serialized_key = _persistent_version_key(key)
    serialized_fp = _serialize_fingerprint(fingerprint)
    try:
        with _VERSION_CACHE_LOCK:
            entries: dict[str, object] = {}
            if not path.exists():
                _remove_old_version_caches()
            if path.is_file():
                try:
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    if (
                        isinstance(existing, dict)
                        and existing.get("schema") == _VERSION_CACHE_SCHEMA
                        and isinstance(existing.get("entries"), dict)
                    ):
                        entries = dict(existing["entries"])
                except (OSError, ValueError):
                    entries = {}
            entries[serialized_key] = {"fp": serialized_fp, "version": version}
            path.parent.mkdir(parents=True, exist_ok=True)
            data = (
                json.dumps(
                    {"schema": _VERSION_CACHE_SCHEMA, "entries": entries},
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            atomic_write(path, data)
    except OSError:
        pass


def _tool_version_at(tool: str, cmd_base: str, *, full_banner: bool = False) -> str:
    full_cmd = _tool_command_parts(cmd_base)
    try:
        checked = assert_native_windows_command(full_cmd)
    except (OSError, ValueError) as error:
        return f"Error: {error}"
    pixi_env = _pixi_run_env(full_cmd)
    optional_env = None if pixi_env in (None, "default") else pixi_env
    install_stamp = None
    if optional_env:
        # With --no-install, Pixi can run the wrong tool from PATH when its
        # environment is absent. Check the real install marker every time.
        install_stamp = pixi_run_install_stamp(full_cmd, optional_env)
        if install_stamp is None:
            command = pixi_install_command(tool)
            hint = (
                f" Run: {command}"
                if command
                else " See the installation guide for host support."
            )
            return f"Error: Pixi env '{optional_env}' is not installed.{hint}"
        if "--no-install" not in full_cmd:
            full_cmd.insert(full_cmd.index("run") + 1, "--no-install")
        if "--frozen" not in full_cmd:
            full_cmd.insert(full_cmd.index("--no-install") + 1, "--frozen")
    elif pixi_env is not None:
        install_stamp = pixi_run_install_stamp(full_cmd, pixi_env)

    key = (tool, *full_cmd)
    executable = Path(checked or shutil.which(full_cmd[0]) or full_cmd[0])
    exe_stamp = file_stamp(executable)
    abs_arg_stamps = tuple(
        (arg, file_stamp(Path(arg))) for arg in full_cmd[1:] if Path(arg).is_absolute()
    )
    fingerprint = (
        executable,
        exe_stamp,
        install_stamp,
        *abs_arg_stamps,
    )
    # Persist across runs only when the underlying tool binary can be resolved
    # and fingerprinted (for `pixi run` wrappers, including `default`, require
    # both the environment install marker and the wrapped executable stamp).
    can_persist = (
        exe_stamp is not None
        and all(stamp is not None for _, stamp in abs_arg_stamps)
        and (
            pixi_env is None
            or (
                install_stamp is not None
                and len(install_stamp) >= 5
                and install_stamp[4] is not None
            )
        )
    )
    cached = tool_versions.get(key)
    if cached is not None and cached[0] == fingerprint:
        version = cached[1]
    elif (
        can_persist
        and (persisted := _load_persistent_version(key, fingerprint)) is not None
    ):
        tool_versions[key] = fingerprint, persisted
        version = persisted
    else:
        version = _probe_version(tool, full_cmd, checked)
        if version.startswith("Error:"):
            return version
        tool_versions[key] = fingerprint, version
        if can_persist:
            _store_persistent_version(key, fingerprint, version)
    return version if full_banner else version.partition("\n")[0]


def _probe_version(tool: str, full_cmd: list[str], executable: str | None) -> str:
    if tool != "haplogrep3":
        return _probe_version_in(tool, full_cmd, None, executable)
    from wgsextract_cli.core.haplogrep_config import write_config

    # Without a configuration in its working directory, Haplogrep 3 loads the
    # one beside its jar and downloads that file's trees into the install.
    with tempfile.TemporaryDirectory(prefix="wgse_haplogrep3_") as home:
        write_config(None, Path(home))
        return _probe_version_in(tool, full_cmd, home, executable)


def _probe_version_in(
    tool: str, full_cmd: list[str], cwd: str | None, executable: str | None
) -> str:
    try:
        # 1. Try --version first (standard)
        version_arg = VERSION_ARGS.get(tool, "--version")
        res = _run_probe(tool, full_cmd + [version_arg], cwd, executable)
        if res.returncode and (block := blocked_child(res.stderr)):
            return f"Error: {block}"
        if crashed := crash_description(res.returncode):
            return f"Error: {tool} {crashed}"
        output = _version_output(res.stdout, res.stderr)
        if failure := _launch_failure(tool, res.returncode, output):
            return failure

        if res.returncode == 0 and output and not output.startswith("[main]"):
            return _version_banner(tool, output)

        # 2. Fallback for tools that use bare command or --help
        res = _run_probe(tool, full_cmd, cwd, executable)
        if res.returncode and (block := blocked_child(res.stderr)):
            return f"Error: {block}"
        if crashed := crash_description(res.returncode):
            return f"Error: {tool} {crashed}"
        output = _version_output(res.stdout, res.stderr)

        # Check for dyld/library errors
        failure_keywords = [
            "Library not loaded",
            "not found",
            "illegal instruction",
            "segmentation fault",
            "bad interpreter",
        ]
        lowered = output.lower()
        failures = [kw for kw in failure_keywords if kw.lower() in lowered]
        # "not found" alone is excused in help text, or when it isn't about the tool.
        excused = failures == ["not found"] and (
            tool.lower() not in lowered or _USAGE_RE.search(output)
        )
        if failures and not excused:
            return f"Error: {output.splitlines()[0]}"

        return _version_banner(tool, output)
    except _SlowToStart as e:
        return f"Error: {e}"
    except OSError as e:
        # Darwin's EBADARCH: the kernel can't launch this Mach-O architecture.
        if (
            tool.startswith("GLIMPSE2_")
            and sys.platform == "darwin"
            and e.errno == getattr(errno, "EBADARCH", 86)
        ):
            return (
                f"Error: {tool} has an incompatible CPU architecture. "
                "Use native GLIMPSE2 (pixi install --locked -e imputation) "
                "and remove the Intel binary from PATH, or use Rosetta for that binary."
            )
        return f"Error: {blocked_launch(full_cmd[0], e) or e}"
    except (subprocess.SubprocessError, RuntimeError, ValueError) as e:
        return f"Error: {str(e)}"


def verify_dependencies(
    tool_list: list[str], optional_list: list[str] | None = None
) -> None:
    """
    Checks if all required tools or JAR files are available.
    Exits gracefully if a tool is missing or version is too old.
    """
    for tool in tool_list:
        if reason := unsupported_windows_arm64_tool(tool):
            raise WGSExtractError(reason)
    if optional_list is None:
        optional_list = OPTIONAL_TOOLS

    for tool in tool_list:
        require_native_tool(tool)
    missing = check_dependencies(tool_list)

    if missing:
        is_optional = all(tool in optional_list for tool in missing)
        if is_optional:
            logging.error("Required optional tool(s) missing for this feature:")
        else:
            logging.error("Missing required core tools or JAR files.")
        for t in missing:
            logging.error(f" - {t}")

        if is_optional:
            message = f"Missing required optional tool(s): {', '.join(missing)}"
            commands = sorted(
                {command for tool in missing if (command := pixi_install_command(tool))}
            )
            if commands:
                message += ". Run: " + "; ".join(commands)
            hints = [INSTALL_HINTS[tool] for tool in missing if tool in INSTALL_HINTS]
            if hints:
                message += ". " + " ".join(hints)
            if sys.platform == "win32" and "gatk" in missing:
                repair = (
                    "Re-run install_windows.bat or run "
                    "'pixi install --locked -e gatk' to restore GATK 4.6.2.0 "
                    "and its native GKL sidecar."
                )
                logging.info(repair)
                message += f". {repair}"
            else:
                logging.info(
                    "Please install the missing tools using your system package manager "
                    "(e.g., brew, apt, conda) or follow the project installation guide."
                )
            raise MissingDependencyError(message)
        logging.error(
            "Please ensure all mandatory tools are installed and in your PATH."
        )
        raise MissingDependencyError(
            f"Missing required core tool(s): {', '.join(missing)}"
        )

    # Check that GLIMPSE2 launches on ARM64: PATH can still contain an Intel
    # copy even though the supported Pixi environment now installs native tools.
    for tool in tool_list:
        minimum = MINIMUM_VERSIONS.get(tool)
        if minimum or (tool.startswith("GLIMPSE2_") and is_arm64_docker_host()):
            version_str = get_tool_version(tool)
            if not version_str:
                continue
            if version_str.startswith("Error:"):
                # Found but unable to run (a crash, a missing library): as
                # good as missing, as `tools check` reports it.
                problem = version_str.removeprefix("Error: ")
                if SLOW_TO_START in problem:
                    logging.error(f"{tool} at {get_tool_path(tool)} {SLOW_TO_START}.")
                    raise MissingDependencyError(problem)
                logging.error(f"{tool} at {get_tool_path(tool)} does not run.")
                raise MissingDependencyError(f"{tool} does not run: {problem}")

            if minimum and (too_old_message := too_old(tool, version_str)):
                logging.error(
                    f"This tool requires {tool} version "
                    f"{'.'.join(map(str, minimum))} or newer."
                )
                logging.info(f"Your current path for {tool} is: {get_tool_path(tool)}")
                logging.info("Please update your conda environment or system path.")
                raise MissingDependencyError(too_old_message)


def too_old(tool: str, version_str: str | None) -> str | None:
    """Why ``tool`` at ``version_str`` (its version probe's output, such as
    "bcftools 1.12" or "Version: 0.1.19") is older than ``MINIMUM_VERSIONS``
    allows; None when it isn't, or can't be told."""
    minimum = MINIMUM_VERSIONS.get(tool)
    match = re.search(r"(\d+)\.(\d+)", version_str or "")
    if minimum and match and (int(match.group(1)), int(match.group(2))) < minimum:
        return f"{tool} version {version_str} is too old."
    return None


def bcftools_sort_threads(args: list[str]) -> list[str]:
    """``args`` (``--threads N``) if the installed ``bcftools sort`` takes them,
    otherwise none. Versions before 1.25 reject the option; it only affects
    speed, so an unreadable version goes without it too."""
    if bcftools_at_least(1, 25):
        return args
    return []


def _missing_tool_hint(tool: str) -> str | None:
    unsupported = unsupported_windows_arm64_tool(tool) or tool_unsupported_reason(
        tool, None
    )
    if unsupported:
        return f"Error: {unsupported}"
    command = pixi_install_command(tool)
    if command:
        return " ".join(filter(None, [f"Run: {command}", PIXI_SETUP_HINTS.get(tool)]))
    return INSTALL_HINTS.get(tool)


def _probe_workers(tool_count: int) -> int:
    return max(1, min(8, os.cpu_count() or 4, tool_count))


def _submission_order(tools: list[str]) -> list[int]:
    """Start locally installed tools alongside one Pixi-resolved tool so slow
    binary/JVM version probes overlap with the one-time Pixi metadata load
    instead of queuing behind ``_metadata_lock``."""
    local: list[int] = []
    other: list[int] = []
    for index, tool in enumerate(tools):
        if _which_tool(tool):
            local.append(index)
        else:
            other.append(index)
    if not local or not other:
        return list(range(len(tools)))
    return [other[0], *local, *other[1:]]


def _dependency_row(tool: str) -> dict[str, Any]:
    try:
        path = get_tool_path(tool, fresh=True)
        version: str | None
        if path:
            unsupported = unsupported_windows_arm64_tool(
                tool
            ) or tool_unsupported_reason(tool, path)
            version = (
                f"Error: {unsupported}" if unsupported else _tool_version_at(tool, path)
            )
        else:
            version = _missing_tool_hint(tool)
    except subprocess.TimeoutExpired as exc:
        path = None
        version = f"Error: {tool} probe timed out after {exc.timeout} seconds"
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        path = None
        version = f"Error: {exc}"
    present_path = None if version and version.startswith("Error:") else path
    return {
        "name": tool,
        "path": present_path,
        "runtime": get_tool_runtime(present_path),
        "version": version,
        "alt_env": _pixi_alt_env(tool, present_path),
    }


def check_all_dependencies(
    mandatory: list[str] | None = None,
    optional: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Performs a simple dependency check and returns results."""
    if mandatory is None:
        mandatory = required_dependency_tools()
    if optional is None:
        optional = optional_dependency_tools()

    results: dict[str, list[dict[str, Any]]] = {"mandatory": [], "optional": []}

    # WGSExtract CLI itself (always installed when this command runs)
    from wgsextract_cli import __version__

    exe_name = "wgsextract.exe" if sys.platform == "win32" else "wgsextract"
    py_dir = Path(sys.executable).parent
    cli_candidates = (
        (py_dir / "Scripts" / exe_name, py_dir / exe_name)
        if sys.platform == "win32"
        else (py_dir / exe_name,)
    )
    cli_path = next(
        (str(candidate) for candidate in cli_candidates if candidate.is_file()),
        None,
    ) or (shutil.which("wgsextract") or sys.executable)
    results["mandatory"].append(
        {
            "name": "WGSExtract-cli",
            "path": cli_path,
            "runtime": get_tool_runtime(cli_path),
            "version": f"wgsextract {__version__}",
        }
    )

    # Python Version Check
    py_version = (
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    results["mandatory"].append(
        {
            "name": "Python Runtime",
            "path": sys.executable,
            "runtime": get_tool_runtime(sys.executable),
            "version": f"Python {py_version} (Required >= 3.13)",
        }
    )

    required = [tool for tool in mandatory if tool != "python3"]
    tools = [*required, *optional]
    total = len(tools)
    groups = ["mandatory"] * len(required) + ["optional"] * len(optional)
    last_reported = 0
    last_report_time = 0.0

    def _emit_progress(checked: int, group: str, *, force: bool = False) -> None:
        nonlocal last_reported, last_report_time
        now = time.monotonic()
        if not force and checked - last_reported < 4 and now - last_report_time < 0.08:
            return
        last_reported = checked
        last_report_time = now
        report_progress(
            "probe",
            f"Checking {group} tools ({checked}/{total})",
            fraction=checked / total,
            step=group,
        )

    if total == 0:
        rows: list[dict[str, Any]] = []
    elif total == 1:
        rows = [_dependency_row(tools[0])]
        _emit_progress(1, groups[0], force=True)
    else:
        ordered: list[dict[str, Any] | None] = [None] * total
        submit_order = _submission_order(tools)
        with ContextThreadPoolExecutor(max_workers=_probe_workers(total)) as executor:
            futures = {
                executor.submit(_dependency_row, tools[idx]): idx
                for idx in submit_order
            }
            checked = 0
            try:
                for future in as_completed(futures):
                    idx = futures[future]
                    ordered[idx] = future.result()
                    checked += 1
                    _emit_progress(
                        checked,
                        groups[idx],
                        force=(checked == 1 or checked == total),
                    )
            except BaseException:
                for pending in futures:
                    pending.cancel()
                raise
        rows = [row for row in ordered if row is not None]
    results["mandatory"].extend(rows[: len(required)])
    results["optional"].extend(rows[len(required) :])

    return results


def log_dependency_info(tool_list: list[str]) -> None:
    """Logs the path and version for a list of tools for diagnostic purposes."""
    if not logging.getLogger().isEnabledFor(logging.DEBUG):
        return
    for tool in tool_list:
        path = get_tool_path(tool)
        if path:
            version = (
                reported_tool_version(get_tool_version(tool)) or "version not reported"
            )
            logging.debug(f"Dependency: {tool} -> {path} ({version})")
        else:
            logging.debug(f"Dependency: {tool} -> NOT FOUND")
