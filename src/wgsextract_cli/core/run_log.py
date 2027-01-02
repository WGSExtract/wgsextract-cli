"""Opt-in, exclusive run logs and small provenance files.

A ``log_dir`` keeps the newest ``LOG_DIR_KEPT_RUNS`` runs, and any older run still writing to its
log; a ``--log-file`` is never pruned.
"""

import argparse
import hashlib
import json
import logging
import os
import platform
import re
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from wgsextract_cli import __version__
from wgsextract_cli.core._run_log_state import (
    _active_run_log_impl,
    _record_command_impl,
    set_active_run_log,
)
from wgsextract_cli.core._run_log_state import (
    active_log_path as active_log_path,
)
from wgsextract_cli.core._run_log_state import (
    is_run_log_path as is_run_log_path,
)
from wgsextract_cli.core._run_log_state import (
    tool_hook as tool_hook,
)
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.result_context import redact_argv
from wgsextract_cli.policy import load_default_policy

active_run_log = _active_run_log_impl
record_command = _record_command_impl

_STORAGE_LIMITS = load_default_policy().limits.storage
# A log_dir keeps the newest runs' logs; only names it generated are ever removed.
LOG_DIR_KEPT_RUNS = _STORAGE_LIMITS.run_log_kept_runs
# Commands that never get a log_dir log (an explicit --log-file still writes).
UNLOGGED_COMMANDS = frozenset({"tools needs"})
_GENERATED_LOG_NAME = re.compile(r"run-\d{8}T\d{6}-[0-9a-f]{32}\.log")
# A run whose provenance still says "running" counts as going on while its log changed this recently;
# after that it counts as a run that was killed before it could finish.
_RUNNING_LOG_IDLE_SECONDS = _STORAGE_LIMITS.running_log_idle_seconds

_active: "RunLog | None" = None


class RunLogError(OSError):
    """A failure creating or finalizing an explicitly requested run log."""


class RunLog:
    def __init__(self, path: Path, *, started_at: datetime) -> None:
        self.working_directory: str | None
        try:
            self.working_directory = str(Path.cwd())
        except OSError:
            self.working_directory = None
        self.commands: list[list[str]] = []
        self._lock = threading.Lock()
        self.path = path
        self.started_at = started_at.isoformat()
        self.provenance = Path(str(path) + ".provenance.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Never truncate an earlier run or its provenance.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
        try:
            os.close(
                os.open(self.provenance, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            )
        except OSError:
            self.stream.close()
            path.unlink()
            raise
        self.handler = logging.StreamHandler(self.stream)
        self.handler.setLevel(logging.DEBUG)
        self.handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )

    def record(self, command: Sequence[str]) -> None:
        reserved = {self.path.resolve(), self.provenance.resolve()}
        for arg in command[1:]:
            if arg == "-":
                continue
            try:
                collision = Path(arg).expanduser().resolve() in reserved
            except (OSError, ValueError):
                collision = False
            if collision:
                raise WGSExtractError(
                    "Persistent run log collides with a tool input/output; choose a separate log path."
                )
        from wgsextract_cli.core.working_copies import normalize_provenance_command

        normalized = normalize_provenance_command(command)
        if normalized is None:
            return
        with self._lock:
            self.commands.append(normalized)

    def write_metadata(self, data: dict[str, object]) -> None:
        temporary = self.provenance.with_name(
            self.provenance.name + f".{uuid4().hex}.tmp"
        )
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, indent=2)
                stream.write("\n")
            temporary.replace(self.provenance)
        finally:
            temporary.unlink(missing_ok=True)

    def metadata(
        self, args: argparse.Namespace, argv: Sequence[str], status: str
    ) -> dict[str, object]:
        from wgsextract_cli.core.dependency_checks import (
            get_tool_version,
            reported_tool_version,
        )
        from wgsextract_cli.core.tool_versions import tools_in_command

        tools: set[str] = set()
        for command in self.commands:
            tools |= tools_in_command(command)
        versions = {
            tool: platform.python_version()
            if tool.startswith("python")
            else reported_tool_version(get_tool_version(tool))
            for tool in sorted(tools)
        }
        reference: dict[str, object] = {
            "path": (
                None
                if getattr(args, "_private_provenance", False)
                else getattr(args, "ref", None)
            )
        }
        if reference["path"]:
            path = Path(str(reference["path"])).expanduser()
            if path.is_file():
                stat = path.stat()
                reference.update(size_bytes=stat.st_size, mtime_ns=stat.st_mtime_ns)
                indexes = {}
                for index in (Path(str(path) + ".fai"), path.with_suffix(".dict")):
                    if index.is_file():
                        with index.open("rb") as stream:
                            digest = hashlib.sha256()
                            while chunk := stream.read(65536):
                                digest.update(chunk)
                            indexes[str(index)] = digest.hexdigest()
                reference["index_sha256"] = indexes
        return {
            "schema_version": 1,
            "working_directory": None
            if getattr(args, "_private_provenance", False)
            else self.working_directory,
            "argv": redact_argv(argv),
            "wgsextract_version": __version__,
            "platform": platform.platform(),
            "status": status,
            "started_at": self.started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "tool_versions": versions,
            "commands": self.commands,
            "reference": reference,
        }


def _still_running(log: Path) -> bool:
    try:
        status = json.loads(
            Path(str(log) + ".provenance.json").read_text(encoding="utf-8")
        ).get("status")
        idle = datetime.now(timezone.utc).timestamp() - log.stat().st_mtime
    except (OSError, ValueError, AttributeError):
        return False
    return status == "running" and idle < _RUNNING_LOG_IDLE_SECONDS


def _prune_log_dir(directory: Path) -> None:
    names = sorted(
        entry.name
        for entry in directory.iterdir()
        if _GENERATED_LOG_NAME.fullmatch(entry.name)
    )
    for name in names[:-LOG_DIR_KEPT_RUNS]:
        # Another process's run may still be writing to it.
        if _still_running(directory / name):
            continue
        for path in (directory / name, directory / (name + ".provenance.json")):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                logging.warning("Could not remove old run log %s: %s", path, error)


@contextmanager
def run_logging(args: argparse.Namespace, argv: Sequence[str]) -> Iterator[None]:
    global _active
    if getattr(args, "_private_provenance", False):
        argv = str(args._command).split()
    path = getattr(args, "log_file", None)
    directory = getattr(args, "log_dir", None)
    # The app's pre-run check runs before every action: a log_dir log of it
    # would only push real runs' logs out of the kept history.
    if getattr(args, "_command", "") in UNLOGGED_COMMANDS:
        directory = None
    if not path and not directory:
        yield
        return
    # The report reader verifies the generated filename against the sidecar start.
    started_at = datetime.now(timezone.utc)
    if not path:
        name = started_at.strftime("run-%Y%m%dT%H%M%S") + f"-{uuid4().hex}.log"
        path = str(Path(str(directory)).expanduser() / name)
    try:
        session = RunLog(Path(path).expanduser(), started_at=started_at)
    except OSError as error:
        raise RunLogError(str(error)) from error
    logger = logging.getLogger()
    old_level = logger.level
    logger.addHandler(session.handler)
    logger.setLevel(logging.DEBUG)
    _active = session
    set_active_run_log(session)
    status = "failed"
    try:
        try:
            session.write_metadata(
                {
                    "schema_version": 1,
                    "working_directory": None
                    if getattr(args, "_private_provenance", False)
                    else session.working_directory,
                    "argv": redact_argv(argv),
                    "wgsextract_version": __version__,
                    "started_at": session.started_at,
                    "status": "running",
                    "tool_versions": {},
                }
            )
        except OSError as error:
            raise RunLogError(str(error)) from error
        if not getattr(args, "log_file", None):
            try:
                _prune_log_dir(session.path.parent)
            except OSError as error:
                logging.warning(
                    "Could not prune old run logs in %s: %s", session.path.parent, error
                )
        logging.info("Persistent run log: %s", session.path)
        if (
            not getattr(args, "_private_provenance", False)
            and session.working_directory is not None
        ):
            logging.info('Run working directory: "%s"', session.working_directory)
        yield
        status = "success"
    finally:
        _active = None
        set_active_run_log(None)
        try:
            data = session.metadata(args, argv, status)
            session.write_metadata(data)
        except Exception as error:
            if status == "success":
                raise RunLogError(str(error)) from error
            logging.warning("Could not finalize run provenance", exc_info=True)
        finally:
            logger.removeHandler(session.handler)
            session.handler.close()
            session.stream.close()
            logger.setLevel(old_level)
