import platform
import re
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from wgsextract_cli.core import _managed_binary_paths, runtime
from wgsextract_cli.core._context_state import active_settings
from wgsextract_cli.core._managed_jar_dir import _managed_jar_dir_impl
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.pixi_tools import (
    _host_pixi_tool_command,
    _join_command,
    clear_pixi_caches,
    is_pixi_tool_command,
    is_pixi_tool_path,
    pixi_env_prefix,
    pixi_env_tool,
)
from wgsextract_cli.core.runtime_discovery import find_runtime
from wgsextract_cli.core.tool_catalog import (
    ENV_ONLY_TOOLS,
    MANDATORY_TOOLS,
    OPTIONAL_TOOLS,
    PIXI_TOOL_ENVS,
    _tool_executable_names,
    optional_dependency_tools,
    required_dependency_tools,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts

__all__ = [
    "MANDATORY_TOOLS",
    "OPTIONAL_TOOLS",
    "PIXI_TOOL_ENVS",
    "is_pixi_tool_command",
    "is_pixi_tool_path",
    "optional_dependency_tools",
    "pixi_env_prefix",
    "pixi_env_tool",
    "required_dependency_tools",
]


def get_tool_runtime(path: str | None) -> str:
    """Return where a resolved dependency comes from: pixi, native or missing."""
    if path is None:
        return "missing"
    if is_pixi_tool_path(path) or is_pixi_tool_command(path):
        return "pixi"
    return "native"


def get_jar_dir() -> str:
    """Returns the directory where JAR tools are expected to live."""
    configured = active_settings().get("jar_directory")
    if configured and isinstance(configured, str):
        expanded_path = expand_path(configured)
        if Path(expanded_path).is_dir():
            return expanded_path

    return str(runtime.shared_data_root() / "jartools")


def _which_tool(tool: str) -> str | None:
    for executable_name in _tool_executable_names(tool):
        path = shutil.which(executable_name)
        if path:
            return path
    return None


@lru_cache(maxsize=256)
def _cached_path_tool(tool: str) -> str | None:
    return _which_tool(tool)


def get_tool_path(tool: str, *, fresh: bool = False) -> str | None:
    """Return how to invoke a tool (path or wrapper command), or None if missing.

    A tool on PATH (inside `pixi run`, the default environment's bin, or
    Library\\bin on Windows) comes first, then the tool's own Pixi environment.
    Host lookups (which may spawn ``pixi run`` probes) are cached per
    process. Configured and managed paths are resolved in the caller's
    settings. ``clear_tool_caches`` drops host lookups on config reload.
    Reports pass ``fresh=True`` to pick up external environment changes.
    """
    if tool.startswith("wgse-") and sys.platform == "darwin":
        from wgsextract_cli.core._mac_aligner_paths import MAC_PACKAGES, build_path

        if tool in MAC_PACKAGES:
            return build_path(tool, prefix=sys.prefix, machine=platform.machine())
    if tool == "java17":
        return _java17_path(fresh=fresh)
    if tool == "granite":
        configured = _configured_file("granite_executable")
        if configured:
            return configured
    if tool == "rgatk":
        configured = _configured_file("rgatk_executable")
        if configured:
            return configured
    if tool == "discvrseq":
        return _path_tool(tool, fresh=fresh) or _discvrseq_command(fresh=fresh)
    return _host_or_managed_tool(tool, fresh=fresh)


def _path_tool(tool: str, *, fresh: bool) -> str | None:
    # Runtime probes have their own bounded cache. Do not freeze a missing
    # tool or a timeout fallback for the rest of this process.
    if tool in {"python", "python3"}:
        return find_runtime(tool, "python" if tool == "python3" else "python3")
    if tool in {"powershell", "powershell.exe", "pwsh"}:
        return find_runtime(tool, "pwsh", "powershell.exe")
    return _which_tool(tool) if fresh else _cached_path_tool(tool)


def _host_or_managed_tool(tool: str, *, fresh: bool) -> str | None:
    if tool not in ENV_ONLY_TOOLS and tool != "multiqc":
        local = _path_tool(tool, fresh=fresh) or managed_executable(tool)
        if local:
            return local
    return _resolve_host_fallback(tool, fresh=fresh)


# Successful version probes, by command, with the files probed (get_tool_version).
tool_versions: dict[tuple[str, ...], tuple[tuple[object, ...], str]] = {}


def clear_tool_caches() -> None:
    _cached_path_tool.cache_clear()
    _cached_host_fallback.cache_clear()
    tool_versions.clear()
    clear_pixi_caches()
    if (mimalloc_mod := sys.modules.get(f"{__package__}.mimalloc")) is not None:
        clear_allocator = getattr(mimalloc_mod, "clear_allocator_caches", None)
        if callable(clear_allocator):
            clear_allocator()
    if (remote_mod := sys.modules.get(f"{__package__}.remote_input")) is not None:
        clear_remote = getattr(remote_mod, "clear_remote_input_cache", None)
        if callable(clear_remote):
            clear_remote()


managed_jar_dir = _managed_jar_dir_impl


def managed_executable(tool: str) -> str | None:
    """``tool`` as ``tools install`` unpacked it from its official release."""
    catalog_mod = sys.modules.get(f"{__package__}.managed_binary_catalog")
    if catalog_mod is not None:
        catalog_fn = getattr(catalog_mod, "managed_executable", None)
        catalog_map = getattr(catalog_mod, "MANAGED_BINARIES", None)
        if callable(catalog_fn) and isinstance(catalog_map, dict):
            if tool not in catalog_map:
                return None
            resolved = catalog_fn(tool)
            return resolved if isinstance(resolved, str) else None
    if not _managed_binary_paths.is_managed_binary_tool(tool):
        return None
    return _managed_binary_paths.managed_executable_in(tool, managed_jar_dir())


def _configured_file(key: str) -> str | None:
    configured = active_settings().get(key)
    if isinstance(configured, str) and configured.strip():
        resolved = Path(expand_path(configured.strip()))
        if resolved.is_file():
            return str(resolved.resolve())
    return None


def find_discvrseq_jar(explicit: str | None = None) -> str | None:
    """Locate DISCVRseq.jar from explicit path, config discvrseq_jar, or jartools folders."""
    if explicit and explicit.strip():
        resolved = Path(expand_path(explicit.strip()))
        return str(resolved) if resolved.is_file() else None
    configured = _configured_file("discvrseq_jar")
    if configured:
        return configured
    search_dirs: list[Path] = []
    for folder in (
        managed_jar_dir(),
        Path(get_jar_dir()),
        runtime.app_data_root() / "jartools",
    ):
        if folder not in search_dirs:
            search_dirs.append(folder)
    for folder in search_dirs:
        if not folder.is_dir():
            continue
        for entry in sorted(folder.iterdir()):
            if (
                entry.is_file()
                and entry.name.lower().startswith("discvrseq")
                and entry.name.lower().endswith(".jar")
            ):
                return str(entry)
    return None


def _discvrseq_command(*, fresh: bool) -> str | None:
    jar = find_discvrseq_jar()
    if not jar:
        return None
    java = _java17_path(fresh=fresh) or _host_or_managed_tool("java", fresh=fresh)
    if not java:
        return None
    return _join_command([*_tool_command_parts(java), "-jar", jar])


_JAVA17_RE = re.compile(r'(?:version\s+"|openjdk\s+)17(?:\.|\b)', re.IGNORECASE)


def _java17_path(*, fresh: bool) -> str | None:
    return _configured_file("java17_executable") or _resolve_host_fallback(
        "java17", fresh=fresh
    )


def _is_java17(java_path: str) -> bool:
    from wgsextract_cli.core.operation_signals import checkpoint
    from wgsextract_cli.core.process_registry import run_captured_pipes

    try:
        # A cancelled lookup must not cache Java 17 as absent.
        res = run_captured_pipes(
            [java_path, "-version"],
            timeout=10,
            checkpoint=checkpoint,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    combined = f"{res.stdout}\n{res.stderr}"
    return bool(_JAVA17_RE.search(combined))


def _resolve_host_fallback(tool: str, *, fresh: bool) -> str | None:
    return _host_fallback(tool) if fresh else _cached_host_fallback(tool)


@lru_cache(maxsize=256)
def _cached_host_fallback(tool: str) -> str | None:
    return _host_fallback(tool)


def _host_fallback(tool: str) -> str | None:
    if tool == "java17":
        pixi_java17 = _host_pixi_tool_command("java17")
        if pixi_java17:
            return pixi_java17
        on_path = _which_tool("java")
        if on_path and _is_java17(on_path):
            return on_path
        return None
    if tool == "multiqc":
        return _host_pixi_tool_command("multiqc") or _which_tool("multiqc")
    return _host_pixi_tool_command(tool)


def check_dependencies(tool_list: list[str], jar_dir: str | None = None) -> list[str]:
    """
    Checks if all required tools or JAR files are available in the PATH or Pixi.
    Returns a list of missing tools.
    """
    missing = []
    if jar_dir is None:
        jar_dir = get_jar_dir()

    for tool in tool_list:
        if tool.endswith(".jar"):
            if not Path(jar_dir, tool).exists():
                missing.append(f"{tool} (in {jar_dir})")
        else:
            if get_tool_path(tool) is None:
                missing.append(tool)
    return missing
