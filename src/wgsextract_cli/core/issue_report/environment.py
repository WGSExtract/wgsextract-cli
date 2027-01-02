"""Collect installation, tool and settings diagnostics for issue reports."""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from types import ModuleType

from wgsextract_cli import __version__

from .redaction import OriginalValues, Redactor


def _gib(n: float) -> str:
    return f"{n / 1024**3:.1f} GiB"


def _cpu_model() -> str:
    try:
        if sys.platform.startswith("linux"):
            for line in (
                Path("/proc/cpuinfo")
                .read_text(encoding="utf-8", errors="replace")
                .splitlines()
            ):
                if line.lower().startswith(("model name", "hardware", "cpu model")):
                    return line.split(":", 1)[1].strip()
        elif sys.platform == "darwin":
            completed = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            if completed.stdout.strip():
                return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return platform.processor() or "unknown"


_HEX_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _read_git_sha_from_files(root: Path) -> str:
    """Read short commit SHA from ``.git`` metadata without invoking ``git``."""
    git_entry = root / ".git"
    try:
        if git_entry.is_file():
            pointer = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if not pointer.lower().startswith("gitdir:"):
                return ""
            raw_dir = pointer.split(":", 1)[1].strip()
            git_dir = Path(raw_dir)
            if not git_dir.is_absolute():
                git_dir = (root / git_dir).resolve()
        elif git_entry.is_dir():
            git_dir = git_entry
        else:
            return ""

        head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""

    if _HEX_SHA.fullmatch(head):
        return head[:9].lower()
    if not head.startswith("ref:"):
        return ""
    ref_name = head[4:].strip()
    if not ref_name or ".." in Path(ref_name).parts:
        return ""

    search_dirs = [git_dir]
    commondir_file = git_dir / "commondir"
    try:
        if commondir_file.is_file():
            raw_common = commondir_file.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
            if raw_common:
                common_dir = Path(raw_common)
                if not common_dir.is_absolute():
                    common_dir = (git_dir / common_dir).resolve()
                search_dirs.append(common_dir)
    except OSError:
        pass

    for candidate_dir in search_dirs:
        ref_file = candidate_dir / ref_name
        try:
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                if _HEX_SHA.fullmatch(sha):
                    return sha[:9].lower()
        except OSError:
            continue
        packed = candidate_dir / "packed-refs"
        try:
            if packed.is_file():
                for line in packed.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines():
                    if not line or line.startswith(("#", "^")):
                        continue
                    parts = line.split()
                    if (
                        len(parts) >= 2
                        and parts[1] == ref_name
                        and _HEX_SHA.fullmatch(parts[0])
                    ):
                        return parts[0][:9].lower()
        except OSError:
            continue
    return ""


def _git_short_sha(root: Path | None) -> str:
    """Return short git commit SHA for a source checkout or VCS dev build, if available."""
    if root is not None:
        try:
            completed = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            commit = completed.stdout.strip()
            if completed.returncode == 0 and _HEX_SHA.fullmatch(commit):
                return commit.lower()
        except (OSError, subprocess.SubprocessError):
            pass
        return _read_git_sha_from_files(root)

    try:
        raw_direct = importlib.metadata.distribution("wgsextract-cli").read_text(
            "direct_url.json"
        )
        if raw_direct:
            payload = json.loads(raw_direct)
            vcs_info = payload.get("vcs_info") if isinstance(payload, dict) else None
            commit_id = (
                vcs_info.get("commit_id") if isinstance(vcs_info, dict) else None
            )
            if isinstance(commit_id, str) and _HEX_SHA.fullmatch(commit_id):
                return commit_id[:9].lower()
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError, TypeError):
        pass
    return ""


def _install_type() -> str:
    from wgsextract_cli.core.runtime import source_checkout_root

    root = source_checkout_root()
    if root is not None:
        commit = _git_short_sha(root)
        return f"source checkout, git {commit}" if commit else "source checkout"
    prefix = Path(sys.prefix).parts
    if ".pixi" in prefix:
        kind = "Pixi environment (installer)"
    elif "conda" in sys.version.lower() or Path(sys.prefix, "conda-meta").is_dir():
        kind = "conda environment"
    else:
        kind = "Python package"
    commit = _git_short_sha(None)
    return f"{kind}, git {commit}" if commit else kind


def _os_text() -> str:
    return f"{os_name()}, {platform.machine()}"


def os_name() -> str:
    """The OS and its version: "Windows 11 (10.0.26300)", "macOS 15.4",
    "Linux 6.8.0, Ubuntu 24.04.2 LTS"."""
    system = platform.system()
    if system == "Darwin":
        text = f"macOS {platform.mac_ver()[0]}"
    elif system == "Windows":
        text = f"Windows {platform.release()} ({platform.version()})"
    else:
        text = f"{system} {platform.release()}"
        if "microsoft" in platform.release().lower():
            text += " (WSL)"
        try:
            for line in (
                Path("/etc/os-release").read_text(encoding="utf-8").splitlines()
            ):
                if line.startswith("PRETTY_NAME="):
                    text += f", {line.split('=', 1)[1].strip(chr(34))}"
        except OSError:
            pass
    return text


def host_details() -> dict[str, object]:
    """This computer for `tools list`: OS, CPU architecture, cores, memory, and
    free space where WGS Extract writes (one entry per disk). Empty if the
    system won't say: `tools list` must not fail over it."""
    import psutil

    try:
        return _host_details(psutil)
    except (OSError, RuntimeError, ValueError, psutil.Error):
        return {}


def _host_details(psutil: ModuleType) -> dict[str, object]:
    from wgsextract_cli.core.tool_catalog import host_architecture

    memory = psutil.virtual_memory()
    return {
        "os": os_name(),
        "architecture": host_architecture(),
        "cpu_threads": psutil.cpu_count() or os.cpu_count() or 0,
        "cpu_cores": psutil.cpu_count(logical=False),
        "memory_total": memory.total,
        "memory_available": memory.available,
        "disks": _disks(),
    }


def _disks() -> list[dict[str, object]]:
    import tempfile

    from wgsextract_cli.core.config import mygenomes_library, settings
    from wgsextract_cli.core.temp_directory import configured_temp_directory
    from wgsextract_cli.core.users_workspace import users_workspace

    places: dict[str, Path] = {"workspace": users_workspace()}
    for key, label in (
        ("reference_library", "reference library"),
        ("reference_genome_library", "reference genomes"),
        ("output_directory", "output folder"),
    ):
        if settings.get(key):
            places[label] = Path(str(settings[key])).expanduser()
    places["My Genomes"] = Path(mygenomes_library()).expanduser()
    places["temporary files"] = Path(
        configured_temp_directory() or tempfile.gettempdir()
    )
    used_for: dict[int, list[str]] = {}
    usages: dict[int, tuple[int, int]] = {}
    for label, target in places.items():
        while not target.exists() and target != target.parent:
            target = target.parent
        try:
            usage = shutil.disk_usage(target)
            device = target.stat().st_dev
        except OSError:
            continue
        used_for.setdefault(device, []).append(label)
        usages[device] = (usage.free, usage.total)
    return [
        {"used_for": labels, "free": usages[device][0], "total": usages[device][1]}
        for device, labels in used_for.items()
    ]


_FOLDER_SETTING_KEYS: tuple[str, ...] = (
    "output_directory",
    "temp_directory",
    "mygenomes_library",
    "reference_genome_library",
    "reference_library",
    "log_dir",
    "state_directory",
    "jar_directory",
    "vep_cache_directory",
    "pharmcat_directory",
    "dorado_models_directory",
    "acmg_sa_dir",
)
_OPAQUE_FOLDER_SETTING_KEYS: frozenset[str] = frozenset(
    (*_FOLDER_SETTING_KEYS, "working_copy_dir")
)


def _normalize_folder_key(target: Path) -> str:
    try:
        expanded = target.expanduser()
        if expanded.exists():
            return os.path.normcase(str(expanded.resolve()))
        return os.path.normcase(os.path.normpath(os.path.abspath(str(expanded))))
    except (RuntimeError, OSError):
        return f"unresolved:{os.path.normcase(os.path.normpath(str(target)))}"


def _folder_free_space(target: Path) -> str:
    try:
        probe = target.expanduser()
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        return f"{_gib(shutil.disk_usage(probe).free)} free"
    except (RuntimeError, OSError):
        return "free space unavailable"


def _configured_folder_lines(*, original: bool = False) -> list[str]:
    """List folder categories and free space. Keep paths opaque by default."""
    from wgsextract_cli.core.config import settings

    raw_entries: list[tuple[str, Path]] = [("current folder", Path.cwd())]
    for key in _FOLDER_SETTING_KEYS:
        val = settings.get(key)
        if isinstance(val, str) and val.strip():
            raw_entries.append((key, Path(val.strip())))

    storage_tbl = settings.get("storage")
    working_copy_dir: object = None
    if isinstance(storage_tbl, Mapping):
        working_copy_dir = storage_tbl.get("working_copy_dir")
    if not (isinstance(working_copy_dir, str) and working_copy_dir.strip()):
        working_copy_dir = settings.get("working_copy_dir")
    if isinstance(working_copy_dir, str) and working_copy_dir.strip():
        raw_entries.append(("storage.working_copy_dir", Path(working_copy_dir.strip())))

    allowed = settings.get("server_allowed_paths")
    allowed_items: Sequence[object]
    if isinstance(allowed, str):
        allowed_items = (allowed,)
    elif isinstance(allowed, (list, tuple)):
        allowed_items = allowed
    else:
        allowed_items = ()
    for item in allowed_items:
        if isinstance(item, str) and item.strip():
            raw_entries.append(("server_allowed_paths", Path(item.strip())))

    by_key: dict[str, tuple[list[str], Path]] = {}
    ordered_keys: list[str] = []
    for category, target in raw_entries:
        norm = _normalize_folder_key(target)
        if norm not in by_key:
            by_key[norm] = ([category], target)
            ordered_keys.append(norm)
        elif category not in by_key[norm][0]:
            by_key[norm][0].append(category)

    lines: list[str] = []
    for index, norm in enumerate(ordered_keys, start=1):
        categories, target = by_key[norm]
        # Fixed opaque placeholder: never route configured folder paths through
        # the traceback path redactor (which retains suffixes after package roots).
        shown_path = str(target) if original else f"<path>/folder-{index}"
        free_text = _folder_free_space(target)
        lines.append(
            f"  - Folder {index} ({', '.join(categories)}): {shown_path} — {free_text}"
        )
    return lines


def environment_lines(*, original: bool = False) -> list[str]:
    """This installation and computer, without names or paths by default."""
    import psutil

    memory = psutil.virtual_memory()
    logical = psutil.cpu_count() or os.cpu_count() or 0
    physical = psutil.cpu_count(logical=False)
    cores = f"{logical} threads" + (f", {physical} cores" if physical else "")
    lines = [
        f"- wgsextract: {__version__} ({_install_type()})",
        f"- OS: {_os_text()}",
        f"- Python: {platform.python_version()} ({platform.python_implementation()})",
        f"- CPU: {_cpu_model()}, {cores}",
        f"- RAM: {_gib(memory.total)} total, {_gib(memory.available)} available",
    ]
    folder_lines = _configured_folder_lines(original=original)
    if folder_lines:
        lines.append("- Folders:")
        lines.extend(folder_lines)
    return lines


def tool_versions(extra: Iterable[str] = ()) -> dict[str, str]:
    """Versions of the mandatory tools and ``extra`` (those a run used)."""
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.tool_catalog import required_dependency_tools
    from wgsextract_cli.core.tool_versions import tool_version

    versions: dict[str, str] = {}
    for tool in dict.fromkeys([*required_dependency_tools(False), *extra]):
        version = tool_version(tool)
        versions[tool] = version or (
            "not found" if get_tool_path(tool) is None else "version not reported"
        )
    return versions


def settings_lines(redactor: Redactor | OriginalValues) -> list[str]:
    """Non-default settings. Never collect secret or unknown values."""
    from wgsextract_cli.core.config import get_config_path, settings
    from wgsextract_cli.core.results import _SECRET_NAME
    from wgsextract_cli.core.settings_schema import SETTINGS

    lines = []
    for key in sorted(settings):
        value = settings[key]
        known = SETTINGS.get(key)
        if value is None or (known is not None and known.default == value):
            continue
        if _SECRET_NAME.search(key) or known is None:
            shown = "<set>"
        elif isinstance(redactor, OriginalValues) and key == "signing_key":
            shown = "<set>"
        elif isinstance(redactor, OriginalValues):
            shown = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False)
            )
        elif key in _OPAQUE_FOLDER_SETTING_KEYS:
            shown = "<path>"
        elif key == "server_allowed_paths":
            if isinstance(value, str):
                shown = "<path>"
            elif isinstance(value, (list, tuple)):
                shown = json.dumps(["<path>" for _ in value])
            else:
                shown = "<path>"
        elif isinstance(value, str):
            shown = redactor.text(value)
        else:
            shown = redactor.text(json.dumps(value))
        lines.append(f"- {key} = {shown}")
    exists = get_config_path().is_file()
    head = "config.toml" if exists else "no config.toml (defaults)"
    return [f"- {head}; settings that differ from the defaults:"] + (
        [f"  {line}" for line in lines] if lines else ["  - none"]
    )
