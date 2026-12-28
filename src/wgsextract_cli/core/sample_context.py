"""Command-scoped sample workspaces and fact discovery and recording."""

from __future__ import annotations

import contextlib
import logging
import stat
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

from wgsextract_cli.core.paths import PathInput, absolute_path
from wgsextract_cli.core.sample_facts import Fact
from wgsextract_cli.core.sample_types import (
    Confidence,
    FactName,
    ObservedPlatform,
    ObservedSex,
    Sex,
    Superpopulation,
)
from wgsextract_cli.core.sample_workspace_format import WORKSPACE_FILE

if TYPE_CHECKING:
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

# The running command's --genome workspace and the files it claims; per
# context, so worker threads (core.execution_context) see their command's.
_active: ContextVar[tuple[SampleWorkspace, frozenset[Path]] | None] = ContextVar(
    "active_sample_workspace", default=None
)


@contextlib.contextmanager
def active_workspace(
    folder: PathInput | None, files: Iterable[PathInput | None] = ()
) -> Iterator[None]:
    """Make ``folder`` (a --genome folder) the workspace of the files in it and
    of ``files`` (its inputs, which genome-config.toml may place elsewhere)."""
    if folder is None:
        yield
        return
    # sample_workspace exposes these command helpers at its existing import path.
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

    token = _active.set(
        (SampleWorkspace(folder), frozenset(absolute_path(f) for f in files if f))
    )
    try:
        yield
    finally:
        _active.reset(token)


def current_workspace() -> SampleWorkspace | None:
    """The --genome workspace of the running command, if any."""
    active = _active.get()
    return active[0] if active else None


def workspace_for(file: PathInput | None) -> SampleWorkspace | None:
    """The workspace ``file`` belongs to: the --genome folder for its files and
    inputs, else the file's own folder when that is a sample or genome folder."""
    if not file:
        return None
    path = absolute_path(file)
    active = _active.get()
    if active is not None and (
        path in active[1] or path.is_relative_to(active[0].folder)
    ):
        return active[0]
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
    from wgsextract_cli.core.sample_workspace import SampleWorkspace

    folder = path.parent
    if not read_scope.may_follow(folder):
        return None
    workspace_path = folder / WORKSPACE_FILE
    config_path = folder / GENOME_CONFIG_NAME
    if (read_scope.may_follow(workspace_path) and workspace_path.is_file()) or (
        read_scope.may_follow(config_path) and config_path.is_file()
    ):
        return SampleWorkspace(folder)
    return None


_LABELS = {
    "sex": "Sex",
    "platform": "Platform",
    "build": "Build",
    "somalier_sex": "Sex (somalier)",
    "superpopulation": "Superpopulation",
    "read_length": "Read length",
    "mean_coverage": "Mean coverage",
    "target_depths": "Target depths",
    "contamination": "Contamination",
    "ancestry": "Ancestry (K=7)",
}


def known(name: str, file: PathInput | None) -> Fact | None:
    """The fact in effect for ``file``, if its workspace has one: the user's
    override, else one detected from this revision of the file by the current
    detector. Logged once per run."""
    workspace = workspace_for(file)
    if workspace is None or file is None:
        return None
    try:
        fact = workspace.fact(name, file)
    except (OSError, ValueError) as e:
        logging.debug(f"Couldn't read sample facts from {workspace.path}: {e}")
        return None
    from wgsextract_cli.core.results import current_result

    result = current_result()
    key = (name, str(workspace.folder), str(absolute_path(file)))
    if fact is not None and key not in result._sample_reported:
        result._sample_reported.add(key)
        logging.info(f"{_LABELS.get(name, name)}: {fact.value} ({fact.describe()})")
    return fact


class WorkspaceBeyondBounds(Exception):
    """A workspace file ``path`` that :func:`known_within` may not read."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} is beyond the bounded read of sample facts")
        self.path = path


def known_within(name: str, file: PathInput, *, max_bytes: int) -> Fact | None:
    """:func:`known`, for a preflight that reads nothing beyond the read scope:
    a workspace file that is outside it, linked, not a regular file or larger
    than ``max_bytes`` raises :class:`WorkspaceBeyondBounds`, since a command
    would read it. An online-only one holds no facts, as for :func:`known`."""
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.paths import is_cloud_offline, is_reparse_link
    from wgsextract_cli.core.sample_workspace_format import read_workspace

    workspace = workspace_for(file)
    if workspace is None:
        candidate = Path(file).parent / WORKSPACE_FILE
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise WorkspaceBeyondBounds(candidate) from None
        if (
            not read_scope.may_follow(candidate)
            or is_reparse_link(info)
            or not stat.S_ISREG(info.st_mode)
        ):
            raise WorkspaceBeyondBounds(candidate)
        return None
    path = workspace.path
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise WorkspaceBeyondBounds(path) from None
    if (
        not read_scope.may_follow(path)
        or is_reparse_link(info)
        or not stat.S_ISREG(info.st_mode)
        or info.st_size > max_bytes
    ):
        raise WorkspaceBeyondBounds(path)
    if is_cloud_offline(info):
        return None
    try:
        doc = read_workspace(path, max_bytes=max_bytes)
        return workspace.fact(name, file, doc=doc)
    except (OSError, ValueError):
        return None


_recording: ContextVar[bool] = ContextVar("sample_facts_recording", default=True)


@contextlib.contextmanager
def recording_paused() -> Iterator[None]:
    """Detect facts without recording them, for a report that changes nothing."""
    token = _recording.set(False)
    try:
        yield
    finally:
        _recording.reset(token)


@overload
def record(
    name: Literal["sex"],
    file: PathInput | None,
    value: ObservedSex | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


@overload
def record(
    name: Literal["somalier_sex"],
    file: PathInput | None,
    value: Sex | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


@overload
def record(
    name: Literal["platform"],
    file: PathInput | None,
    value: ObservedPlatform | None,
    *,
    method: str,
    confidence: Confidence,
    statistics: dict[str, float] | None = None,
) -> bool: ...


@overload
def record(
    name: Literal["superpopulation"],
    file: PathInput | None,
    value: Superpopulation | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


@overload
def record(
    name: Literal["build"],
    file: PathInput | None,
    value: str | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


@overload
def record(
    name: Literal["read_length", "mean_coverage", "contamination"],
    file: PathInput | None,
    value: float | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


@overload
def record(
    name: Literal["target_depths", "ancestry"],
    file: PathInput | None,
    value: dict[str, float] | None,
    *,
    method: str,
    confidence: Confidence,
) -> bool: ...


def record(
    name: FactName,
    file: PathInput | None,
    value: object,
    *,
    method: str,
    confidence: Confidence,
    statistics: dict[str, float] | None = None,
) -> bool:
    """Record a detected fact in ``file``'s workspace, if it has one, and warn
    if it contradicts the user's override."""
    from wgsextract_cli.core import execution_context

    workspace = workspace_for(file)
    if (
        workspace is None
        or file is None
        or not _recording.get()
        or not execution_context.current().share_measurements
    ):
        return False
    recorded = workspace._record(
        name, file, value, method=method, confidence=confidence, statistics=statistics
    )
    check_override(name, file, value)
    return recorded


def check_override(name: str, file: PathInput | None, detected: object) -> None:
    """Warn, into the result manifest, when the reads contradict the override
    in effect for ``file``: it changes the algorithm, so a wrong one must not
    go unnoticed. Once per fact and file per run."""
    workspace = workspace_for(file)
    if workspace is None or file is None or detected in (None, "Unknown", "unknown"):
        return
    try:
        override = workspace.overrides(file).get(name)
    except (OSError, ValueError):
        return
    from wgsextract_cli.core.results import current_result, warn

    result = current_result()
    key = (name, str(workspace.folder), str(absolute_path(file)))
    if override is None or override == detected or key in result._sample_checked:
        return
    result._sample_checked.add(key)

    warn(
        f"{name}_override_differs",
        f"The reads disagree with a {name} override. See the warning details "
        f"in the result. If the override is wrong, remove it with "
        f"'wgsextract library facts unset --{name}'.",
        file=workspace.key(file),
        detected=str(detected),
        override=override,
    )


def resolve(
    name: str, file: PathInput | None, detect: Callable[[], tuple[Any, str | None]]
) -> Any:
    """The value of a fact that changes an algorithm: the recorded or
    detected one, or the user's override. With an override the fact is still
    detected (``detect`` returns (value, method) and records it) or read from
    the record, so a contradicting override is warned about."""
    fact = known(name, file)
    if fact is not None and fact.source == "detected":
        return fact.value
    workspace = workspace_for(file) if fact is not None else None
    recorded = workspace.detected(name, file) if workspace and file else None
    value = recorded.value if recorded else detect()[0]
    if fact is None:
        return value
    check_override(name, file, value)
    return fact.value
