"""Coordinate CLI operations with the desktop app's workspace moves."""

import os
import re
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

from wgsextract_cli.core.errors import WGSExtractError


class _Lease:
    def __init__(self, name: str | None) -> None:
        self.name = name
        self.active = True
        self.release_deadline: float | None = None


class WorkspaceLease:
    def __init__(self, name: str | None, cleanup: ExitStack) -> None:
        # None: no desktop app has run, so no marker was published.
        self.name = name
        self.cleanup = cleanup


_lease: ContextVar[_Lease | None] = ContextVar("workspace_activity", default=None)
_marker = re.compile(r"(use|move)-([1-9]\d*)-[a-f0-9-]+")
WORKSPACE_LEASE_ARGUMENT = "--workspace-lease="


def forward_workspace_admission(command: list[str]) -> list[str]:
    """Pass the active lease to a direct ``python -m wgsextract_cli.main`` child."""
    lease = _lease.get()
    if lease is None or not lease.active or lease.name is None:
        return command
    return [*command[:3], WORKSPACE_LEASE_ARGUMENT + lease.name, *command[3:]]


def _standard_desktop_data_dir() -> Path:
    """Use the same local application-support directory as the Node app."""
    if sys.platform == "win32":
        return (
            Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            / "WGSExtract-gui"
        )
    from platformdirs import user_data_dir

    return Path(user_data_dir("WGSExtract-gui", appauthor=False))


def configured_desktop_data_dir() -> Path | None:
    """App data supplied by the GUI for its own bundle subprocesses."""
    override = Path(os.environ.get("WGSEXTRACT_GUI_APP_DATA", ""))
    return override if override.is_absolute() else None


def desktop_data_dir() -> Path:
    """Read the location record from the calling app, or the standard app."""
    return configured_desktop_data_dir() or _standard_desktop_data_dir()


def _config_key(path: Path, *, resolve: bool = False) -> str:
    # A recorded UNC path is not a reason to contact its server while looking
    # up an unrelated local config. Use its spelling for the redirect key.
    drive = path.drive.upper().replace("\\\\?\\UNC\\", "\\\\", 1)
    if resolve and not drive.removeprefix("\\\\?\\").startswith("\\\\"):
        path = path.resolve()
    return os.path.normcase(path)


def _redirect_keys(redirects: dict[str, str]) -> dict[str, str]:
    keys: dict[str, str] = {}
    for raw, target in redirects.items():
        source = Path(raw)
        if not source.is_absolute():
            continue
        keys[_config_key(source)] = target
        try:
            keys.setdefault(_config_key(source, resolve=True), target)
        except (OSError, RuntimeError, ValueError):
            continue  # An obsolete alias cannot invalidate unrelated redirects.
    return keys


def relocated_config_path(path: Path) -> Path:
    """Follow a moved settings file, but let a real file at the old path win."""
    if path.exists():
        return path
    settings = desktop_data_dir() / "settings.json"
    try:
        record = settings.read_text(encoding="utf-8")
        import json

        redirects = json.loads(record).get("movedConfigPaths")
    except (OSError, ValueError, AttributeError):
        return path
    if not isinstance(redirects, dict):
        return path
    by_path = _redirect_keys(redirects)
    seen: set[str] = set()
    while not path.exists() and isinstance(
        target := by_path.get(key := _config_key(path, resolve=True)), str
    ):
        if not Path(target).is_absolute() or key in seen:
            raise WGSExtractError(f"Invalid moved settings path: {path}")
        seen.add(key)
        path = Path(target).resolve()
    return path


@contextmanager
def workspace_use(admitted_by: str | None = None) -> Iterator[None]:
    """Announce work before resolving its paths, and hold through publication."""
    outer = _lease.get()
    if outer is not None and outer.active:
        yield
        return

    held = hold_workspace(admitted_by)
    lease = _Lease(held.name)
    token = _lease.set(lease)
    try:
        yield
    finally:
        lease.active = False
        _lease.reset(token)
        if lease.release_deadline is None:
            held.cleanup.close()
        else:
            _release_by(held, lease.release_deadline)


def bound_workspace_release(deadline: float) -> None:
    """Keep the CLI's outer lease release within the server shutdown budget."""
    lease = _lease.get()
    if lease is not None and lease.active and lease.name is not None:
        if lease.release_deadline is None or deadline < lease.release_deadline:
            lease.release_deadline = deadline


def _release_by(held: WorkspaceLease, deadline: float) -> None:
    import logging
    import time

    from wgsextract_cli.core.execution_context import context_thread

    errors: list[Exception] = []

    def release() -> None:
        try:
            held.cleanup.close()
        except Exception as exc:
            errors.append(exc)

    thread = context_thread(release, name="workspace-release", daemon=True)
    try:
        thread.start()
    except RuntimeError as exc:
        logging.warning("Could not release workspace lease %s: %s", held.name, exc)
        return
    thread.join(max(0, deadline - time.monotonic()))
    if thread.is_alive():
        logging.warning("Workspace lease cleanup timed out for %s.", held.name)
    elif errors:
        logging.warning(
            "Could not release workspace lease %s: %s", held.name, errors[0]
        )


def _pid_exists(pid: int) -> bool:
    from psutil import pid_exists

    return bool(pid_exists(pid))


def hold_workspace(admitted_by: str | None = None) -> WorkspaceLease:
    """Acquire a lease that can be handed to the thread finishing a queued job."""
    # The Node app also uses this fixed location: a standalone CLI must see a
    # move even when it did not inherit the launching GUI's data override.
    directory = _standard_desktop_data_dir() / "workspace-activity"
    try:
        directory.mkdir(exist_ok=True, mode=0o700)
    except FileNotFoundError:
        # The app creates its data folder when it starts, before it can move
        # anything. Without one there is no mover, and a CLI-only install must
        # not create the app's folder (its uninstall would leave it behind).
        if admitted_by is not None:
            raise WGSExtractError("The job lost its workspace lease.") from None
        return WorkspaceLease(None, ExitStack())
    from uuid import uuid4

    marker = directory / f"use-{os.getpid()}-{uuid4()}"
    # Publish before looking for moves. A mover checks for users only
    # after publishing its own marker. No file handle stays open.
    marker.touch(exist_ok=False)
    with ExitStack() as cleanup:
        cleanup.callback(marker.unlink, missing_ok=True)
        if admitted_by is not None:
            # The parent already prevented any move from starting. Publish
            # the child's own marker first, so it stays protected if the
            # parent exits while the child is still using the workspace.
            admission = _marker.fullmatch(admitted_by)
            if (
                not admission
                or admission[1] != "use"
                or int(admission[2]) != os.getppid()
                or not (directory / admitted_by).is_file()
                or not _pid_exists(int(admission[2]))
            ):
                raise WGSExtractError("The job lost its workspace lease.")
            return WorkspaceLease(marker.name, cleanup.pop_all())
        for other in directory.iterdir():
            if other == marker:
                continue
            match = _marker.fullmatch(other.name)
            if match is None:
                continue
            if not _pid_exists(int(match[2])):
                other.unlink(missing_ok=True)
            elif match[1] == "move":
                raise WGSExtractError(
                    "The workspace is being moved. Try again when the move has finished."
                )
        return WorkspaceLease(marker.name, cleanup.pop_all())
