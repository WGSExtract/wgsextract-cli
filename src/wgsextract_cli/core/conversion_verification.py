"""Verify lossless alignment conversions before allowing guarded source removal."""

from __future__ import annotations

import gzip
import logging
import os
import secrets
import subprocess
import sys
from contextlib import AbstractContextManager, nullcontext, suppress
from pathlib import Path
from struct import error as StructError
from typing import cast

from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core._context_executor import ContextThreadPoolExecutor
from wgsextract_cli.core._resource_budget import stage_thread_plan
from wgsextract_cli.core.alignment.bam_digest import (
    alignment_flags,
    samtools_checksum_supported,
    stream_checksum_and_sha256,
    stream_decoded_digest_and_sha256,
)
from wgsextract_cli.core.alignment.publication import (
    alignment_format,
    alignment_sidecars,
)
from wgsextract_cli.core.alignment.sambamba import run_sam_index
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.conversion_evidence import (
    ConversionEvidence,
    FileIdentity,
    checked_stat,
    fast_identity,
    identity,
    identity_matches,
    require_current,
)
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.operation_signals import cancel_event, checkpoint, report
from wgsextract_cli.core.ref_library.assets import header_sequences
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.thread_count import parse_thread_count
from wgsextract_cli.core.utils import UsageError, run_command


class _VerifiedConversion(ConversionEvidence):
    reference_files: list[FileIdentity]


def _verification_threads() -> int:
    threads: int | str | None = execution_context.current().compression_threads
    if threads is None:
        try:
            threads = parse_thread_count(settings.get("cpu_threads"))
        except ValueError:
            pass
    return max(1, stage_thread_plan(threads).compression)


def _evidence() -> dict[str, object]:
    evidence = execution_context.current().conversion_evidence
    if evidence is None:
        raise UsageError("This operation needs an eligible job from a live server.")
    return dict(evidence)


def verify(conversion_job_id: str) -> None:
    evidence = cast(ConversionEvidence, _evidence())
    verification = {
        **evidence,
        "conversion_job_id": conversion_job_id,
        "status": "failed",
        "removable": False,
    }
    result = current_result()
    result.set_details({"verification": verification})
    index = evidence["index"]
    files = [*evidence["source"], *evidence["outputs"], *([index] if index else [])]
    require_current(files, verify_fingerprint=True)
    if evidence["ineligible"]:
        verification["status"] = "not_equivalent"
        return
    (source,) = evidence["source"]
    (output,) = evidence["outputs"]
    src, dst = Path(source["path"]), Path(output["path"])
    if index is None or (source["device"], source["inode"]) == (
        output["device"],
        output["inode"],
    ):
        raise CodedError(
            "conversion_mismatch", "The conversion needs a distinct, indexed output."
        )
    src_fmt, dst_fmt = alignment_format(src), alignment_format(dst)
    if {src_fmt, dst_fmt} != {"bam", "cram"}:
        raise CodedError("conversion_mismatch", "Expected one BAM and one CRAM.")
    reference = evidence["reference"]
    if not reference:
        raise CodedError(
            "reference_mismatch",
            "Verification requires the local CRAM reference FASTA.",
        )
    ref = Path(reference)
    if ref.suffix.lower() not in {".fa", ".fasta", ".fna", ".gz", ".bgz", ".bgzf"}:
        raise CodedError("reference_mismatch", "Expected a local reference FASTA.")
    threads = _verification_threads()
    ref_files = _reference_files(ref)
    try:
        report("verify_header", "Checking alignment headers and the local reference.")
        run_command(["samtools", "quickcheck", "-v", "--", src, dst])
        bam, cram = (src, dst) if src_fmt == "bam" else (dst, src)
        _verify_headers(bam, cram, ref)
        report("verify_records", "Comparing every alignment record.")
        per_stream = max(1, threads // 2)
        if samtools_checksum_supported():
            with ContextThreadPoolExecutor(max_workers=2) as pool:
                src_future = pool.submit(
                    stream_checksum_and_sha256,
                    src,
                    ref if src_fmt == "cram" else None,
                    threads=per_stream,
                )
                dst_future = pool.submit(
                    stream_checksum_and_sha256,
                    dst,
                    ref if dst_fmt == "cram" else None,
                    stored_tags=True,
                    threads=per_stream,
                )
                src_digest, src_records, verified_src = src_future.result()
                dst_digest, dst_records, verified_dst = dst_future.result()
            if not identity_matches(verified_src, source):
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {src}",
                )
            if not identity_matches(verified_dst, output):
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {dst}",
                )
            if (src_digest, src_records) != (dst_digest, dst_records):
                raise CodedError(
                    "conversion_mismatch", "The decoded alignment records differ."
                )
            with ContextThreadPoolExecutor(max_workers=2) as pool:
                src_flags_future = pool.submit(
                    alignment_flags,
                    src,
                    ref if src_fmt == "cram" else None,
                    threads=per_stream,
                )
                dst_flags_future = pool.submit(
                    alignment_flags,
                    dst,
                    ref if dst_fmt == "cram" else None,
                    threads=per_stream,
                )
                src_flag_digest, src_flag_counts = src_flags_future.result()
                dst_flag_digest, dst_flag_counts = dst_flags_future.result()
            if (
                sum(src_flag_counts.values()) != src_records
                or sum(dst_flag_counts.values()) != dst_records
            ):
                raise CodedError(
                    "conversion_mismatch",
                    "The decoded alignment record counts differ.",
                )
            if (src_flag_digest, src_flag_counts) != (
                dst_flag_digest,
                dst_flag_counts,
            ):
                raise CodedError(
                    "conversion_mismatch", "The decoded alignment flags differ."
                )
            counts = dst_flag_counts
            record_count = src_records
        else:
            with ContextThreadPoolExecutor(max_workers=2) as pool:
                src_fallback_future = pool.submit(
                    stream_decoded_digest_and_sha256,
                    src,
                    ref if src_fmt == "cram" else None,
                    threads=per_stream,
                )
                dst_fallback_future = pool.submit(
                    stream_decoded_digest_and_sha256,
                    dst,
                    ref if dst_fmt == "cram" else None,
                    stored_tags=True,
                    threads=per_stream,
                )
                src_digest, src_counts, verified_src = src_fallback_future.result()
                dst_digest, dst_counts, verified_dst = dst_fallback_future.result()
            if not identity_matches(verified_src, source):
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {src}",
                )
            if not identity_matches(verified_dst, output):
                raise CodedError(
                    "conversion_changed",
                    f"File changed since conversion or verification: {dst}",
                )
            if (src_digest, src_counts) != (dst_digest, dst_counts):
                raise CodedError(
                    "conversion_mismatch", "The decoded alignment records differ."
                )
            counts = dst_counts
            record_count = sum(dst_counts.values())
        report("verify_index", "Checking the converted alignment index.")
        index_path = Path(index["path"])
        _check_index(dst, index_path, threads=str(threads))
        verified_index = identity(index_path)
        if not identity_matches(verified_index, index):
            raise CodedError(
                "conversion_changed",
                f"File changed since conversion or verification: {index_path}",
            )
    except (
        OSError,
        EOFError,
        subprocess.SubprocessError,
        StructError,
        ValueError,
    ) as exc:
        raise CodedError(
            "conversion_mismatch", f"Could not validate the conversion: {exc}"
        ) from exc
    verified_files = [verified_src, verified_dst, verified_index]
    require_current([*verified_files, *ref_files])
    verification.update(
        source=[verified_src],
        outputs=[verified_dst],
        index=verified_index,
        status="equivalent",
        removable=True,
        records=record_count,
        flag_counts={str(flag): count for flag, count in sorted(counts.items())},
        reference_files=ref_files,
    )


def _reference_file_identity(path: Path) -> FileIdentity:
    info = fast_identity(path)
    if sys.platform == "win32" and "change_time" not in info:
        return identity(path)
    return info


def _reference_files(ref: Path) -> list[FileIdentity]:
    fasta = _reference_file_identity(ref)
    with ref.open("rb") as stream:
        compressed = stream.read(2) == b"\x1f\x8b"
    files = [fasta, _reference_file_identity(Path(f"{ref}.fai"))]
    if compressed:
        files.append(_reference_file_identity(Path(f"{ref}.gzi")))
    return files


def _metadata(header: str) -> list[str]:
    return sorted(
        "\t".join((kind, *sorted(fields))) if kind != "@CO" else line
        for line in header.splitlines()
        for kind, *fields in [line.split("\t")]
        if kind not in {"@SQ", "@PG"}
    )


def _verify_headers(bam: Path, cram: Path, ref: Path) -> None:
    bam_header = run_command(
        ["samtools", "view", "-H", "--no-PG", "--", bam], capture_output=True
    ).stdout
    cram_header = run_command(
        ["samtools", "view", "-H", "--no-PG", "--", cram], capture_output=True
    ).stdout
    if _metadata(bam_header) != _metadata(cram_header) or not any(
        line.startswith("@HD\t") and "SO:coordinate" in line.split("\t")
        for line in bam_header.splitlines()
    ):
        raise CodedError(
            "conversion_mismatch",
            "Sort order, read groups or alignment header metadata differ.",
        )
    bam_sq, cram_sq = header_sequences(bam_header), header_sequences(cram_header)
    if not bam_sq or len(bam_sq) != len(cram_sq):
        raise CodedError(
            "reference_mismatch", "The BAM and CRAM sequence dictionaries differ."
        )
    # Compute M5s from the actual FASTA, not a possibly stale .dict.
    ref_sq = {
        row["SN"]: row
        for row in header_sequences(
            run_command(["samtools", "dict", "--", ref], capture_output=True).stdout
        )
    }
    for left, right in zip(bam_sq, cram_sq, strict=True):
        b_m5, c_m5 = left.pop("M5", "").lower(), right.pop("M5", "").lower()
        left.pop("UR", None)
        right.pop("UR", None)
        expected = ref_sq.get(right.get("SN", ""), {})
        if (
            left != right
            or not b_m5
            or b_m5 != c_m5
            or expected.get("LN") != right.get("LN")
            or expected.get("M5", "").lower() != c_m5
        ):
            raise CodedError(
                "reference_mismatch",
                "The alignment sequence dictionaries do not match the FASTA.",
            )


def _require_only_index(output: Path, index: Path) -> None:
    for other in alignment_sidecars(output):
        if other != index:
            with suppress(FileNotFoundError):
                other.lstat()
                raise CodedError(
                    "index_mismatch",
                    f"Another index could shadow the verified index: {other}",
                )


def _index_matches(index: Path, rebuilt: Path) -> bool:
    opener = gzip.open if index.suffix == ".crai" else open
    with opener(index, "rb") as actual, opener(rebuilt, "rb") as expected:
        while True:
            a, b = actual.read(1 << 20), expected.read(1 << 20)
            if a != b:
                return False
            if not a:
                return True


def _check_index(output: Path, index: Path, *, threads: str = "1") -> None:
    _require_only_index(output, index)
    with scratch_directory(output.parent, ".verify-index-") as work:
        rebuilt = Path(work) / index.name
        tool = run_sam_index(output, threads=threads, index=rebuilt)
        if _index_matches(index, rebuilt):
            logging.info(
                "The converted alignment index matches a fresh %s index.", tool
            )
            return
        checked = tool
        if tool == "sambamba":
            # Both tools can write valid BAIs with different bytes (e.g. gaps in
            # the linear index). Keep byte verification, checking both encodings.
            checkpoint()
            rebuilt.unlink()
            tool = run_sam_index(
                output, threads=threads, index=rebuilt, prefer_sambamba=False
            )
            if _index_matches(index, rebuilt):
                logging.info(
                    "The converted alignment index matches a fresh %s index.", tool
                )
                return
            checked += f" or {tool}"
        raise CodedError(
            "index_mismatch",
            f"The converted alignment index does not match a fresh {checked} index.",
        )


def _source_move_guard() -> AbstractContextManager[None]:
    guard = execution_context.current().source_move_guard
    return guard() if guard is not None else nullcontext()


def remove(verification_job_id: str, *, confirmed: bool) -> None:
    evidence = cast(_VerifiedConversion, _evidence())
    if not confirmed:
        raise UsageError("Confirm source removal explicitly.")
    (source,) = evidence["source"]
    (output,) = evidence["outputs"]
    index = evidence["index"]
    assert index is not None
    references = evidence["reference_files"]
    src, dst = Path(source["path"]), Path(output["path"])
    files = [source, output, index, *references]
    report("check_receipt", "Rechecking all verified files before moving the source.")
    require_current(files, verify_fingerprint=True)
    _require_only_index(dst, Path(index["path"]))
    recovery = src.parent / f".wgse-removed-{secrets.token_hex(8)}"
    target = recovery / src.name
    checkpoint()
    require_current(files)
    if not read_scope.may_follow(target):
        raise CodedError(
            "source_removal_failed", "The recovery location is not allowed."
        )
    try:
        with _source_move_guard():
            require_current(files)
            recovery.mkdir(mode=0o700)
            try:
                report("commit_removal", f"Moving the source to {target}.")
                checkpoint()
                if token := cancel_event():
                    token.commit()
                src.rename(target)
            except BaseException:
                with suppress(OSError):
                    recovery.rmdir()
                raise
    except OSError as exc:
        raise CodedError(
            "source_removal_failed", f"Could not move the source: {exc}"
        ) from exc
    result = current_result()
    result.set_details(
        {
            "removal": {
                "verification_job_id": verification_job_id,
                "source": source,
                "recovery_path": str(target),
            }
        }
    )
    report("source_moved", f"Source moved to {target}.")
    try:
        moved = checked_stat(target)
        if any(
            source.get(key) != moved.get(key)
            for key in ("inode", "device", "size", "mtime_ns")
        ):
            raise CodedError("conversion_changed", "Source changed while moving it.")
        require_current([output, index, *references])
        _require_only_index(dst, Path(index["path"]))
    except CodedError as exc:
        # Restore without overwriting a file another process placed at the old name.
        with suppress(OSError):
            os.link(target, src, follow_symlinks=False)
        raise CodedError(
            "source_removal_failed", f"{exc} The moved file is preserved at {target}."
        ) from exc
