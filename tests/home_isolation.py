"""Home and config isolation for pytest fixtures and subprocesses."""

import json
import os
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

StateEntry = tuple[int, int, int]
StateSnapshot = dict[str, StateEntry]


def snapshot_state(root: Path) -> StateSnapshot:
    """Snapshot relative paths under ``root`` with (entry type, mtime_ns, size)."""
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return {}
    entries: StateSnapshot = {
        ".": (stat.S_IFMT(root_stat.st_mode), root_stat.st_mtime_ns, root_stat.st_size)
    }
    if not stat.S_ISDIR(root_stat.st_mode):
        return entries

    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        current, prefix = stack.pop()
        try:
            with os.scandir(current) as children:
                entries_list = list(children)
        except (FileNotFoundError, PermissionError):
            continue
        for child in entries_list:
            rel = f"{prefix}/{child.name}" if prefix else child.name
            try:
                child_stat = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries[rel] = (
                stat.S_IFMT(child_stat.st_mode),
                child_stat.st_mtime_ns,
                child_stat.st_size,
            )
            if stat.S_ISDIR(child_stat.st_mode):
                stack.append((Path(child.path), rel))
    return entries


def state_changes(before: StateSnapshot, after: StateSnapshot) -> list[str]:
    """Return relative paths that are new or modified in ``after``."""
    changed = sorted(rel for rel, meta in after.items() if before.get(rel) != meta)
    children = [rel for rel in changed if rel != "."]
    return children or changed


def snapshot_targets(targets: Iterable[Path]) -> dict[Path, StateSnapshot]:
    """Snapshot each path in ``targets`` (files or small directories)."""
    return {target: snapshot_state(target) for target in dict.fromkeys(targets)}


def target_write_violations(
    baseline: Mapping[Path, StateSnapshot],
) -> list[str]:
    """Return paths created or modified relative to ``baseline``."""
    violations: list[str] = []
    for target, before in baseline.items():
        changes = state_changes(before, snapshot_state(target))
        for rel in changes:
            violations.append(str(target) if rel == "." else str(target / rel))
    return violations


def state_directory_setting(root: Path) -> str:
    """A config.toml line keeping run records and reports under ``root``, not
    in the checkout (the default data folder)."""
    return f"state_directory = {json.dumps(str(root / 'state'))}\n"


def isolated_home_env(home: Path) -> dict[str, str]:
    """Every home/config location the CLI consults, pointed at ``home``.

    platformdirs asks Windows for its known folders and ignores
    LOCALAPPDATA, so its own override variable isolates them there. Without
    it, every pytest worker shared one server-activity folder, and a removal
    job in one worker refused other workers' jobs as ``in_use`` (#2252).
    """
    paths = {
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_STATE_HOME": home / ".local" / "state",
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "WIN_PD_OVERRIDE_LOCAL_APPDATA": home / "AppData" / "Local",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return {name: str(path) for name, path in paths.items()}


def isolate_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """Point every home/config location the CLI consults at ``home``."""
    for name, value in isolated_home_env(home).items():
        monkeypatch.setenv(name, value)
