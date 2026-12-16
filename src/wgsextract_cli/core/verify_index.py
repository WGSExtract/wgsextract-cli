"""Fast verification for BAM/CRAM and VCF/gVCF/BCF companion indexes.

Validates file integrity, index structure and offsets, contig consistency
against the file header, and bounded random-access seeks across up to three
contigs (first, middle, last). When valid and older than the main file,
optionally advances the index modification time without rebuilding it.
"""

from __future__ import annotations

import errno
import gzip
import os
import re
import subprocess
import tempfile
import time
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.alignment._index_sidecars import alignment_format
from wgsextract_cli.core.artifact_facts import (
    IndexProbeLimit,
    header_lengths,
    index_state,
)
from wgsextract_cli.core.artifact_records import index_paths
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.process_registry import (
    close_pipes,
    proc_registry,
    terminate_trees,
)
from wgsextract_cli.core.utils import popen, run_command
from wgsextract_cli.core.variant_integrity import variant_end_problem

_MAX_INDEX_INSPECT_BYTES = 64 << 20
_PROBE_RECORD_LIMIT = 10
_NEAR_END_WINDOW = 5_000_000
_CONTIG_ID_RE = re.compile(r"^##contig=<[^>]*\bID=([^,>]+)", re.MULTILINE)
_STALE_MTIME_WARNING = "index file is older than the data file"
_BROKEN_PIPE_HINTS = (
    "broken pipe",
    "epipe",
    "failed to write",
    "write failed",
    "error writing",
    "close failed",
)


@dataclass(frozen=True)
class IndexVerificationResult:
    """Outcome of verifying a companion index file."""

    valid: bool
    index_path: Path | None
    contigs_sampled: int
    timestamp_refreshed: bool
    reason: str | None = None


def _pick_sample_indices(count: int) -> list[int]:
    """Select up to 3 representative indices: first, middle, and last."""
    if count <= 0:
        return []
    if count <= 3:
        return list(range(count))
    return sorted({0, count // 2, count - 1})


def _htslib_error_lines(stderr_text: str, *, truncated_early: bool = False) -> str:
    """Return non-benign htslib diagnostic lines, filtering stale-mtime warnings."""
    errors: list[str] = []
    for raw in stderr_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        lower = line.lower()
        if _STALE_MTIME_WARNING in lower:
            continue
        if truncated_early and any(hint in lower for hint in _BROKEN_PIPE_HINTS):
            continue
        errors.append(line)
    return "\n".join(errors)


def _format_sam_region(
    contig: str, start: int | None = None, end: int | None = None
) -> str:
    escaped = f"{{{contig}}}" if ":" in contig else contig
    if start is not None and end is not None:
        return f"{escaped}:{start}-{end}"
    return escaped


def _probe_records(
    cmd: Sequence[str],
    *,
    contig_col: int,
    pos_col: int,
    expected_contig: str,
    max_records: int = _PROBE_RECORD_LIMIT,
    require_record: bool = True,
) -> tuple[bool, str | None, int | None]:
    """Stream up to ``max_records`` records from an indexed region query."""
    records = 0
    first_pos: int | None = None
    truncated_early = False
    with tempfile.SpooledTemporaryFile(max_size=65536) as stderr_file:
        proc = popen(cmd, stdout=subprocess.PIPE, stderr=stderr_file, text=True)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if not line or line.startswith(("#", "@")):
                    continue
                fields = line.rstrip("\r\n").split("\t")
                if len(fields) <= max(contig_col, pos_col):
                    return (
                        False,
                        "Unexpected malformed record during index probe.",
                        first_pos,
                    )
                rec_contig = fields[contig_col]
                if rec_contig != expected_contig:
                    return (
                        False,
                        f"Index seek for {expected_contig} returned a record on {rec_contig}.",
                        first_pos,
                    )
                if first_pos is None:
                    try:
                        first_pos = int(fields[pos_col])
                    except ValueError:
                        first_pos = None
                records += 1
                if records >= max_records:
                    truncated_early = True
                    break
            proc.stdout.close()
            if truncated_early and proc.poll() is None:
                terminate_trees([proc])
            returncode = proc.wait(timeout=15)
        except BaseException:
            terminate_trees([proc])
            raise
        finally:
            close_pipes(proc)
            proc_registry.unregister_process(" ".join(cmd), proc)
        stderr_file.seek(0)
        stderr_text = stderr_file.read().decode("utf-8", errors="replace").strip()

    error_lines = _htslib_error_lines(stderr_text, truncated_early=truncated_early)
    if error_lines:
        return False, error_lines, first_pos
    if not truncated_early and returncode != 0:
        return False, stderr_text or f"Tool exited with status {returncode}.", first_pos
    if require_record and records == 0:
        return (
            False,
            f"Index reported records on {expected_contig}, but random-access query returned none.",
            first_pos,
        )
    return True, None, first_pos


def _refresh_index_mtime(
    main_path: Path, index_path: Path, *, touch: bool
) -> tuple[bool, str | None]:
    """Advance ``index_path`` mtime past ``main_path`` when stale and permitted."""
    try:
        main_stat = main_path.stat()
        index_stat = index_path.stat()
    except OSError as exc:
        return False, f"Could not inspect timestamps: {exc}"
    if index_stat.st_mtime_ns >= main_stat.st_mtime_ns or not touch:
        return False, None

    now_ns = time.time_ns()
    target_ns = (
        now_ns
        if now_ns >= main_stat.st_mtime_ns
        else main_stat.st_mtime_ns + 1_000_000_000
    )
    try:
        os.utime(index_path, ns=(index_stat.st_atime_ns, target_ns))
        # Handle coarse-resolution filesystems that truncate sub-second mtimes.
        if index_path.stat().st_mtime_ns < main_stat.st_mtime_ns:
            os.utime(
                index_path,
                ns=(index_stat.st_atime_ns, main_stat.st_mtime_ns + 1_000_000_000),
            )
    except PermissionError:
        return (
            False,
            "Index is valid, but its timestamp could not be updated "
            "(read-only filesystem or permission denied).",
        )
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return (
                False,
                "Index is valid, but its timestamp could not be updated "
                "(read-only filesystem or permission denied).",
            )
        return False, f"Index is valid, but updating its timestamp failed: {exc}"
    return True, None


def _parse_crai_contigs(
    crai_path: Path,
    cram_size: int,
    header_contigs: Sequence[str],
) -> tuple[dict[int, tuple[tuple[int, int], tuple[int, int]]] | None, str | None]:
    """Validate every CRAI row and collect first/last slice intervals per contig."""
    try:
        with crai_path.open("rb") as raw:
            compressed = raw.read(2) == b"\x1f\x8b"
        if compressed:
            with gzip.open(
                crai_path, "rt", encoding="ascii", errors="strict"
            ) as handle:
                lines = handle.read().splitlines()
        else:
            text = crai_path.read_text(encoding="ascii", errors="strict")
            if not text:
                return None, "CRAM index is empty or corrupt."
            lines = text.splitlines()
    except (OSError, EOFError, UnicodeDecodeError, zlib.error) as exc:
        return None, f"Could not read CRAM index: {exc}"

    slices: dict[int, tuple[tuple[int, int], tuple[int, int]]] = {}
    contig_count = len(header_contigs)
    for line in lines:
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 6:
            return None, "CRAM index has a malformed row."
        try:
            ref_id, start, span, container, offset, length = (int(p) for p in parts)
        except ValueError:
            return None, "CRAM index contains non-numeric coordinates."
        if ref_id < -1 or ref_id >= contig_count:
            return (
                None,
                f"CRAM index references contig id {ref_id} outside the file header.",
            )
        if min(container, offset, length) < 0:
            return None, "CRAM index contains negative offsets."
        if container + offset + length > cram_size:
            return None, "CRAM index points past the end of the CRAM file."
        if ref_id >= 0:
            interval_start = max(1, start)
            interval_end = max(interval_start, interval_start + max(span, 1) - 1)
            interval = (interval_start, interval_end)
            if ref_id not in slices:
                slices[ref_id] = (interval, interval)
            else:
                slices[ref_id] = (slices[ref_id][0], interval)
    return slices, None


def verify_alignment_index(
    path: Path, *, touch: bool = True
) -> IndexVerificationResult:
    """Verify an existing BAM/CRAM companion index without rebuilding it."""
    fmt = alignment_format(path)
    if fmt is None:
        suffix = path.suffix.lower()
        fmt = "cram" if suffix == ".cram" else "bam"

    candidates = index_paths(path, fmt)
    if not candidates:
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index file is missing.",
        )
    index_path = Path(candidates[0])
    try:
        with index_path.open("rb") as probe:
            probe.read(1)
    except OSError as exc:
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=f"Index file is not readable: {exc}",
        )

    # 1. Confirm main alignment EOF and header via samtools quickcheck.
    qc = run_command(
        ["samtools", "quickcheck", "-v", "--", str(path)],
        capture_output=True,
        check=False,
    )
    if qc.returncode != 0:
        detail = (qc.stderr or qc.stdout or "").strip()
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=detail or "Alignment file failed samtools quickcheck.",
        )

    # 2. Read alignment header (works for CRAM without needing the reference).
    hdr_run = run_command(
        ["samtools", "view", "-H", "--no-PG", "--", str(path)],
        capture_output=True,
        check=False,
    )
    if hdr_run.returncode != 0 or not hdr_run.stdout.strip():
        detail = (hdr_run.stderr or hdr_run.stdout or "").strip()
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=detail or "Could not read alignment header.",
        )
    header = hdr_run.stdout
    sq_lengths = header_lengths(header)
    header_contigs = list(sq_lengths.keys())

    # 3. Structural check on index binary offsets and contig count.
    try:
        state = index_state(path, fmt, header, max_bytes=_MAX_INDEX_INSPECT_BYTES)
    except IndexProbeLimit:
        state = None
    if state is not None and state.state != "ready":
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index offsets or contig table do not match the alignment file.",
        )

    contigs_sampled = 0
    if fmt == "cram":
        # Avoid samtools idxstats on CRAM (it decodes every container).
        # Parse the CRAI directly and probe sampled slices without needing FASTA.
        cram_size = path.stat().st_size
        crai_slices, crai_err = _parse_crai_contigs(
            index_path, cram_size, header_contigs
        )
        if crai_err is not None or crai_slices is None:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=crai_err or "CRAM index is invalid.",
            )
        non_empty_ids = list(crai_slices.keys())
        sample_ids = [
            non_empty_ids[i] for i in _pick_sample_indices(len(non_empty_ids))
        ]
        cram_opts = [
            "--input-fmt-option",
            "required_fields=0x001f",
            "--input-fmt-option",
            "ignore_md5=1",
        ]
        for ref_id in sample_ids:
            contig = header_contigs[ref_id]
            first_interval, last_interval = crai_slices[ref_id]
            intervals = (
                [first_interval]
                if first_interval == last_interval
                else [first_interval, last_interval]
            )
            for start, end in intervals:
                region = _format_sam_region(contig, start, end)
                ok, err, _ = _probe_records(
                    ["samtools", "view", *cram_opts, "--", str(path), region],
                    contig_col=2,
                    pos_col=3,
                    expected_contig=contig,
                    require_record=True,
                )
                if not ok:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        reason=err or f"CRAM random-access probe failed on {region}.",
                    )
            contigs_sampled += 1
    else:
        # BAM: samtools idxstats reads the index directly and validates contig list.
        idx_run = run_command(
            ["samtools", "idxstats", "--", str(path)],
            capture_output=True,
            check=False,
        )
        idx_err = _htslib_error_lines(idx_run.stderr or "")
        if idx_run.returncode != 0 or idx_err:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=idx_err
                or (idx_run.stderr or idx_run.stdout or "").strip()
                or "samtools idxstats failed.",
            )
        idx_contigs: list[str] = []
        non_empty: list[tuple[str, int]] = []
        for raw in idx_run.stdout.splitlines():
            parts = raw.split("\t")
            if len(parts) != 4:
                continue
            contig, length_s, mapped_s, _ = parts
            if contig == "*":
                continue
            idx_contigs.append(contig)
            try:
                length = int(length_s)
                mapped = int(mapped_s)
            except ValueError:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=0,
                    timestamp_refreshed=False,
                    reason="Malformed idxstats output.",
                )
            if mapped > 0:
                non_empty.append((contig, length))
        if header_contigs and idx_contigs != header_contigs:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason="Index contig list does not match the BAM header.",
            )
        sampled = [non_empty[i] for i in _pick_sample_indices(len(non_empty))]
        for contig, length in sampled:
            ok, err, first_pos = _probe_records(
                [
                    "samtools",
                    "view",
                    "--",
                    str(path),
                    _format_sam_region(contig),
                ],
                contig_col=2,
                pos_col=3,
                expected_contig=contig,
                require_record=True,
            )
            if not ok:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=contigs_sampled,
                    timestamp_refreshed=False,
                    reason=err or f"BAM random-access probe failed on {contig}.",
                )
            # Also probe near the end of the contig to exercise tail BGZF offsets.
            if length > 0 and (
                first_pos is None or length > first_pos + _PROBE_RECORD_LIMIT
            ):
                tail_start = max(1, length - _NEAR_END_WINDOW)
                tail_region = _format_sam_region(contig, tail_start, length)
                tail_ok, tail_err, _ = _probe_records(
                    ["samtools", "view", "--", str(path), tail_region],
                    contig_col=2,
                    pos_col=3,
                    expected_contig=contig,
                    require_record=False,
                )
                if not tail_ok:
                    return IndexVerificationResult(
                        valid=False,
                        index_path=index_path,
                        contigs_sampled=contigs_sampled,
                        timestamp_refreshed=False,
                        reason=tail_err
                        or f"BAM tail random-access probe failed on {tail_region}.",
                    )
            contigs_sampled += 1

    refreshed, refresh_note = _refresh_index_mtime(path, index_path, touch=touch)
    return IndexVerificationResult(
        valid=True,
        index_path=index_path,
        contigs_sampled=contigs_sampled,
        timestamp_refreshed=refreshed,
        reason=refresh_note,
    )


def verify_variant_index(
    path: Path, *, compression: str, touch: bool = True
) -> IndexVerificationResult:
    """Verify an existing VCF/gVCF/BCF companion index without rebuilding it."""
    if compression in ("plain", "gzip"):
        kind_desc = "uncompressed" if compression == "plain" else "gzip, not BGZF"
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=f"{path.name} is {kind_desc} and cannot use an index.",
        )

    kind = "bcf" if compression == "bcf" else "vcf"
    candidates = index_paths(path, kind)
    if not candidates:
        return IndexVerificationResult(
            valid=False,
            index_path=None,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index file is missing.",
        )
    index_path = Path(candidates[0])
    try:
        with index_path.open("rb") as probe:
            probe.read(1)
    except OSError as exc:
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=f"Index file is not readable: {exc}",
        )

    # 1. Confirm BGZF structure and clean EOF / last record integrity.
    if not is_bgzf(str(path)):
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="File is not valid BGZF.",
        )
    if end_problem := variant_end_problem(path, vcf=kind != "bcf"):
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=end_problem.message,
        )

    # 2. Validate header integrity via bcftools view -h.
    hdr_run = run_command(
        ["bcftools", "view", "-h", "--no-version", "--", str(path)],
        capture_output=True,
        check=False,
    )
    hdr_err = _htslib_error_lines(hdr_run.stderr or "")
    if hdr_run.returncode != 0 or hdr_err or not hdr_run.stdout.strip():
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=hdr_err
            or (hdr_run.stderr or hdr_run.stdout or "").strip()
            or "Could not read variant file header.",
        )
    header = hdr_run.stdout
    sq_lengths = header_lengths(header)
    declared_contigs = set(sq_lengths) | set(_CONTIG_ID_RE.findall(header))

    # 3. Structural check on index binary offsets and contig table.
    try:
        state = index_state(path, kind, header, max_bytes=_MAX_INDEX_INSPECT_BYTES)
    except IndexProbeLimit:
        state = None
    if state is not None and state.state != "ready":
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason="Index offsets or contigs do not match the variant file.",
        )

    # 4. List indexed contigs and record counts via bcftools index -s.
    stats_run = run_command(
        ["bcftools", "index", "-s", "--", str(path)],
        capture_output=True,
        check=False,
    )
    stats_err = _htslib_error_lines(stats_run.stderr or "")
    if stats_run.returncode != 0 or stats_err:
        return IndexVerificationResult(
            valid=False,
            index_path=index_path,
            contigs_sampled=0,
            timestamp_refreshed=False,
            reason=stats_err
            or (stats_run.stderr or stats_run.stdout or "").strip()
            or "bcftools index -s failed.",
        )

    indexed_contigs: list[tuple[str, int, int | None]] = []
    for raw in stats_run.stdout.splitlines():
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        contig = parts[0]
        if declared_contigs and contig not in declared_contigs:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=0,
                timestamp_refreshed=False,
                reason=f"Index contains contig {contig!r} not declared in the file header.",
            )
        length = int(parts[1]) if parts[1].isdigit() else sq_lengths.get(contig, 0)
        count = int(parts[2]) if parts[2].isdigit() else None
        if count is None or count > 0:
            indexed_contigs.append((contig, length, count))

    # 5. Probe up to 3 indexed contigs (first, middle, last) via random access.
    sampled = [indexed_contigs[i] for i in _pick_sample_indices(len(indexed_contigs))]
    contigs_sampled = 0
    for idx_in_sample, (contig, length, count) in enumerate(sampled):
        ok, err, first_pos = _probe_records(
            ["bcftools", "view", "-H", "--", str(path), contig],
            contig_col=0,
            pos_col=1,
            expected_contig=contig,
            require_record=(count is not None and count > 0),
        )
        if not ok:
            return IndexVerificationResult(
                valid=False,
                index_path=index_path,
                contigs_sampled=contigs_sampled,
                timestamp_refreshed=False,
                reason=err or f"Variant random-access probe failed on {contig}.",
            )
        # On the last sampled contig, also probe near the tail of the contig.
        if (
            idx_in_sample == len(sampled) - 1
            and length > 0
            and (first_pos is None or length > first_pos + _PROBE_RECORD_LIMIT)
        ):
            tail_start = max(1, length - _NEAR_END_WINDOW)
            tail_region = f"{contig}:{tail_start}-{length}"
            tail_ok, tail_err, _ = _probe_records(
                ["bcftools", "view", "-H", "--", str(path), tail_region],
                contig_col=0,
                pos_col=1,
                expected_contig=contig,
                require_record=False,
            )
            if not tail_ok:
                return IndexVerificationResult(
                    valid=False,
                    index_path=index_path,
                    contigs_sampled=contigs_sampled,
                    timestamp_refreshed=False,
                    reason=tail_err
                    or f"Variant tail random-access probe failed on {tail_region}.",
                )
        contigs_sampled += 1

    refreshed, refresh_note = _refresh_index_mtime(path, index_path, touch=touch)
    return IndexVerificationResult(
        valid=True,
        index_path=index_path,
        contigs_sampled=contigs_sampled,
        timestamp_refreshed=refreshed,
        reason=refresh_note,
    )
