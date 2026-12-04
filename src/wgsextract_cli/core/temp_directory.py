"""Optional owned run workspace on a user-selected temporary volume."""

import atexit
import contextlib
import errno
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from wgsextract_cli.core.atomic_output import publication_lock
from wgsextract_cli.core.paths import PathInput, absolute_path, expand_path
from wgsextract_cli.core.storage_placement import StorageInspector, warn_storage
from wgsextract_cli.core.utils import WGSExtractError


@dataclass(eq=False)
class _Workspace:
    # Mutable, so a worker thread (running in a copy of the context) can
    # retain the workspace of the run that started it.
    directory: str
    retained: bool = False


_workspace: ContextVar[_Workspace | None] = ContextVar(
    "temporary_workspace", default=None
)


def retain_temporary_directory() -> str | None:
    workspace = _workspace.get()
    if workspace is None:
        return None
    workspace.retained = True
    return workspace.directory


def configured_temp_directory() -> str | None:
    active = _workspace.get()
    if active is not None:
        return active.directory
    from wgsextract_cli.core.config import settings

    configured = settings.get("temp_directory")
    return str(absolute_path(expand_path(str(configured)))) if configured else None


def scratch_parent(fallback: PathInput) -> str:
    """The folder a command's temporary work goes in: the run's Temporary
    Workload directory (``--tmp-dir`` or ``temp_directory``), else
    ``fallback``. Pass the output directory as the fallback, never a folder
    holding the user's inputs: its disk already has room for the outputs, and
    the work, made in a hidden subfolder, is removed when the command ends.
    """
    return configured_temp_directory() or str(fallback)


def warn_workload_storage(
    outdir: PathInput, reference: str | None = None, *, library: str | None = None
) -> None:
    """Advise on the effective storage locations before a large workload."""
    storage = StorageInspector()
    workspace = _workspace.get()
    configured = (
        Path(workspace.directory).parent if workspace else configured_temp_directory()
    )
    if configured is None:
        warn_storage(storage, outdir, "scratch", scratch_fallback=True)
    else:
        warn_storage(storage, configured, "scratch")
        if absolute_path(outdir) != absolute_path(configured):
            warn_storage(storage, outdir, "output")

    reference_dir = absolute_path(expand_path(reference)).parent if reference else None
    library_dir = absolute_path(expand_path(library)) if library else None
    if reference_dir is not None:
        warn_storage(storage, reference_dir, "reference")
    if library_dir and (
        reference_dir is None
        or not reference_dir.is_relative_to(library_dir)
        or storage.classify(library_dir) != storage.classify(reference_dir)
    ):
        warn_storage(storage, library_dir, "reference")


@contextlib.contextmanager
def scratch_directory(fallback: PathInput, prefix: str) -> Iterator[str]:
    """A new folder for a command's temporary work under ``scratch_parent``,
    removed with everything in it when the block ends."""
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(fallback), prefix=prefix
    ) as work:
        yield work


@dataclass
class _InputWorkspace:
    fallback: PathInput | None
    directories: dict[str | None, str] = field(default_factory=dict)
    cleanup: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)


_inputs: ContextVar[_InputWorkspace | None] = ContextVar(
    "input_workspace", default=None
)
_process_scratch: dict[str | None, str] = {}
_input_scratch_lock = Lock()


def input_scratch_directory(fallback: PathInput | None = None) -> str:
    """Keep prepared inputs in temporary work, else a cleaned hidden output
    subfolder. Only callers without an output/work folder use system temp;
    standalone preparation outside a run is cleaned at process exit."""
    configured = configured_temp_directory()
    if configured:
        return configured
    workspace = _inputs.get()
    parent = fallback or (workspace.fallback if workspace else None)
    parent = absolute_path(expand_path(parent)) if parent else None
    key = str(parent) if parent else None
    directories = workspace.directories if workspace else _process_scratch
    with _input_scratch_lock:
        if key not in directories:
            if workspace:
                directory = workspace.cleanup.enter_context(
                    tempfile.TemporaryDirectory(dir=parent, prefix=".wgse_inputs_")
                )
            else:
                directory = tempfile.mkdtemp(dir=parent, prefix=".wgse_inputs_")
                atexit.register(shutil.rmtree, directory, ignore_errors=True)
            directories[key] = directory
        return directories[key]


def move_file(
    source: PathInput, destination: PathInput, *, locked: bool = False
) -> None:
    """Move a finished file out of the temporary work into place, replacing
    ``destination``. A rename when both are on one volume; otherwise (a
    ``--tmp-dir`` on another disk) a copy beside ``destination``, then a
    rename, so ``destination`` is never left half-written. ``locked`` holds
    the name's publication lock while replacing it, for a name that
    ``link_new_file`` may publish too."""
    final = Path(destination)
    try:
        with _publishing(final, locked):
            os.replace(source, final)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    staged = final.with_name(f".{final.name}.{uuid.uuid4().hex}.partial")
    try:
        shutil.copy2(source, staged)
        with _publishing(final, locked):
            os.replace(staged, final)
    finally:
        staged.unlink(missing_ok=True)
    Path(source).unlink()


def _publishing(
    final: Path, locked: bool = True
) -> contextlib.AbstractContextManager[None]:
    return publication_lock(final) if locked else contextlib.nullcontext()


# link() errors meaning the volume can't hard-link at all (exFAT, FAT32, some
# SMB and NFS shares), or the file has too many links. Windows reports FAT's
# ERROR_INVALID_FUNCTION as EINVAL.
_NO_HARD_LINK = frozenset(
    {
        errno.EPERM,
        errno.ENOTSUP,
        errno.EOPNOTSUPP,
        errno.ENOSYS,
        errno.EMLINK,
        errno.EINVAL,
    }
)


def link_new_file(
    source: PathInput, destination: PathInput, *, locked: bool = True
) -> os.stat_result:
    """Publish a finished file from the temporary work as ``destination``
    only if no file has that name: FileExistsError otherwise. A hard link on
    one volume; across volumes a copy beside ``destination``, then a link. On
    a volume without hard links, the copy is renamed into place instead.
    Returns the published identity before releasing its lock. With
    ``locked=False`` the caller must already hold the publication lock."""
    final = Path(destination)
    # Every link or rename into ``final`` holds its publication lock (copies
    # happen outside it), so another run's link or locked replacement can't
    # land between a fallback's existence check and its rename.
    with _publishing(final, locked):
        try:
            os.link(source, final)
        except OSError as error:
            if error.errno != errno.EXDEV and error.errno not in _NO_HARD_LINK:
                raise
            linkable = error.errno == errno.EXDEV
        else:
            return final.lstat()
    staged = final.with_name(f".{final.name}.{uuid.uuid4().hex}.partial")
    try:
        shutil.copy2(source, staged)
        with _publishing(final, locked):
            if linkable:
                try:
                    os.link(staged, final)
                except OSError as error:
                    if error.errno not in _NO_HARD_LINK:
                        raise
                else:
                    return final.lstat()
            # Without hard links nothing both checks that a name is free and
            # fills it with a complete file in one step (macOS's RENAME_EXCL
            # is unsupported on exFAT too). Under the lock, WGS Extract runs
            # can't race each other and readers only ever see a complete
            # file, but a program that ignores the lock and creates ``final``
            # between the check and the rename has its file replaced. On
            # Windows os.rename itself refuses an existing name.
            if os.path.lexists(final):
                raise FileExistsError(
                    errno.EEXIST, os.strerror(errno.EEXIST), str(final)
                )
            os.rename(staged, final)
            return final.lstat()
    finally:
        staged.unlink(missing_ok=True)


@contextlib.contextmanager
def run_temporary_directory(
    override: PathInput | None = None, *, fallback: PathInput | None = None
) -> Iterator[None]:
    inputs = _InputWorkspace(fallback)
    token = _inputs.set(inputs)
    try:
        with inputs.cleanup, _run_workspace(override):
            yield
    finally:
        _inputs.reset(token)


@contextlib.contextmanager
def _run_workspace(override: PathInput | None) -> Iterator[None]:
    parent = (
        str(absolute_path(expand_path(override)))
        if override
        else configured_temp_directory()
    )
    if parent is None:
        yield
        return
    if not Path(parent).is_dir() or not os.access(parent, os.W_OK):
        raise WGSExtractError(
            f"Temporary directory must exist and be writable: {parent}. Create it first, or choose another --tmp-dir."
        )
    try:
        directory = tempfile.mkdtemp(dir=parent, prefix=".wgse_run_")
    except OSError as error:
        raise WGSExtractError(
            f"Cannot use temporary directory {parent}: {error}"
        ) from error
    workspace = _Workspace(directory)
    token = _workspace.set(workspace)
    try:
        yield
    finally:
        _workspace.reset(token)
        if not workspace.retained:
            shutil.rmtree(directory)
