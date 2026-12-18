"""Home and config isolation for pytest fixtures and subprocesses."""

import json
import os
import stat
import sys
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
                # Not child.stat(): on Windows it reads the parent's index,
                # which NTFS refreshes only once that directory is opened, so
                # a directory could change between two snapshots unwritten.
                child_stat = child_path.lstat()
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


def _is_exclusively_locked(path: Path) -> bool:
    """Return True if another process holds an OS exclusive lock on ``path``."""
    try:
        handle = path.open("r+b")
    except OSError:
        return False
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        handle.close()


def external_state_owner_dirs(root: Path) -> tuple[str, ...]:
    """Return relative POSIX directories under ``root`` owned by a live external lock.

    Called at ``pytest_sessionstart`` before any test executes, so a held
    ``owner.guard`` / ``*.guard`` lock proves an external process (such as a
    running dev daemon) owns that guard's directory subtree.
    """
    if not root.is_dir():
        return ()
    owned: set[str] = set()
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as children:
                entries = list(children)
        except OSError:
            continue
        for child in entries:
            try:
                if child.is_dir(follow_symlinks=False):
                    stack.append(Path(child.path))
                elif child.is_file(follow_symlinks=False) and (
                    child.name == "owner.guard" or child.name.endswith(".guard")
                ):
                    guard_path = Path(child.path)
                    if _is_exclusively_locked(guard_path):
                        rel = guard_path.parent.relative_to(root).as_posix()
                        owned.add(rel or ".")
            except OSError:
                continue
    return tuple(sorted(owned))


def partition_external_state_changes(
    changes: Iterable[str], owned_dirs: Iterable[str]
) -> tuple[list[str], list[str]]:
    """Split ``changes`` into ``(owned, unowned)`` relative to ``owned_dirs``.

    A change is exempt only if it is the locked guard's directory itself or a
    path strictly beneath it (``prefix == "."`` covers all of ``root``).
    """
    prefixes = tuple(owned_dirs)
    if not prefixes:
        return [], list(changes)
    owned: list[str] = []
    unowned: list[str] = []
    for rel in changes:
        if any(
            prefix == "." or rel == prefix or rel.startswith(f"{prefix}/")
            for prefix in prefixes
        ):
            owned.append(rel)
        else:
            unowned.append(rel)
    return owned, unowned


def external_state_owner_active(root: Path) -> bool:
    """True when another process already holds a daemon/server lock under ``root``."""
    return bool(external_state_owner_dirs(root))


def _expand_monitored_paths(targets: Iterable[Path]) -> list[Path]:
    """Expand ``targets`` to include resolved symlink targets recursively (for
    example, a symlinked config directory containing a symlinked config.toml)."""
    pending = list(dict.fromkeys(targets))
    seen: set[Path] = set()
    monitored: list[Path] = []
    while pending:
        current = pending.pop(0)
        if current in seen:
            continue
        seen.add(current)
        monitored.append(current)
        try:
            current_stat = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(current_stat.st_mode):
            try:
                resolved = current.resolve()
            except OSError:
                continue
            if resolved not in seen:
                pending.append(resolved)
            continue
        if not stat.S_ISDIR(current_stat.st_mode):
            continue
        dir_stack = [current]
        while dir_stack:
            folder = dir_stack.pop()
            try:
                with os.scandir(folder) as children:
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
                        resolved = child_path.resolve()
                    except OSError:
                        continue
                    if resolved not in seen:
                        pending.append(resolved)
                elif stat.S_ISDIR(child_stat.st_mode):
                    dir_stack.append(child_path)
    return monitored


def snapshot_targets(targets: Iterable[Path]) -> dict[Path, StateSnapshot]:
    """Snapshot each path in ``targets`` plus any resolved symlink targets."""
    return {path: snapshot_state(path) for path in _expand_monitored_paths(targets)}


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


def _expand_tilde_with_home(value: str, home: Path) -> str:
    if value == "~":
        return str(home)
    if value.startswith("~/") or value.startswith("~\\"):
        return str(home / value[2:])
    return value


def _resolve_layer_asset_path(value: str, layer_dir: Path, home: Path) -> str:
    expanded = _expand_tilde_with_home(value, home)
    candidate = Path(expanded)
    return str(candidate if candidate.is_absolute() else layer_dir / candidate)


def _resolve_y_tree_ref(ref: object, layer_dir: Path, home: Path) -> object:
    if isinstance(ref, str):
        return _resolve_layer_asset_path(ref, layer_dir, home)
    if isinstance(ref, dict) and isinstance(ref.get("path"), str):
        return {
            **ref,
            "path": _resolve_layer_asset_path(ref["path"], layer_dir, home),
        }
    return ref


def _resolve_layer_paths(
    raw: dict[str, object], layer_dir: Path, home: Path
) -> dict[str, object]:
    from wgsextract_cli.core.settings_schema import (
        DEV_PATH_SETTINGS,
        DEV_TABLE,
        PATH_SETTINGS,
        STORAGE_PATH_SETTINGS,
    )

    for key in PATH_SETTINGS:
        val = raw.get(key)
        if isinstance(val, str):
            raw[key] = _expand_tilde_with_home(val, home)
        elif isinstance(val, list):
            raw[key] = [
                _expand_tilde_with_home(item, home) if isinstance(item, str) else item
                for item in val
            ]
    for key in ("vcf_input_paths", "server_allowed_paths"):
        val = raw.get(key)
        if isinstance(val, str):
            raw[key] = _expand_tilde_with_home(val, home)
        elif isinstance(val, list):
            raw[key] = [
                _expand_tilde_with_home(item, home) if isinstance(item, str) else item
                for item in val
            ]
    for table, table_paths in (
        (DEV_TABLE, DEV_PATH_SETTINGS),
        ("storage", STORAGE_PATH_SETTINGS),
    ):
        tbl = raw.get(table)
        if isinstance(tbl, dict):
            for key in table_paths & tbl.keys():
                if isinstance(tbl[key], str):
                    tbl[key] = _expand_tilde_with_home(tbl[key], home)
    y_trees = raw.get("y_trees")
    if isinstance(y_trees, dict):
        resolved_trees: dict[str, object] = {}
        for tree_id, entry in y_trees.items():
            if not isinstance(entry, dict):
                resolved_trees[tree_id] = entry
                continue
            updated = dict(entry)
            if "tree" in updated:
                updated["tree"] = _resolve_y_tree_ref(updated["tree"], layer_dir, home)
            for pos_key in ("positions", "positions_ancient"):
                positions = updated.get(pos_key)
                if isinstance(positions, dict):
                    updated[pos_key] = {
                        build: _resolve_y_tree_ref(ref, layer_dir, home)
                        for build, ref in positions.items()
                    }
            resolved_trees[tree_id] = updated
        raw["y_trees"] = resolved_trees
    return raw


def merged_real_config_text(
    layers: Iterable[Path], *, real_home: Path | None = None
) -> str:
    """Merge existing real config layers into a single TOML body for
    ``@pytest.mark.real_config``, resolving ``~/`` and origin-relative
    ``[y_trees.*]`` paths against their original locations while omitting
    ``state_directory`` so the test's isolated state directory always wins."""
    import tomli_w

    from wgsextract_cli.core.config import CONFIG_ALIASES, LEGACY_SETTINGS, read_toml

    home = real_home if real_home is not None else Path.home()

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
        raw: dict[str, object] = dict(read_toml(layer_path))
        for legacy_key in LEGACY_SETTINGS:
            raw.pop(legacy_key, None)
        for alias, canonical in CONFIG_ALIASES.items():
            if alias in raw:
                if canonical not in raw:
                    raw[canonical] = raw[alias]
                raw.pop(alias, None)
        raw = _resolve_layer_paths(raw, layer_path.parent, home)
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
