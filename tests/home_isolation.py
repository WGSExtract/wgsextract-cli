"""Home and config isolation for pytest fixtures and subprocesses."""

import json
import os
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest

StateEntry = tuple[int, int, int, str | None]
StateSnapshot = dict[str, StateEntry]


def _entry_for(path: Path, st: os.stat_result) -> StateEntry:
    link_target: str | None = None
    if stat.S_ISLNK(st.st_mode):
        try:
            link_target = os.readlink(path)
        except OSError:
            link_target = None
    return (stat.S_IFMT(st.st_mode), st.st_mtime_ns, st.st_size, link_target)


def snapshot_state(root: Path) -> StateSnapshot:
    """Snapshot relative paths under ``root`` with (mode, mtime_ns, size, link)."""
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return {}
    entries: StateSnapshot = {".": _entry_for(root, root_stat)}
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
            child_path = Path(child.path)
            try:
                child_stat = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries[rel] = _entry_for(child_path, child_stat)
            if stat.S_ISDIR(child_stat.st_mode):
                stack.append((child_path, rel))
    return entries


def state_changes(before: StateSnapshot, after: StateSnapshot) -> list[str]:
    """Return relative paths that are added, modified, or deleted."""
    all_keys = before.keys() | after.keys()
    changed = sorted(rel for rel in all_keys if before.get(rel) != after.get(rel))
    children = [rel for rel in changed if rel != "."]
    return children or changed


def _symlink_targets(root: Path) -> list[Path]:
    """Return resolved target paths for ``root`` or any symlink children under it."""
    targets: list[Path] = []
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return targets
    if stat.S_ISLNK(root_stat.st_mode):
        try:
            targets.append(root.resolve())
        except OSError:
            pass
        return targets
    if not stat.S_ISDIR(root_stat.st_mode):
        return targets
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as children:
                entries_list = list(children)
        except (FileNotFoundError, PermissionError):
            continue
        for child in entries_list:
            child_path = Path(child.path)
            try:
                child_stat = child.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(child_stat.st_mode):
                try:
                    targets.append(child_path.resolve())
                except OSError:
                    pass
            elif stat.S_ISDIR(child_stat.st_mode):
                stack.append(child_path)
    return targets


def snapshot_targets(targets: Iterable[Path]) -> dict[Path, StateSnapshot]:
    """Snapshot each path in ``targets`` plus any resolved symlink targets."""
    monitored: list[Path] = []
    for target in dict.fromkeys(targets):
        monitored.append(target)
        monitored.extend(_symlink_targets(target))
    return {path: snapshot_state(path) for path in dict.fromkeys(monitored)}


def target_write_violations(
    baseline: Mapping[Path, StateSnapshot],
) -> list[str]:
    """Return paths created, modified, or deleted relative to ``baseline``."""
    violations: list[str] = []
    for target, before in baseline.items():
        changes = state_changes(before, snapshot_state(target))
        for rel in changes:
            violations.append(str(target) if rel == "." else str(target / rel))
    return violations


def merged_real_config_text(layers: Iterable[Path]) -> str:
    """Merge existing real config layers into a single TOML body for
    ``@pytest.mark.real_config``, omitting ``state_directory`` so the test's
    isolated state directory always wins."""
    import tomli_w

    from wgsextract_cli.core.config import CONFIG_ALIASES, LEGACY_SETTINGS, read_toml

    def _merge(
        base: dict[str, object], overlay: dict[str, object]
    ) -> dict[str, object]:
        merged = {**base, **overlay}
        for key, value in base.items():
            ov = overlay.get(key)
            if isinstance(value, dict) and isinstance(ov, dict):
                merged[key] = _merge(value, ov)
        return merged

    combined: dict[str, object] = {}
    for layer_path in layers:
        if not layer_path.is_file():
            continue
        raw = read_toml(layer_path)
        for legacy_key in LEGACY_SETTINGS:
            raw.pop(legacy_key, None)
        for alias, canonical in CONFIG_ALIASES.items():
            if alias in raw:
                if canonical not in raw:
                    raw[canonical] = raw[alias]
                raw.pop(alias, None)
        combined = _merge(combined, raw)
    combined.pop("state_directory", None)
    if not combined:
        return ""
    return tomli_w.dumps(combined)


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
