"""Running tools from the app's Pixi environments."""

import contextlib
import contextvars
import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core import pixi_lock, runtime
from wgsextract_cli.core.paths import absolute_path, expand_path, java_local_path
from wgsextract_cli.core.pixi_lock import (
    FileStamp,
    cached_locked_packages,
    coalesced_package_query,
    file_stamp,
    hold_metadata_lock,
)
from wgsextract_cli.core.process_registry import run_captured
from wgsextract_cli.core.tool_catalog import (
    ENV_ONLY_TOOLS,
    JAVA_JAR,
    PIXI_ENVS_WITHOUT_PYTHON,
    PIXI_TOOL_ENVS,
    PIXI_TOOL_PACKAGES,
    WINDOWS_PIXI_SCRIPT_LAUNCHERS,
    _tool_executable_names,
)
from wgsextract_cli.core.tool_commands import (
    windows_gatk_java_options as windows_gatk_java_options,
)


def is_pixi_tool_command(path: str) -> bool:
    """Return whether a resolved command is explicitly launched through Pixi."""
    try:
        command = shlex.split(expand_path(path), posix=not runtime.is_windows_host())
    except ValueError:
        return False
    if not command:
        return False
    # Non-POSIX splitting keeps the quotes around a path with spaces
    # ("D:\WGSE App\.pixi\bin\pixi.exe").
    executable = Path(command[0].strip('"')).name.lower()
    # Windows package managers may install pixi as a .cmd or .bat shim.
    pixi_names = {"pixi", "pixi.exe", "pixi.cmd", "pixi.bat"}
    return executable in pixi_names and "run" in command[1:]


class PixiPrefixInfo(NamedTuple):
    name: str
    prefix: Path
    lock_hash: str | None


def _env_bin_dirs(prefix: Path, windows: bool) -> tuple[Path, ...]:
    if windows:
        return (
            prefix,
            prefix / "Library" / "mingw-w64" / "bin",
            prefix / "Library" / "usr" / "bin",
            prefix / "Library" / "bin",
            prefix / "Scripts",
            prefix / "bin",
        )
    return (prefix / "bin",)


def current_pixi_prefix_info() -> PixiPrefixInfo | None:
    """Metadata from ``sys.prefix/conda-meta/pixi`` when running a Pixi Python."""
    prefix = Path(sys.prefix)
    marker = prefix / "conda-meta" / "pixi"
    try:
        if not marker.is_file():
            return None
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("environment_name")
    if not isinstance(name, str) or not name.strip():
        return None
    lock_hash = data.get("environment_lock_file_hash")
    return PixiPrefixInfo(
        name=name.strip(),
        prefix=prefix,
        lock_hash=lock_hash
        if isinstance(lock_hash, str) and lock_hash.strip()
        else None,
    )


def pixi_subprocess_env(
    command: Sequence[str], inherited: Mapping[str, str]
) -> dict[str, str] | None:
    """Return an updated child env when launching directly into an unactivated
    Pixi ``sys.prefix``, or ``None`` if ``inherited`` already has what it needs.

    Preserves all caller-supplied environment overrides and leaves commands
    outside ``sys.prefix`` untouched.
    """
    if not command:
        return None
    prefix_info = current_pixi_prefix_info()
    if prefix_info is None:
        return None
    executable = str(command[0])
    if not Path(executable).is_absolute() or not _is_relative_to(
        executable, str(prefix_info.prefix)
    ):
        return None
    exe_name = Path(executable).name.lower()
    if exe_name in {"pixi", "pixi.exe", "pixi.cmd", "pixi.bat"}:
        return None

    windows = runtime.is_windows_host()
    bin_dirs = [
        str(d) for d in _env_bin_dirs(prefix_info.prefix, windows) if d.is_dir()
    ]
    path_key = (
        next((k for k in inherited if k.upper() == "PATH"), "PATH")
        if windows
        else "PATH"
    )
    current_path = inherited.get(path_key, "")
    path_entries = current_path.split(os.pathsep) if current_path else []
    missing_bins = [d for d in bin_dirs if d not in path_entries]
    needs_conda_prefix = not inherited.get("CONDA_PREFIX")

    jvm_candidates = (
        (
            prefix_info.prefix / "Library" / "lib" / "jvm",
            prefix_info.prefix / "lib" / "jvm",
        )
        if windows
        else (prefix_info.prefix / "lib" / "jvm",)
    )
    jvm_dir = next((p for p in jvm_candidates if p.is_dir()), None)
    needs_java_home = jvm_dir is not None and not inherited.get("JAVA_HOME")
    server_lib = (jvm_dir / "lib" / "server") if jvm_dir is not None else None
    needs_java_ld = (
        server_lib is not None
        and server_lib.is_dir()
        and not inherited.get("JAVA_LD_LIBRARY_PATH")
    )

    if not (missing_bins or needs_conda_prefix or needs_java_home or needs_java_ld):
        return None

    child = dict(inherited)
    if missing_bins:
        child[path_key] = os.pathsep.join([*missing_bins, *path_entries])
    if needs_conda_prefix:
        child["CONDA_PREFIX"] = str(prefix_info.prefix)
    if needs_java_home and jvm_dir is not None:
        child["JAVA_HOME"] = str(jvm_dir)
    if needs_java_ld and server_lib is not None:
        child["JAVA_LD_LIBRARY_PATH"] = str(server_lib)
    return child


def is_pixi_tool_path(path: str) -> bool:
    """Return whether a resolved executable lives inside the active Pixi env."""
    expanded_path = str(absolute_path(expand_path(path)))
    pixi_prefix = os.environ.get("PIXI_PREFIX")
    if pixi_prefix and _is_relative_to(expanded_path, pixi_prefix):
        return True
    conda_prefix = os.environ.get("CONDA_PREFIX")
    if (
        conda_prefix
        and _is_pixi_environment_active()
        and _is_relative_to(expanded_path, conda_prefix)
    ):
        return True
    prefix_info = current_pixi_prefix_info()
    return bool(
        prefix_info is not None
        and _is_relative_to(expanded_path, str(prefix_info.prefix))
    )


def _is_pixi_environment_active() -> bool:
    pixi_env_vars = (
        "PIXI_EXE",
        "PIXI_IN_SHELL",
        "PIXI_PROJECT_MANIFEST",
        "PIXI_PROJECT_NAME",
        "PIXI_PROJECT_ROOT",
        "PIXI_PROJECT_VERSION",
    )
    return any(os.environ.get(env_var) for env_var in pixi_env_vars)


def _is_relative_to(path: str, parent: str) -> bool:
    # resolve() can fail on broken Windows paths or symlink loops.
    try:
        return Path(path).resolve().is_relative_to(Path(parent).resolve())
    except (OSError, RuntimeError):
        return False


def _resolve_pixi_command() -> str | None:
    # The pixi running this process (it exports PIXI_EXE into its environments),
    # then the install's own embedded pixi, before anything on PATH: a system or
    # Homebrew pixi may be a different version with different global config.
    candidates = [os.environ.get("PIXI_EXE")]
    root = runtime.source_checkout_root()
    # Only an install.sh install has its own pixi beside app/ (marked by its
    # manifest); next to a plain checkout that path is the user's ~/.pixi.
    if root is not None and (root.parent / "install-manifest.json").is_file():
        exe = "pixi.exe" if runtime.is_windows_host() else "pixi"
        candidates.append(str(root.parent / ".pixi" / "bin" / exe))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate

    pixi_cmd = shutil.which("pixi")
    if pixi_cmd:
        return pixi_cmd

    for path in [
        "/opt/homebrew/bin/pixi",
        "/usr/local/bin/pixi",
        *_pixi_home_executables(),
    ]:
        expanded = expand_path(path)
        if Path(expanded).exists():
            return expanded
    return None


def _pixi_home_executables() -> list[str]:
    """Pixi in its home folder: PIXI_HOME, Pixi's own setting for where it is
    installed (for example D:\\Tools\\pixi), then ~/.pixi."""
    homes = [home for home in (os.environ.get("PIXI_HOME"), "~/.pixi") if home]
    return [
        str(Path(home, "bin", name)) for home in homes for name in ("pixi", "pixi.exe")
    ]


def _pixi_manifest_args() -> list[str]:
    """Point pixi at this app's manifest; the CLI may run from any directory."""
    root = runtime.source_checkout_root()
    if root and (root / "pixi.toml").is_file():
        return ["--manifest-path", str(root / "pixi.toml")]
    return []


# A cold first start on Windows can stall a process for about a minute, so a
# query that times out is retried once with a longer limit, as tool version
# probes are, rather than read as a missing package or environment.
PIXI_QUERY_TIMEOUTS = (60, 180)


def _pixi_query(
    command: list[str], cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a quick pixi query, retrying once on a timeout."""
    from wgsextract_cli.core.operation_signals import checkpoint

    for timeout in PIXI_QUERY_TIMEOUTS[:-1]:
        try:
            return run_captured(
                command,
                timeout=timeout,
                cwd=cwd,
                checkpoint=checkpoint,
            )
        except subprocess.TimeoutExpired:
            pass
    return run_captured(
        command,
        timeout=PIXI_QUERY_TIMEOUTS[-1],
        cwd=cwd,
        checkpoint=checkpoint,
    )


class _Workspace(NamedTuple):
    pixi: str
    manifest: Path | None
    cwd: str | None
    files: tuple[tuple[Path, FileStamp | None], ...]
    overrides: tuple[tuple[str, str], ...]

    def manifest_args(self) -> list[str]:
        return ["--manifest-path", str(self.manifest)] if self.manifest else []


def _pixi_config_paths() -> list[Path]:
    if config := os.environ.get("PIXI_CONFIG_FILE"):
        return [Path(config).absolute()]
    from platformdirs import user_config_path

    home = Path.home()
    files = [
        home / ".pixi" / "config.toml",
        user_config_path("pixi", appauthor=False, roaming=True) / "config.toml",
    ]
    if home_override := os.environ.get("PIXI_HOME"):
        files.append(Path(home_override).absolute() / "config.toml")
    if runtime.is_windows_host():
        files.append(
            Path(os.environ.get("PROGRAMDATA", "C:/ProgramData"), "pixi/config.toml")
        )
    else:
        files.append(Path("/etc/pixi/config.toml"))
        if sys.platform == "linux":
            files.append(home / ".config" / "pixi" / "config.toml")
        if xdg_config := os.environ.get("XDG_CONFIG_HOME"):
            files.append(Path(xdg_config).absolute() / "pixi" / "config.toml")
    return files


def _workspace(pixi_cmd: str, manifest: Path | None) -> _Workspace:
    pixi_cmd = shutil.which(pixi_cmd) or pixi_cmd
    if os.path.dirname(pixi_cmd):
        pixi_cmd = os.path.abspath(pixi_cmd)
    if manifest is not None:
        manifest = manifest.absolute()
    cwd = None
    files = [Path(pixi_cmd)]
    if manifest is not None:
        roots = [manifest.parent]
        files.append(manifest)
    else:
        cwd = Path.cwd()
        roots = [cwd, *cwd.parents]
        if inherited := os.environ.get("PIXI_PROJECT_MANIFEST"):
            inherited_manifest = Path(inherited).absolute()
            files.append(inherited_manifest)
            roots.append(inherited_manifest.parent)
    for root in roots:
        files.extend(
            root / name
            for name in (
                "pixi.toml",
                "pyproject.toml",
                "pixi.lock",
                ".pixi/config.toml",
            )
        )
    files.extend(_pixi_config_paths())
    overrides = sorted(
        (key, value)
        for key, value in os.environ.items()
        if key == "PIXI_NO_CONFIG" or key.startswith("CONDA_OVERRIDE_")
    )
    return _Workspace(
        pixi_cmd,
        manifest,
        str(cwd) if cwd is not None else None,
        tuple((path, file_stamp(path)) for path in dict.fromkeys(files)),
        tuple(overrides),
    )


class _Environment(NamedTuple):
    prefix: Path | None
    platform: str | None


_metadata_lock = threading.Lock()
_locked_query_batch: contextvars.ContextVar[
    tuple[threading.Lock, dict[tuple[_Workspace, str], frozenset[str] | None]] | None
] = contextvars.ContextVar("wgse_locked_query_batch", default=None)


@contextlib.contextmanager
def batch_locked_queries() -> Iterator[None]:
    """Memoize fallback ``pixi list`` queries (including unavailable answers)
    for the duration of one inventory report, without caching across calls."""
    if _locked_query_batch.get() is not None:
        yield
        return
    token = _locked_query_batch.set((threading.Lock(), {}))
    try:
        yield
    finally:
        _locked_query_batch.reset(token)


class _PixiQueryUnavailable(Exception):
    pass


@lru_cache(maxsize=16)
def _read_pixi_environments(workspace: _Workspace) -> dict[str, _Environment]:
    try:
        result = _pixi_query(
            [workspace.pixi, "info", "--json", *workspace.manifest_args()],
            cwd=workspace.cwd,
        )
        info = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise _PixiQueryUnavailable from error
    if not isinstance(info, dict) or not isinstance(
        info.get("environments_info"), list
    ):
        raise _PixiQueryUnavailable
    host = info.get("platform")
    result_by_name = {}
    for env in info["environments_info"]:
        if not isinstance(env, dict) or not isinstance(name := env.get("name"), str):
            continue
        prefix = env.get("prefix")
        # A nonstandard platform (e.g. linux-64-cuda) can depend on current
        # virtual packages, not just the previously installed platform.
        platform = None
        supported = env.get("platforms")
        if isinstance(host, str) and isinstance(supported, list):
            matching_host = [
                p for p in supported if isinstance(p, dict) and p.get("subdir") == host
            ]
            if (
                len(matching_host) == 1
                and matching_host[0].get("name") == host
                and not matching_host[0].get("virtual_packages")
            ):
                platform = host
        result_by_name[name] = _Environment(
            Path(prefix) if isinstance(prefix, str) and prefix else None,
            platform,
        )
    return result_by_name


def _pixi_environments(workspace: _Workspace) -> dict[str, _Environment]:
    # lru_cache alone doesn't prevent duplicate misses from probe workers.
    with hold_metadata_lock(_metadata_lock):
        try:
            return _read_pixi_environments(workspace)
        except _PixiQueryUnavailable:
            return {}


def _app_workspace(pixi_cmd: str) -> _Workspace:
    manifest = _pixi_manifest_args()
    return _workspace(pixi_cmd, Path(manifest[1]) if manifest else None)


_PIXI_RUN_VALUE_FLAGS = frozenset(
    {
        "-e",
        "--environment",
        "--manifest-path",
        "--working-directory",
        "--executable",
    }
)


def _pixi_run_command_start(command: list[str]) -> int | None:
    """Index of the wrapped executable inside a ``pixi run ...`` argv."""
    if not command or "run" not in command[:2]:
        return None
    index = command.index("run") + 1
    while index < len(command):
        token = command[index]
        if token == "--":
            index += 1
            break
        if token in _PIXI_RUN_VALUE_FLAGS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    return index if index < len(command) else None


def _pixi_run_workspace(command: list[str]) -> _Workspace:
    start = _pixi_run_command_start(command)
    end = start if start is not None else len(command)
    options = command[command.index("run") + 1 : end]
    manifest = None
    for index, option in enumerate(options):
        if option == "--manifest-path" and index + 1 < len(options):
            manifest = Path(options[index + 1])
            break
        if option.startswith("--manifest-path="):
            manifest = Path(option.partition("=")[2])
            break
    return _workspace(command[0], manifest)


def pixi_run_tool_stamp(
    command: list[str], prefix: Path
) -> tuple[str, FileStamp] | None:
    """Resolve and fingerprint the underlying executable of a ``pixi run`` command."""
    start = _pixi_run_command_start(command)
    if start is None:
        return None
    inner = command[start]
    candidate = Path(inner)
    if candidate.is_absolute():
        stamp = file_stamp(candidate)
        return (str(candidate), stamp) if stamp is not None else None
    env_bin = os.pathsep.join(
        str(d) for d in _env_bin_dirs(prefix, runtime.is_windows_host()) if d.is_dir()
    )
    if not env_bin:
        return None
    try:
        resolved = shutil.which(inner, path=env_bin)
    except TypeError:
        resolved = None
    if not resolved:
        return None
    stamp = file_stamp(Path(resolved))
    return (resolved, stamp) if stamp is not None else None


def pixi_run_install_stamp(command: list[str], env: str) -> tuple[object, ...] | None:
    """Fingerprint an installed environment, or None without a live marker."""
    workspace = _pixi_run_workspace(command)
    info = _pixi_environments(workspace).get(env)
    if info is None or info.prefix is None:
        return None
    prefix = info.prefix
    marker = prefix / "conda-meta" / "pixi"
    if not marker.is_file():
        return None
    return (
        workspace,
        prefix,
        file_stamp(prefix),
        file_stamp(marker),
        pixi_run_tool_stamp(command, prefix),
    )


def clear_pixi_caches() -> None:
    with _metadata_lock:
        _read_pixi_environments.cache_clear()
        pixi_lock.clear_lock_caches()
    _pixi_list_packages.cache_clear()


def _locked_package_available(pixi_cmd: str, env: str, tool: str) -> bool:
    """Whether the lockfile gives this platform's `env` the package providing `tool`.

    No downloads: the fallback runs `pixi list` from an empty directory when
    the manifest is known, so sizing the editable source doesn't walk `.pixi`.
    """
    packages = _locked_packages(pixi_cmd, env)
    return packages is not None and PIXI_TOOL_PACKAGES.get(tool, tool) in packages


def _locked_packages(pixi_cmd: str, env: str) -> frozenset[str] | None:
    """The package names the lockfile gives this platform's `env`, or None
    when Pixi can't say."""
    workspace = _app_workspace(pixi_cmd)
    if workspace.manifest:
        lockfile = workspace.manifest.with_name("pixi.lock")
        stamp = dict(workspace.files).get(lockfile)
        if stamp is not None:
            info = _pixi_environments(workspace).get(env)
            if info is not None and info.platform is not None:
                with hold_metadata_lock(_metadata_lock):
                    packages = cached_locked_packages(lockfile, stamp).get(
                        (env, info.platform)
                    )
                if packages:  # Empty entries still need Pixi's stale-lockfile check.
                    return packages
    batch = _locked_query_batch.get()
    if batch is not None:
        batch_lock, batch_cache = batch
        with batch_lock:
            if (workspace, env) in batch_cache:
                return batch_cache[(workspace, env)]
    try:
        result = coalesced_package_query(
            (workspace, env), lambda: _pixi_list_packages(workspace, env)
        )
    except _PixiQueryUnavailable:
        if batch is not None:
            batch_lock, batch_cache = batch
            with batch_lock:
                batch_cache[(workspace, env)] = None
        return None
    if batch is not None:
        batch_lock, batch_cache = batch
        with batch_lock:
            batch_cache[(workspace, env)] = result
    return result


@lru_cache(maxsize=128)
def _pixi_list_packages(workspace: _Workspace, env: str) -> frozenset[str]:
    command = [
        workspace.pixi,
        "list",
        *workspace.manifest_args(),
        "-e",
        env,
        "--no-install",
        "--json",
    ]

    def list_packages(cwd: str | None = None) -> object:
        # A frozen query also returns [] for an environment absent from a
        # stale lock. Only trust an empty result if Pixi validates the lock.
        for mode in ("--frozen", "--locked"):
            result = _pixi_query([*command, mode], cwd=cwd)
            entries = json.loads(result.stdout) if result.returncode == 0 else None
            if entries != []:
                return entries
        return []

    try:
        if workspace.manifest:
            with tempfile.TemporaryDirectory(prefix="wgse-pixi-") as empty:
                entries = list_packages(empty)
        else:
            entries = list_packages()
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise _PixiQueryUnavailable from error
    if not isinstance(entries, list):
        raise _PixiQueryUnavailable
    return frozenset(
        str(entry.get("name")) for entry in entries if isinstance(entry, dict)
    )


def _join_command(command: list[str]) -> str:
    if runtime.is_windows_host():
        return subprocess.list2cmdline(command)
    return shlex.join(command)


def _pixi_run_command(pixi_cmd: str, env: str, args: list[str]) -> str:
    return _join_command(
        [
            pixi_cmd,
            "run",
            "--no-install",
            "--frozen",
            *_pixi_manifest_args(),
            "-e",
            env,
            *args,
        ]
    )


def pixi_install_command(tool: str) -> str | None:
    """An explicit, checkout-independent repair command for a packaged tool."""
    env = PIXI_TOOL_ENVS.get(tool)
    if env is None:
        return None
    catalog_mod = sys.modules.get(f"{__package__}.managed_binary_catalog")
    catalog_binary = (
        getattr(catalog_mod, "managed_binary", None)
        if catalog_mod is not None
        else None
    )
    catalog_map = (
        getattr(catalog_mod, "MANAGED_BINARIES", None)
        if catalog_mod is not None
        else None
    )
    if callable(catalog_binary) and isinstance(catalog_map, dict):
        if catalog_binary(tool):
            return f"wgsextract tools install {tool}"
        if tool in catalog_map and runtime.is_windows_host():
            # A release replaces the Pixi build only where Pixi has none.
            return None
    else:
        from wgsextract_cli.core import _managed_binary_paths

        if _managed_binary_paths.has_managed_binary(tool):
            return f"wgsextract tools install {tool}"
        if (
            _managed_binary_paths.is_managed_binary_tool(tool)
            and runtime.is_windows_host()
        ):
            # A release replaces the Pixi build only where Pixi has none.
            return None
    pixi_cmd = _resolve_pixi_command()
    if pixi_cmd and not _locked_package_available(pixi_cmd, env, tool):
        return None
    return _join_command(
        [pixi_cmd or "pixi", "install", "--locked", *_pixi_manifest_args(), "-e", env]
    )


def pixi_environment_argv(action: str, env: str) -> list[str] | None:
    """Build Pixi argv for this installation's environment ``env``.

    ``run`` uses the existing locked environment without installing. Return
    None without Pixi or this installation's own manifest so Pixi cannot
    find a different project's environment from the current directory."""
    pixi_cmd = _resolve_pixi_command()
    manifest = _pixi_manifest_args()
    if not pixi_cmd or not manifest:
        return None
    options = ["--locked"] if action == "install" else []
    if action == "run":
        options = ["--no-install", "--frozen"]
    return [pixi_cmd, action, *options, *manifest, "-e", env]


def can_manage_environments() -> bool:
    """Whether ``tools install`` / ``tools remove`` can run here: a Pixi and
    this installation's own manifest (see ``pixi_environment_argv``)."""
    return bool(_resolve_pixi_command() and _pixi_manifest_args())


def locked_for_platform(tool: str) -> bool | None:
    """Whether the lockfile gives this platform the package providing
    ``tool`` in its Pixi environment; None when that can't be told (no Pixi,
    no environment, or Pixi failed to answer)."""
    env = PIXI_TOOL_ENVS.get(tool)
    pixi_cmd = _resolve_pixi_command()
    if env is None or not pixi_cmd:
        return None
    packages = _locked_packages(pixi_cmd, env)
    if packages is None:
        return None
    return PIXI_TOOL_PACKAGES.get(tool, tool) in packages


def _probe_environment(
    prefix: str, tool_names: list[str], windows: bool, allow_path: bool = False
) -> str | None:
    """How to run a tool from the Pixi environment at prefix, as "kind:value"
    (direct-name, gatk, jar or script), or None.

    Runs in this process or, for another environment, inside it: its source is
    sent to that environment's Python, so it imports what it needs itself.
    """
    import json
    import os
    import shutil
    import zipfile
    from pathlib import Path

    root = Path(prefix)
    if windows and "gatk" in tool_names:
        jars = sorted(root.glob("share/gatk4-*/gatk-package-4.6.2.0-local.jar"))
        sidecar = root / "Library/share/gkl/gkl-native-wgse.jar"
        java = root / "Library" / "bin" / "java.exe"
        if not jars or not sidecar.is_file() or not java.is_file():
            return None
        try:
            with zipfile.ZipFile(sidecar) as native:
                required = {
                    f"com/intel/gkl/native/{name}.dll"
                    for name in (
                        "gkl_utils",
                        "gkl_pairhmm",
                        "gkl_pairhmm_omp",
                        "gkl_smithwaterman",
                    )
                }
                if not required.issubset(native.namelist()):
                    return None
        except (OSError, zipfile.BadZipFile):
            return None
        # The upstream launcher uses -jar, which ignores an added classpath.
        # Preserve its packaged JVM options and default heap ergonomics.
        return "gatk:" + json.dumps(
            [
                str(java),
                "-Dstdout.encoding=UTF-8",
                "-Dstderr.encoding=UTF-8",
                "-Dsamjdk.use_async_io_read_samtools=false",
                "-Dsamjdk.use_async_io_write_samtools=true",
                "-Dsamjdk.use_async_io_write_tribble=false",
                "-Dsamjdk.compression_level=2",
                "-cp",
                f"{sidecar};{jars[-1]}",
                "org.broadinstitute.hellbender.Main",
            ]
        )

    # Java tools whose Bioconda launchers are Bash scripts, unusable on Windows
    # and opaque elsewhere: haplocheck's jar locates its sibling mutserve.jar.
    for tool in tool_names:
        if tool in ("haplogrep3", "haplocheck"):
            jar = root / "bin" / (tool + ".jar")
            if jar.exists():
                return "jar:" + str(jar.resolve())
        if tool == "java":
            for candidate in (
                root / "Library" / "bin" / "java.exe",
                root / "Library" / "lib" / "jvm" / "bin" / "java.exe",
                root / "lib" / "jvm" / "bin" / "java",
                root / "bin" / "java",
            ):
                if candidate.is_file():
                    return "binary:" + str(candidate.resolve())

    env_dirs = (
        [
            root,
            root / "Library" / "mingw-w64" / "bin",
            root / "Library" / "usr" / "bin",
            root / "Library" / "bin",
            root / "Scripts",
            root / "bin",
        ]
        if windows
        else [root / "bin"]
    )
    env_path = os.pathsep.join(str(d) for d in env_dirs if d.is_dir())

    def _which_in(name: str, search_path: str) -> str | None:
        if not search_path:
            return None
        try:
            return shutil.which(name, path=search_path)
        except TypeError:
            exts = (
                [""]
                + [
                    e
                    for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(
                        os.pathsep
                    )
                    if e
                ]
                if windows
                else [""]
            )
            for folder in search_path.split(os.pathsep):
                for ext in exts:
                    candidate = Path(folder) / (name + ext)
                    if candidate.is_file() and (
                        windows or os.access(candidate, os.X_OK)
                    ):
                        return str(candidate)
            return None

    for tool in tool_names:
        if _which_in(tool, env_path) or (allow_path and shutil.which(tool)):
            return "direct-name:" + tool

    for tool in tool_names:
        # noarch packages keep the real script beside its data, in share/<pkg>/
        # (GATK's jar) or opt/<pkg>/ (FastQC's), and link it into bin/; Windows
        # gets no usable link, so look there first.
        shared = sorted(
            p
            for d in ("share", "opt")
            for p in root.glob(d + "/*/" + tool)
            if p.is_file()
        )
        if windows and shared:
            return "script:" + str(shared[-1])
        script = root / "bin" / tool
        if script.exists() or script.is_symlink():
            return "script:" + str(script.resolve())
    return None


@lru_cache(maxsize=1)
def _probe_environment_script() -> str:
    return (
        inspect.getsource(_probe_environment)
        + "\nimport os, sys\n"
        + "env = os.environ.get('CONDA_PREFIX', sys.prefix)\n"
        + "found = os.path.isfile(os.path.join(env, 'conda-meta', 'pixi')) and "
        + "_probe_environment(env, sys.argv[1:], os.name == 'nt')\n"
        + "print(found or '')\n"
        + "raise SystemExit(0 if found else 1)\n"
    )


def _probe_environment_with_pixi(
    pixi_cmd: str, env: str, tool_names: list[str]
) -> subprocess.CompletedProcess[str] | None:
    """Run _probe_environment inside another Pixi environment."""
    from wgsextract_cli.core.windows_arm64 import (
        IMAGE_FILE_MACHINE_ARM64,
        windows_native_machine,
    )

    # Discovery must not start an unqualified environment's emulated Python.
    if windows_native_machine() == IMAGE_FILE_MACHINE_ARM64:
        return None
    # `pixi run --no-install` runs a missing environment's command with the
    # host's Python and PATH; only a finished install has conda-meta/pixi.
    script = _probe_environment_script()
    try:
        return _pixi_query(
            [
                pixi_cmd,
                "run",
                *_pixi_manifest_args(),
                # Never install or update an environment just to probe it.
                "--no-install",
                "--frozen",
                "-e",
                env,
                "python",
                "-c",
                script,
                *tool_names,
            ]
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _host_pixi_tool_command(tool: str) -> str | None:
    if tool not in PIXI_TOOL_ENVS:
        return None

    env = PIXI_TOOL_ENVS[tool]
    executable_names = _tool_executable_names(tool)
    # Look in the environment the CLI runs in first (`dev` has all of
    # `default`), and run from it directly: `pixi run` takes seconds on Windows
    # and adds wrapper overhead on every call outside an activated shell.
    # Interpreter aliases need their dedicated environment's Python packages.
    prefix_info = current_pixi_prefix_info()
    current = os.environ.get("PIXI_ENVIRONMENT_NAME") or (
        prefix_info.name if prefix_info is not None else None
    )
    found = (
        _probe_environment(
            sys.prefix,
            list(executable_names),
            runtime.is_windows_host(),
            allow_path=(current == env),
        )
        if current and (current == env or tool not in ENV_ONLY_TOOLS)
        else None
    )
    in_env = bool(found) or current == env
    pixi_cmd: str | None = None
    if not in_env:
        pixi_cmd = _resolve_pixi_command()
        if not pixi_cmd:
            return None
        if env in PIXI_ENVS_WITHOUT_PYTHON:
            prefix = pixi_env_prefix(env)
            if prefix and (prefix / "conda-meta" / "pixi").is_file():
                found = _probe_environment(
                    str(prefix), list(executable_names), runtime.is_windows_host()
                )
        else:
            info = _pixi_environments(_app_workspace(pixi_cmd)).get(env)
            if (
                info
                and info.prefix
                and not (info.prefix / "conda-meta" / "pixi").is_file()
            ):
                return None
            result = _probe_environment_with_pixi(pixi_cmd, env, list(executable_names))
            if result is None:
                return None
            lines = result.stdout.strip().splitlines()
            found = lines[-1] if result.returncode == 0 and lines else None

    def command(args: list[str]) -> str:
        if not in_env:
            assert pixi_cmd is not None
            return _pixi_run_command(pixi_cmd, env, args)
        if args[0] == "python":
            program: str | None = sys.executable
        else:
            env_bin = os.pathsep.join(
                str(d)
                for d in _env_bin_dirs(Path(sys.prefix), runtime.is_windows_host())
                if d.is_dir()
            )
            try:
                program = shutil.which(args[0], path=env_bin) if env_bin else None
            except TypeError:
                program = None
            program = program or shutil.which(args[0])
        return _join_command([program or args[0], *args[1:]])

    if not found:
        return None

    kind, separator, value = found.partition(":")
    if not separator or not value:
        return None

    if kind == "direct-name":
        return command([value])
    if kind == "binary":
        return _join_command([value])
    if kind == "gatk":
        return command(json.loads(value))
    if kind == "jar":
        return command([*JAVA_JAR, java_local_path(value)])
    if kind == "script" and tool in WINDOWS_PIXI_SCRIPT_LAUNCHERS:
        return command([*WINDOWS_PIXI_SCRIPT_LAUNCHERS[tool], value])
    if kind == "script" and not runtime.is_windows_host():
        return command([value])
    return None


def pixi_env_tool(tool: str) -> str | None:
    """How to run a tool from its Pixi environment only (not from PATH)."""
    return _host_pixi_tool_command(tool)


def pixi_env_prefix(env: str) -> Path | None:
    """An installed Pixi environment's prefix (for data its packages ship)."""
    pixi_cmd = _resolve_pixi_command()
    if not pixi_cmd:
        return None
    info = _pixi_environments(_app_workspace(pixi_cmd)).get(env)
    prefix = info.prefix if info is not None else None
    return prefix if prefix is not None and prefix.is_dir() else None
