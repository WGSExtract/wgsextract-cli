"""Read a coverage receipt, never a table inferred from an input filename."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core.alignment.metrics import (
    DEPTH_SAMPLED,
    SEX_MEASUREMENT_UNAVAILABLE,
)
from wgsextract_cli.core.paths import is_cloud_offline, is_cloud_offline_path
from wgsextract_cli.core.quick_sex import _ALIGNMENT_METHOD, _LEGACY_METHODS
from wgsextract_cli.core.region_selection import region_coordinates, resolved_region
from wgsextract_cli.core.step_identity import file_fingerprint

from .library import file_stamp
from .library_lineage import LibraryIdentity, PathResolver, record_identity
from .request_errors import RequestError
from .transport import (
    CoverageBandRow,
    CoverageBands,
    CoverageChromosome,
    CoverageOutcome,
    CoverageSummary,
    Job,
    LibraryFile,
    LibraryPerson,
    LibrarySex,
)

COVERAGE = "qc/coverage"
DETECT_SEX = "library/facts/detect-sex"
OPERATIONS = {COVERAGE}
SEX_OPERATIONS = {DETECT_SEX}
_DIGEST = re.compile(r"wgse-fp1:[0-9a-f]{64}")
_MAX_BANDS_BYTES = 1 << 20
_MAX_ROWS = 2048
_BANDS = ("0", "1-3", "4-7", "8+")
_MIN_SEX_INFERENCE_VERSION = 7
_SUPPORTED_SEX_VALUES = frozenset({"Male", "Female"})
_SUPPORTED_SEX_CONFIDENCES = frozenset({"high", "medium"})


class Source(NamedTuple):
    identity: LibraryIdentity
    digest: str


def _number(value: object, maximum: float = math.inf) -> float | None:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and 0 <= number <= maximum else None


def _percent(value: object) -> float | None:
    if isinstance(value, str):
        value = value.removeprefix("~").strip().removesuffix("%").strip()
    return _number(value, 100)


def _name(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable()


def _data(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _sex_evidence(
    metrics: Mapping[str, object], details: Mapping[str, object]
) -> LibrarySex | None:
    """Extract verified, non-stale observed sex evidence (Male/Female, medium/high)."""
    version = details.get("sex_inference_version")
    if version is not None:
        if (
            isinstance(version, bool)
            or not isinstance(version, int)
            or version < _MIN_SEX_INFERENCE_VERSION
        ):
            return None

    call_sex: str | None = None
    call_method: str | None = None
    call_conf: str | None = None
    raw_call = details.get("sex_call")
    if isinstance(raw_call, list) and len(raw_call) == 3:
        if all(isinstance(part, str) for part in raw_call):
            call_sex, call_method, call_conf = raw_call

    raw_metric_sex = metrics.get("sex")
    metric_sex = raw_metric_sex if isinstance(raw_metric_sex, str) else None
    raw_metric_method = metrics.get("sex_method")
    metric_method = raw_metric_method if isinstance(raw_metric_method, str) else None
    raw_metric_conf = metrics.get("sex_confidence")
    metric_conf = raw_metric_conf if isinstance(raw_metric_conf, str) else None

    if metric_sex is not None and call_sex is not None and metric_sex != call_sex:
        return None
    sex = metric_sex if metric_sex is not None else call_sex
    if sex not in _SUPPORTED_SEX_VALUES:
        return None

    if metric_conf is not None and call_conf is not None and metric_conf != call_conf:
        return None
    confidence = metric_conf if metric_conf is not None else call_conf
    if confidence not in _SUPPORTED_SEX_CONFIDENCES:
        return None

    method = (metric_method or call_method or _ALIGNMENT_METHOD).strip()
    method = _LEGACY_METHODS.get(method, method)
    if not _name(method) or method == SEX_MEASUREMENT_UNAVAILABLE:
        return None

    return LibrarySex(
        value=sex,
        method=method,
        confidence="high" if confidence == "high" else "medium",
        declared=False,
    )


class SexReceipt(NamedTuple):
    job_id: str
    finished: str
    source: Source
    evidence: LibrarySex
    input_signature: dict[str, int | str]


def _valid_input_signature(
    details: Mapping[str, object], *, size: int, digest: str
) -> dict[str, int | str] | None:
    raw = details.get("input_signature")
    if not isinstance(raw, dict):
        return None
    sig_size = raw.get("size")
    sig_mtime = raw.get("mtime_ns")
    sig_ctime = raw.get("ctime_ns")
    sig_dev = raw.get("device")
    sig_ino = raw.get("inode")
    sig_fp = raw.get("fingerprint")
    if (
        isinstance(sig_size, bool)
        or not isinstance(sig_size, int)
        or sig_size != size
        or isinstance(sig_mtime, bool)
        or not isinstance(sig_mtime, int)
        or isinstance(sig_ctime, bool)
        or not isinstance(sig_ctime, int)
        or isinstance(sig_dev, bool)
        or not isinstance(sig_dev, int)
        or isinstance(sig_ino, bool)
        or not isinstance(sig_ino, int)
        or not isinstance(sig_fp, str)
        or sig_fp != digest
    ):
        return None
    return {
        "size": sig_size,
        "mtime_ns": sig_mtime,
        "ctime_ns": sig_ctime,
        "device": sig_dev,
        "inode": sig_ino,
        "fingerprint": sig_fp,
    }


def sex_receipt(job: Job, resolve: PathResolver) -> SexReceipt | None:
    """Normalize a succeeded library/facts/detect-sex job with full input_signature."""
    job_id = job.get("id")
    if (
        not isinstance(job_id, str)
        or not job_id
        or job.get("op") != DETECT_SEX
        or job.get("status") != "succeeded"
    ):
        return None
    result = _data(job.get("result"))
    params = _data(job.get("params"))
    if result.get("status") != "ok":
        return None
    inputs = result.get("inputs")
    if not isinstance(inputs, list):
        return None
    sources = [record for record in map(_data, inputs) if record.get("role") == "input"]
    if len(sources) != 1:
        return None
    record = sources[0]
    source = record_identity(record, resolve)
    digest = record.get("fingerprint")
    requested = params.get("input")
    if (
        source is None
        or not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
        or not isinstance(requested, str)
        or resolve(requested, None) != source.path
    ):
        return None

    details = _data(result.get("details"))
    metrics = _data(result.get("metrics"))
    sig = _valid_input_signature(details, size=source.size, digest=digest)
    if sig is None:
        return None

    version = details.get("sex_inference_version")
    if version is not None and (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version < _MIN_SEX_INFERENCE_VERSION
    ):
        return None
    obs = _data(details.get("observed"))
    raw_val = obs.get("value")
    raw_method = obs.get("method")
    raw_conf = obs.get("confidence")
    if not isinstance(raw_val, str):
        if metrics.get("declared") is True:
            raw_val = metrics.get("observed_sex")
            raw_method = metrics.get("observed_sex_method")
            raw_conf = metrics.get("observed_sex_confidence")
        else:
            raw_val = metrics.get("sex")
            raw_method = metrics.get("sex_method")
            raw_conf = metrics.get("sex_confidence")
    if (
        not isinstance(raw_val, str)
        or raw_val not in _SUPPORTED_SEX_VALUES
        or not isinstance(raw_conf, str)
        or raw_conf not in _SUPPORTED_SEX_CONFIDENCES
    ):
        return None
    method = (
        raw_method
        if isinstance(raw_method, str) and raw_method.strip()
        else "recorded evidence"
    ).strip()
    method = _LEGACY_METHODS.get(method, method)
    if not _name(method) or method == SEX_MEASUREMENT_UNAVAILABLE:
        return None
    ev = LibrarySex(
        value=raw_val,
        method=method,
        confidence="high" if raw_conf == "high" else "medium",
        declared=False,
    )
    finished = job.get("finished")
    return SexReceipt(
        job_id=job["id"],
        finished=finished if isinstance(finished, str) else "",
        source=Source(source, digest),
        evidence=ev,
        input_signature=sig,
    )


def match_sex_receipts(
    jobs: Iterable[Job],
    locations: Mapping[str, Path],
    stamps: Mapping[str, tuple[int, ...]],
    resolve: PathResolver,
    *,
    verify_fingerprint: Callable[[Path], str | None] = file_fingerprint,
) -> dict[str, LibrarySex]:
    """Match visible library files against verified library/facts/detect-sex receipts
    requiring exact FileStamp identity (dev, ino, size, mtime_ns, ctime_ns)
    and live content fingerprint match."""
    by_path: dict[str, list[SexReceipt]] = {}
    for job in jobs:
        receipt = sex_receipt(job, resolve)
        if receipt is not None:
            by_path.setdefault(receipt.source.identity.path, []).append(receipt)
    if not by_path:
        return {}

    matched: dict[str, LibrarySex] = {}
    for file_id, path in locations.items():
        stamp = stamps.get(file_id)
        if stamp is None or len(stamp) < 5:
            continue
        resolved = resolve(str(path), None)
        if resolved is None:
            continue
        candidates = by_path.get(resolved)
        if not candidates:
            continue
        dev, ino, size, mtime_ns, ctime_ns = stamp[:5]
        stamp_matches = [
            cand
            for cand in candidates
            if cand.input_signature["size"] == size
            and cand.input_signature["mtime_ns"] == mtime_ns
            and cand.input_signature["ctime_ns"] == ctime_ns
            and cand.input_signature["device"] == dev
            and cand.input_signature["inode"] == ino
        ]
        if not stamp_matches:
            continue
        stamp_matches.sort(key=lambda c: (c.finished, c.job_id), reverse=True)
        try:
            before_info = path.lstat()
            if (
                not stat.S_ISREG(before_info.st_mode)
                or is_cloud_offline(before_info)
                or file_stamp(before_info) != stamp
            ):
                continue
            digest = verify_fingerprint(path)
            if not digest:
                continue
            after_info = path.lstat()
            if (
                not stat.S_ISREG(after_info.st_mode)
                or is_cloud_offline(after_info)
                or file_stamp(after_info) != stamp
            ):
                continue
        except OSError:
            continue
        for cand in stamp_matches:
            if (
                cand.source.digest == digest
                and cand.input_signature["fingerprint"] == digest
            ):
                matched[file_id] = cand.evidence
                break
    return matched


def build_sex_lookup(
    jobs_root: Path,
    resolve: PathResolver,
) -> Callable[
    [
        list[LibraryPerson],
        list[LibraryFile],
        dict[str, Path],
        dict[str, tuple[int, ...]],
    ],
    dict[str, LibrarySex],
]:
    """Return a reusable ``sex_lookup`` callback for ``scan_library()`` backed
    by saved job JSON files in ``jobs_root``."""

    def _lookup(
        _people: list[LibraryPerson],
        _unassigned: list[LibraryFile],
        locations: dict[str, Path],
        stamps: dict[str, tuple[int, ...]],
    ) -> dict[str, LibrarySex]:
        if not jobs_root.is_dir():
            return {}
        loaded: list[Job] = []
        for entry in jobs_root.iterdir():
            if not entry.is_file() or entry.suffix != ".json":
                continue
            try:
                raw = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if (
                isinstance(raw, dict)
                and raw.get("op") == DETECT_SEX
                and isinstance(raw.get("id"), str)
                and isinstance(raw.get("status"), str)
                and isinstance(raw.get("params"), dict)
                and isinstance(raw.get("result"), dict)
            ):
                loaded.append(raw)  # type: ignore[arg-type]
        return match_sex_receipts(loaded, locations, stamps, resolve)

    return _lookup


def _chromosomes(
    details: Mapping[str, object], sampled_depth: bool
) -> list[CoverageChromosome]:
    rows = details.get("chromosomes")
    precise = details.get("chromosome_depths")
    chromosomes: dict[str, CoverageChromosome] = {}
    if isinstance(rows, list):
        for entry in rows[:_MAX_ROWS]:
            row = _data(entry)
            name = row.get("Seq Name")
            if (
                not isinstance(name, str)
                or not _name(name)
                or name in {"Total", "Other", "*"}
            ):
                continue
            item: CoverageChromosome = {"name": name}
            if isinstance(precise, dict):
                depth = _number(precise.get(name))
            elif not sampled_depth:
                depth = _number(row.get("Map ARD"))
                # Legacy reports rounded the column to whole numbers.
                if depth == 0 and _number(row.get("# Segs Map")) != 0:
                    depth = None
            else:
                depth = None
            if depth is not None:
                item["depth"] = depth
            if (breadth := _percent(row.get("Breadth Coverage"))) is not None:
                item["breadth_pct"] = breadth
            if len(item) > 1:
                chromosomes[name] = item
    for name, value in _data(details.get("breadth")).items():
        if len(chromosomes) >= _MAX_ROWS:
            break
        if _name(name) and (breadth := _percent(value)) is not None:
            chromosomes.setdefault(name, {"name": name})["breadth_pct"] = breadth
    return list(chromosomes.values())


def coverage_receipt(
    job: Job, resolve: PathResolver
) -> tuple[Source, CoverageSummary] | None:
    """Normalize the job's structured result without reading file contents."""
    if (
        not isinstance(job.get("op"), str)
        or job.get("op") not in OPERATIONS
        or job.get("status") != "succeeded"
        or not isinstance(job.get("id"), str)
        or not job.get("id")
    ):
        return None
    result = _data(job.get("result"))
    params = _data(job.get("params"))
    if result.get("status") != "ok" or params.get("status") is True:
        return None
    inputs = result.get("inputs")
    if not isinstance(inputs, list):
        return None
    sources = [record for record in map(_data, inputs) if record.get("role") == "input"]
    if len(sources) != 1 or sources[0].get("kind") not in ("bam", "cram"):
        return None
    record = sources[0]
    source = record_identity(record, resolve)
    digest = record.get("fingerprint")
    requested = params.get("input")
    if (
        source is None
        or not isinstance(digest, str)
        or not _DIGEST.fullmatch(digest)
        or not isinstance(requested, str)
        or resolve(requested, None) != source.path
    ):
        return None

    details = _data(result.get("details"))
    region = details.get("region") or params.get("region")
    if region and (
        not isinstance(region, str) or not region.isprintable() or len(region) > 1024
    ):
        return None
    if (
        params.get("region")
        and details.get("region")
        and params["region"] != details["region"]
    ):
        return None
    sampled_breadth = params.get("quick") is True
    sampled_depth = details.get("depth_method") == DEPTH_SAMPLED
    scoped = bool(region or params.get("by"))
    summary: CoverageSummary = {
        "job_id": job["id"],
        "scope": "targets"
        if params.get("by")
        else "region"
        if region
        else "whole_file",
        "sampled": sampled_breadth or sampled_depth,
        "chromosomes": _chromosomes(details, sampled_depth),
    }
    if isinstance(region, str) and region:
        summary["region"] = region
    if isinstance(excluded := details.get("refined_ns"), bool):
        summary["n_gaps_excluded"] = excluded
    if any("breadth_pct" in row for row in summary["chromosomes"]):
        summary["breadth_method"] = "sampled_windows" if sampled_breadth else "exact"
    if not scoped:
        metrics = {**_data(details.get("metrics")), **_data(result.get("metrics"))}
        if (depth := _number(metrics.get("ard_mapped"))) is not None:
            summary["mean_depth"] = depth
            summary["depth_method"] = (
                "sampled_windows" if sampled_depth else "read_counts"
            )
        if (mapped := _number(metrics.get("reads_mapped_pct"), 100)) is not None:
            summary["mapped_pct"] = mapped
        if length := _number(metrics.get("avg_read_len", details.get("avg_read_len"))):
            summary["read_length"] = length
            if isinstance(
                paired := metrics.get("is_paired", details.get("is_paired")), bool
            ):
                summary["paired"] = paired
        if (sex_ev := _sex_evidence(metrics, details)) is not None:
            summary["sex_evidence"] = sex_ev
    return Source(source, digest), summary


def current_digest(identity: LibraryIdentity, resolve: PathResolver) -> str | None:
    path = Path(identity.path)
    if resolve(identity.path, None) != identity.path:
        return None
    try:
        info = path.lstat()
        stamp = file_stamp(info)
        if (
            not stat.S_ISREG(info.st_mode)
            or is_cloud_offline(info)
            or LibraryIdentity.from_stamp(path, stamp) != identity
        ):
            return None
        digest = file_fingerprint(path)
        return (
            digest
            if file_stamp(path.lstat()) == stamp
            and resolve(identity.path, None) == identity.path
            else None
        )
    except OSError:
        return None


def _bands_bytes(record: Mapping[str, object], resolve: PathResolver) -> bytes | None:
    identity = record_identity(record, resolve)
    digest = record.get("fingerprint")
    if (
        identity is None
        or not 0 < identity.size <= _MAX_BANDS_BYTES
        or not isinstance(digest, str)
    ):
        return None
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    path = Path(identity.path)
    if is_cloud_offline_path(path, follow_symlinks=False):
        return None
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        stamp = file_stamp(info)
        if (
            not stat.S_ISREG(info.st_mode)
            or LibraryIdentity.from_stamp(path, stamp) != identity
        ):
            return None
        content = stream.read(_MAX_BANDS_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (
            len(content) != identity.size
            or file_stamp(after) != stamp
            or after.st_ctime_ns != info.st_ctime_ns
            or file_stamp(path.lstat()) != stamp
            or resolve(identity.path, None) != identity.path
        ):
            return None
    computed = hashlib.sha256(f"wgse-fp1\0{identity.size}\0".encode() + content)
    return content if digest == f"wgse-fp1:{computed.hexdigest()}" else None


def parse_bands_bytes(contents: bytes, region: str | None) -> CoverageBands | None:
    try:
        table = csv.DictReader(
            (
                line
                for line in contents.decode("utf-8").splitlines()
                if line and not line.startswith("#")
            ),
            delimiter="\t",
        )
        rows: list[CoverageBandRow] = []
        names: set[str] = set()
        lengths: dict[str, int] = {}
        excluded = False
        for row in table:
            name = row.get("Seq Name", "")
            length = int(row["Model Len"])
            gaps = int(row["Model N Len"])
            fractions = [
                _number(row.get(f"Depth {band} fraction"), 1) for band in _BANDS
            ]
            if (
                not _name(name)
                or name in names
                or len(names) >= _MAX_ROWS
                or not 0 <= gaps <= length
                or any(value is None for value in fractions)
            ):
                return None
            names.add(name)
            lengths[name] = length
            excluded |= gaps > 0
            values = [value for value in fractions if value is not None]
            if length != gaps:
                if not math.isclose(sum(values), 1, abs_tol=1e-6):
                    return None
                rows.append({"name": name, "fractions": values})
        if region is not None:
            if len(names) != 1:
                return None
            if ":" in region:
                # An interval report's length is the selected span, not the contig length.
                contig, start, end = region_coordinates(region)
                target, *_ = resolved_region(contig, lengths)
                if end is not None and end - start + 1 < lengths[target]:
                    return None
            else:
                resolved_region(region, lengths)
        return {"n_gaps_excluded": excluded, "rows": rows} if names else None
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        return None


def _read_bands(
    record: Mapping[str, object], resolve: PathResolver, region: str | None
) -> CoverageBands | None:
    try:
        contents = _bands_bytes(record, resolve)
        if contents is None:
            return None
        return parse_bands_bytes(contents, region)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        return None


def coverage_outcome(job: Job, resolve: PathResolver) -> CoverageOutcome:
    receipt = coverage_receipt(job, resolve)
    if (
        receipt is None
        or current_digest(receipt[0].identity, resolve) != receipt[0].digest
    ):
        raise RequestError(
            409,
            "coverage_source_unverified",
            "The alignment for this result could not be verified.",
        )
    _, summary = receipt
    outcome: CoverageOutcome = {"summary": summary}
    params = job.get("params", {})
    if (
        job["op"] == COVERAGE
        and params.get("quick") is not True
        and (params.get("bins") is True or params.get("with_bins") is True)
        and not params.get("by")
    ):
        outputs = _data(job.get("result")).get("outputs")
        candidates = (
            [row for row in map(_data, outputs) if row.get("role") == "coverage_bins"]
            if isinstance(outputs, list)
            else []
        )
        if (
            len(candidates) == 1
            and candidates[0].get("kind") == "tsv"
            and _data(candidates[0].get("artifact")).get("retained") is not False
            and (bands := _read_bands(candidates[0], resolve, summary.get("region")))
            is not None
        ):
            outcome["bands"] = bands
        else:
            outcome["bands_unavailable"] = True
    return outcome
