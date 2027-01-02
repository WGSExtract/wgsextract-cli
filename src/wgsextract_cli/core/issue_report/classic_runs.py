"""Select Classic's saved result and only its own retained diagnostics."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from wgsextract_cli.core.artifact_records import _RUN_ID
from wgsextract_cli.core.last_run import SCHEMA_ID, UNRECORDED_COMMANDS, last_run_path
from wgsextract_cli.core.paths import is_cloud_offline, is_reparse_link
from wgsextract_cli.core.pinned_folder import pin_folder
from wgsextract_cli.core.run_log import _GENERATED_LOG_NAME
from wgsextract_cli.policy import load_default_policy

from .runs import RunRecord

_LIMIT = load_default_policy().limits.queries.max_json_bytes
_JOB_NAME = re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}\.json")


class ReportTooLarge(ValueError):
    """The desktop bridge cannot carry the selected diagnostics intact."""


def _read_snapshot(path: Path, *, tail: bool = False) -> tuple[bytes, int | None]:
    """Read bytes and mtime from the same pinned file. Only initial absence has no mtime."""
    if not path.is_absolute():
        raise OSError("Relative report source")
    try:
        folder = pin_folder(path.parent, resolve=False)
    except FileNotFoundError:
        return b"", None
    with folder:
        try:
            info = folder.lstat(path.name)
        except FileNotFoundError:
            return b"", None
        if (
            not stat.S_ISREG(info.st_mode)
            or is_reparse_link(info)
            or is_cloud_offline(info)
        ):
            raise OSError("Unavailable report source")
        fd = folder.open(path.name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise OSError("Report source changed during open")
            if tail:
                stream.seek(max(0, opened.st_size - 256 * 1024))
            data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ReportTooLarge
    return data, opened.st_mtime_ns


def _read(path: Path, *, tail: bool = False) -> bytes:
    try:
        return _read_snapshot(path, tail=tail)[0]
    except OSError:
        return b""


def _decode_document(data: bytes) -> dict[str, Any]:
    try:
        doc = json.loads(data)
    except ValueError:
        return {}
    return doc if isinstance(doc, dict) else {}


def _document(path: Path) -> dict[str, Any]:
    return _decode_document(_read(path))


def _jobs(
    directory: Path | None, failed: bool, cutoff: int
) -> Iterator[tuple[Path, dict[str, Any]]]:
    if directory is None or not directory.is_absolute():
        return
    candidates = []
    try:
        with pin_folder(directory, resolve=False) as folder:
            for name in folder.names():
                if not _JOB_NAME.fullmatch(name):
                    continue
                try:
                    info = folder.lstat(name)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_mtime_ns >= cutoff:
                    candidates.append((info.st_mtime_ns, directory / name))
    except OSError:
        return
    statuses = (
        ("failed",) if failed else ("succeeded", "failed", "cancelled", "interrupted")
    )
    for _, path in sorted(candidates, reverse=True):
        record = _document(path)
        if (
            record.get("schema") == "wgsextract.job/1"
            and record.get("kind") == "job"
            and record.get("id") == path.stem
            and record.get("status") in statuses
        ):
            yield path, record


def _generated_log(record: Mapping[str, Any], full: bool) -> bytes:
    """A last-run pointer alone is not permission to read a file."""
    from wgsextract_cli.core.config import settings

    directory = settings.get("log_dir")
    raw = record.get("log_file")
    if not directory or not isinstance(raw, str):
        return b""
    path = Path(raw)
    if (
        not _GENERATED_LOG_NAME.fullmatch(path.name)
        or path.parent != Path(directory).expanduser()
    ):
        return b""
    meta = _document(path.with_suffix(".log.provenance.json"))
    provenance = record["result"].get("provenance") or {}
    if (
        meta.get("schema_version") != 1
        or not provenance.get("argv")
        or meta.get("argv") != provenance["argv"]
    ):
        return b""
    # RunLog starts before dispatch creates the result and closes after finalization.
    try:
        start = datetime.fromisoformat(meta["started_at"])
        finish = datetime.fromisoformat(meta["finished_at"])
        name_second = datetime.strptime(path.name[4:19], "%Y%m%dT%H%M%S")
        start_second = start.replace(microsecond=0, tzinfo=None)
        # Older logs used separate clock reads for the name and recorded start.
        if start_second - name_second not in (
            timedelta(0),
            timedelta(seconds=1),
        ) or not (
            start
            <= datetime.fromisoformat(provenance["started"])
            <= datetime.fromisoformat(provenance["finished"])
            <= finish
        ):
            return b""
    except (KeyError, TypeError, ValueError):
        return b""
    return _read(path, tail=not full)


def _with_log(
    run: RunRecord, data: bytes, tail: list[str] | None = None
) -> tuple[RunRecord, str]:
    if data:
        text = data.decode("utf-8", "replace")
        run.log_tail = text.split("\n")
        partial = any(
            marker in text
            for marker in (
                "WGS Extract: log output truncated",
                "WGS Extract: log truncated",
            )
        )
        return run, "partial" if partial else "available"
    run.log_tail = tail or []
    return run, "partial" if run.log_tail else "missing"


def _timestamps(result: Mapping[str, Any]) -> bool:
    provenance = result.get("provenance")
    return isinstance(provenance, dict) and all(
        isinstance(provenance.get(key), str) and provenance[key].strip()
        for key in ("started", "finished")
    )


def _same_result(expected: object, actual: object) -> bool:
    """Classic can save 30.0 as 30. Compare values without rounding integers to floats."""
    if isinstance(expected, dict):
        return (
            isinstance(actual, dict)
            and expected.keys() == actual.keys()
            and all(_same_result(value, actual[key]) for key, value in expected.items())
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(_same_result(a, b) for a, b in zip(expected, actual, strict=True))
        )
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, float) and not math.isfinite(expected):
        return False
    return expected == actual


def _saved_run(
    manifest: dict[str, Any], directory: Path | None, failed: bool
) -> tuple[RunRecord, str] | None:
    run = RunRecord("result manifest (--run)", manifest)
    compact = "provenance" not in manifest
    identity = manifest.get("run")
    run_id = identity.get("id") if isinstance(identity, dict) else None
    if compact:
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
            return run, "missing"
    elif not _timestamps(manifest):
        return run, "missing"
    match = None
    for file, job in _jobs(directory, failed, 0):
        original = job.get("result")
        if (
            not isinstance(original, dict)
            or original.get("schema") != "wgsextract.result/1"
        ):
            continue
        if compact:
            original_run = original.get("run")
            if not isinstance(original_run, dict) or original_run.get("id") != run_id:
                continue
            # Mirror jobs.compactResult on the trusted side only. Classic
            # restores schema after fetching the default (not full) view.
            projected = {
                k: v
                for k, v in original.items()
                if k not in ("schema", "provenance") and v not in (None, [], {})
            }
            projected["schema"] = original["schema"]
            if not _timestamps(original) or not _same_result(projected, manifest):
                return run, "missing"
        elif not _same_result(original, manifest):
            continue
        if match is not None:
            return run, "missing"
        match = (file, original)
    if match:
        file, run.manifest = match
        return _with_log(run, _read(file.with_suffix(".log")))
    # A compact result without a unique scheduler match must never inherit
    # a CLI log, even when a last-run record happens to resemble it.
    return (run, "missing") if compact else None


def classic_run(
    path: Path | None, failed: bool, jobs_dir: Path | None, full: bool
) -> tuple[RunRecord | None, str]:
    recorded = last_run_path(failed=failed)
    cutoff = None
    if path:
        manifest = _document(path)
        if manifest.get("schema") != "wgsextract.result/1":
            raise ValueError("Not a saved result")
        run = RunRecord("result manifest (--run)", manifest)
        if not full:
            return run, "missing"
        if matched := _saved_run(manifest, jobs_dir, failed):
            return matched
        record = _document(recorded)
    else:
        # A refused or invalid record cannot establish that any job is newer.
        try:
            data, cutoff = _read_snapshot(recorded)
        except OSError:
            raise ValueError("Last run unavailable") from None
        record = _decode_document(data)
    result = record.get("result")
    valid = (
        record.get("schema") == SCHEMA_ID
        and isinstance(result, dict)
        and str(result.get("command", "")).split(" ", 1)[0] not in UNRECORDED_COMMANDS
    )
    if path:
        if (
            not valid
            or not isinstance(result, dict)
            or not _same_result(result, manifest)
        ):
            return run, "missing"
    else:
        if cutoff is not None and (
            not valid
            or not isinstance(result, dict)
            or not isinstance(result.get("command"), str)
            or not result["command"].strip()
            or result.get("schema", "wgsextract.result/1") != "wgsextract.result/1"
        ):
            raise ValueError("Last run unavailable")
        directory = jobs_dir or recorded.parent / "server" / "jobs"
        for file, job in _jobs(directory, failed, cutoff or 0):
            if job["status"] in ("cancelled", "interrupted") and not job.get("started"):
                continue
            manifest = job.get("result") or {}
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema") != "wgsextract.result/1"
            ):
                if job["status"] not in ("failed", "cancelled", "interrupted"):
                    continue
                exit_code = job.get("exit_code")
                if job["status"] == "failed":
                    exit_code = exit_code or 1
                manifest = {
                    "command": str(job.get("op") or "wgsextract").replace("/", " "),
                    "status": job["status"],
                    "exit_code": exit_code,
                    "error": job.get("error"),
                    "provenance": {"params": job.get("params")},
                }
            source = "last failed scheduled job" if failed else "last scheduled job"
            return _with_log(
                RunRecord(source, manifest),
                _read(file.with_suffix(".log"), tail=not full),
            )
        if not valid or not isinstance(result, dict):
            return None, "missing"
        run = RunRecord(
            "last failed run" if failed else "last run",
            result,
            working_directory=record.get("working_directory"),
        )
    return _with_log(
        run,
        _generated_log(record, full),
        [str(line) for line in record.get("log_tail") or []],
    )
