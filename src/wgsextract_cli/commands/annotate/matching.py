"""Reference-normalized allele matching and phase-supported ClinVar MNVs."""

__lazy_modules__ = ["sqlite3"]

import errno
import gzip
import hashlib
import json
import os
import sqlite3
import stat
import sys
from bisect import bisect_right
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from pathlib import Path
from threading import Event
from urllib.parse import quote

from wgsextract_cli.commands.annotate.resource_ref_check import (
    check_annotation_build_concordance,
    check_contig_lengths,
    check_table_build,
    record_count,
    ref_mismatch_warning,
    reference_lengths,
    warn_skipped_contigs,
)
from wgsextract_cli.core import clinical_evidence as ce
from wgsextract_cli.core import variant_confidence as vc
from wgsextract_cli.core._resource_budget import bcftools_thread_args
from wgsextract_cli.core.conversion_evidence import fd_change_time
from wgsextract_cli.core.csq_alleles import split_origin
from wgsextract_cli.core.dependency_checks import bcftools_at_least, get_tool_version
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.imputed_vcf import IMPUTED_TAG
from wgsextract_cli.core.paths import same_stat_file, stat_identity_time_ns
from wgsextract_cli.core.results import ResultWarning, current_result, warn
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline
from wgsextract_cli.core.variant_confidence import SPLIT_TAG
from wgsextract_cli.core.variant_depths import ad_total_header, preserve_ad_total
from wgsextract_cli.core.variant_files import (
    chromosome_rename_mapping,
    ensure_vcf_indexed,
    is_vcf_path,
    match_chromosome_name,
    normalize_vcf_chromosomes,
    vcf_chromosomes,
    vcf_text_path,
)
from wgsextract_cli.core.variant_table import parse_header
from wgsextract_cli.core.vcf_output import _UPPERCASE

from .matching_tables import select_snv_rows, write_table

# Retain the former name for pickle compatibility.
_bcftools_at_least = bcftools_at_least

_CLINICAL_TAGS = (ce.IDENTITY, ce.STARS, ce.TIER, ce.GERMLINE)
_REF_BLOCK_ALTS = frozenset({".", "<NON_REF>", "<*>"})
_NORMALIZED_QUERY_SCHEMA = 2
_NORMALIZED_QUERY_CACHE_LIMIT = 512


def _write_vcf(
    source: str,
    emit: Callable[[str], int],
    text: str,
    contigs: Sequence[str],
    clinical: bool,
    allowed: set[str] | None = None,
    incompatible_mito: set[str] | None = None,
    *,
    stop: Event | None = None,
) -> tuple[int, bool]:
    """Rewrite a plain or BGZF VCF for normalization."""
    if clinical:
        text = "\n".join(
            line
            for line in text.splitlines()
            if not line.startswith(
                tuple(f"##INFO=<ID={tag}," for tag in _CLINICAL_TAGS)
            )
        )
    header = parse_header(text.splitlines())
    info_numbers = header.info_number
    definitions = (
        {}
        if allowed is not None
        else {ce.ORIGIN: "Original record and sample fields (URL-encoded JSON)"}
    )
    if clinical:
        definitions.update(
            {
                ce.IDENTITY: "ClinVar resource record ID",
                ce.STARS: "ClinVar review stars; not sequencing confidence",
                ce.TIER: "ClinVar review tier; not sequencing confidence",
                ce.GERMLINE: "Allele-bound ClinVar germline aggregate",
            }
        )
    records_written = 0
    has_multiallelic = False
    for line in text.splitlines():
        if line.startswith("#CHROM"):
            if allowed is None and header.samples:
                emit(ad_total_header(header.format_number))
            for contig in contigs:
                if (
                    f"##contig=<ID={contig}," not in text
                    and f"##contig=<ID={contig}>" not in text
                ):
                    emit(f"##contig=<ID={contig}>\n")
            for tag, description in definitions.items():
                if f"##INFO=<ID={tag}," not in text:
                    kind = "Integer" if tag == ce.STARS else "String"
                    number = "A" if tag in {ce.STARS, ce.TIER, ce.GERMLINE} else "1"
                    emit(
                        f"##INFO=<ID={tag},Number={number},Type={kind},"
                        f'Description="{description}">\n'
                    )
        emit(line + "\n")
    skipped = set()
    skipped_count = 0
    mito_count = 0
    opener = gzip.open if source.lower().endswith((".gz", ".bgz")) else open
    with opener(source, "rt", encoding="utf-8") as records:
        for line in records:
            if stop is not None and stop.is_set():
                return records_written, has_multiallelic
            if line.startswith("#"):
                continue
            if allowed is None and not clinical:
                prefix = line.split("\t", 5)
                if len(prefix) >= 5 and prefix[4].rstrip("\r\n") in _REF_BLOCK_ALTS:
                    records_written += 1
                    emit(line if line.endswith("\n") else line + "\n")
                    continue
            fields = line.rstrip().split("\t")
            if allowed is not None and fields[0] not in allowed:
                if fields[0] in (incompatible_mito or set()):
                    mito_count += 1
                    continue
                skipped.add(fields[0])
                skipped_count += 1
                continue
            records_written += 1
            has_multiallelic |= "," in fields[4]
            info = dict(item.partition("=")[::2] for item in fields[7].split(";"))
            if clinical:
                for tag in _CLINICAL_TAGS:
                    info.pop(tag, None)
                evidence_rows = []
                alts = fields[4].split(",")
                origin = split_origin(info.get(SPLIT_TAG))
                can_bind = (
                    len(alts) == 1
                    and ce.ORIGIN not in info
                    and (
                        SPLIT_TAG not in info
                        or (origin is not None and len(origin[1]) == 1)
                    )
                )
                for allele in range(len(alts)):
                    per_allele = dict(info)
                    for key in ("CLNREVSTAT", "CLNSIG", "CLNSIGCONF"):
                        field_number = info_numbers.get(key)
                        if field_number in {"A", "R"} and key in info:
                            values = info[key].split(",")
                            index = allele + (field_number == "R")
                            per_allele[key] = (
                                values[index] if index < len(values) else "."
                            )
                    evidence_rows.append(ce.review_evidence(per_allele))
                    if (
                        can_bind
                        and (significance := per_allele.get("CLNSIG"))
                        and significance != "."
                        and "," not in significance
                    ):
                        info[ce.GERMLINE] = significance
                info[ce.IDENTITY] = fields[2]
                if any(e["stars"] is not None for e in evidence_rows):
                    info[ce.STARS] = ",".join(
                        str(e["stars"]) if e["stars"] is not None else "."
                        for e in evidence_rows
                    )
                info[ce.TIER] = ",".join(
                    str(e["review_tier"]).replace(" ", "_").replace(",", "")
                    for e in evidence_rows
                )
            elif (
                allowed is None and ce.ORIGIN not in info and ce.COMPONENTS not in info
            ):
                # Composed calls already carry provenance for their observed components.
                info.setdefault(
                    ce.ORIGIN,
                    quote(
                        json.dumps(
                            {
                                "chrom": fields[0],
                                "pos": int(fields[1]),
                                "ref": fields[3],
                                "alt": fields[4],
                                "format": fields[8] if len(fields) > 8 else None,
                                "samples": fields[9:],
                            },
                            separators=(",", ":"),
                        ),
                        safe="",
                    ),
                )
            info.pop(".", None)
            fields[7] = ";".join(f"{k}={v}" if v else k for k, v in info.items()) or "."
            if allowed is None and "AD" in header.format_number:
                preserve_ad_total(fields)
            emit("\t".join(fields) + "\n")
    warn_skipped_contigs(skipped, skipped_count)
    if mito_count:
        warn(
            "annotation_mito_reference_incompatible",
            "Excluded resource mitochondrial records: UCSC hg19 Yoruba chrM and GRCh37 rCRS MT are incompatible. Autosomal records remain validated.",
            count=mito_count,
        )
    return records_written, has_multiallelic


def _sort_command(
    source: str,
    output: str,
    work: str,
    *,
    threads: int | str = 1,
    write_index: bool = False,
) -> list[str]:
    sort_dir = str(Path(work, "sort"))
    cmd = ["bcftools", "sort"]
    if int(threads) > 1 and bcftools_at_least(1, 25):
        cmd.extend(bcftools_thread_args(threads))
    cmd.extend(["-T", sort_dir, "-Oz"])
    if write_index and bcftools_at_least(1, 19):
        cmd.append("-W")
    cmd.extend(["-o", output, source])
    return cmd


def _normalized_query_file_identity(name: str) -> tuple[object, ...] | None:
    try:
        path = Path(name).resolve(strict=True)
        lstat_info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(lstat_info.st_mode) or not lstat_info.st_ino:
        return None
    change_time: int | None = None
    if sys.platform == "win32":
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            fd = os.open(path, flags)
        except OSError:
            return None
        try:
            opened = os.fstat(fd)
            if (
                not stat.S_ISREG(opened.st_mode)
                or not opened.st_ino
                or not same_stat_file(lstat_info, opened)
            ):
                return None
            change_time = fd_change_time(fd)
            if change_time is None:
                return None
            after = os.fstat(fd)
            if not same_stat_file(opened, after) or fd_change_time(fd) != change_time:
                return None
            st = opened
        except OSError:
            return None
        finally:
            os.close(fd)
    else:
        st = lstat_info
    return (
        str(path),
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        stat_identity_time_ns(st),
        change_time,
    )


def _normalized_query_marker(vcf: str, reference: str) -> Path | None:
    identity = []
    for name in (vcf, reference, reference + ".fai"):
        item = _normalized_query_file_identity(name)
        if item is None:
            return None
        identity.append(item)
    version = (get_tool_version("bcftools") or "").splitlines()[0:1]
    digest = hashlib.sha256(
        json.dumps(
            [_NORMALIZED_QUERY_SCHEMA, identity, version],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return wgsextract_cache_root() / "normalized-queries" / f"{digest}.ok"


def is_query_normalized(vcf: str, reference: str) -> bool:
    """Whether ``vcf`` was already normalized against ``reference``."""
    marker = _normalized_query_marker(vcf, reference)
    return marker is not None and marker.is_file()


def mark_query_normalized(vcf: str, reference: str) -> None:
    """Record that ``vcf`` is already split, left-aligned, uppercased and sorted
    against ``reference`` so subsequent annotators in a chain skip re-normalizing."""
    marker = _normalized_query_marker(vcf, reference)
    if marker is None:
        return
    with suppress(OSError):
        cache_dir = marker.parent
        cache_dir.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=True)
        entries = list(cache_dir.glob("*.ok"))
        if len(entries) > _NORMALIZED_QUERY_CACHE_LIMIT:
            entries.sort(key=lambda p: p.stat().st_mtime_ns)
            for stale in entries[: len(entries) // 2]:
                stale.unlink(missing_ok=True)


def _reuse_normalized_query(source: str, reference: str, work: str) -> str:
    lengths = reference_lengths(reference)
    header = run_command(["bcftools", "view", "-h", source], capture_output=True).stdout
    check_contig_lengths(header, lengths, is_resource=False)
    renamed = normalize_vcf_chromosomes(source, lengths, work)
    ensure_vcf_indexed(renamed)
    return renamed


def _normalize_query(
    source: str, reference: str, work: str, *, threads: int | str = 1
) -> str:
    lengths = reference_lengths(reference)
    source = vcf_text_path(source, Path(work, "query-input.vcf.gz"))
    header = run_command(["bcftools", "view", "-h", source], capture_output=True).stdout
    check_contig_lengths(header, lengths, is_resource=False)
    contigs = vcf_chromosomes(source)
    output = str(Path(work, "query.vcf.gz"))
    stages: list[list[str]] = []
    mapping = chromosome_rename_mapping(contigs, lengths)
    if mapping:
        rename_path = Path(work, "query-chromosomes.txt")
        rename_path.write_text(
            "".join(f"{a}\t{b}\n" for a, b in mapping),
            encoding="utf-8",
            newline="\n",
        )
        stages.append(
            ["bcftools", "annotate", "--rename-chrs", str(rename_path), "-Ou", "-"]
        )
    stages.append(
        ["bcftools", "norm", "-m", "-any", "--old-rec-tag", SPLIT_TAG, "-Ou", "-"]
    )
    if bcftools_at_least(1, 25):
        stages.append(["bcftools", "norm", "-f", reference, "-c", "eC", "-Ou", "-"])
    else:
        stages.append(["bcftools", "norm", "-f", reference, "-c", "e", "-Ov", "-"])
        stages.append(list(_UPPERCASE))
    stages.append(_sort_command("-", output, work, threads=threads, write_index=True))
    _stream_resource(
        lambda emit, stop: _write_vcf(source, emit, header, contigs, False, stop=stop),
        stages,
        work,
        description="Normalize annotation query alleles",
    )
    ensure_vcf_indexed(output)
    return output


def _stream_resource(
    write: Callable[[Callable[[str], int], Event], tuple[int, bool]],
    stages: list[list[str]],
    work: str,
    *,
    description: str = "Annotation resource REF validation",
) -> tuple[int, bool]:
    stop = Event()
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb") as reader,
        os.fdopen(write_fd, "w", encoding="utf-8", newline="\n") as writer,
        ContextThreadPoolExecutor(max_workers=1) as pool,
    ):
        pipe_error: OSError | None = None

        def emit(line: str) -> int:
            nonlocal pipe_error
            try:
                return writer.write(line)
            except OSError as error:
                pipe_error = error
                raise

        def feed() -> tuple[int, bool]:
            nonlocal pipe_error
            try:
                result = write(emit, stop)
            except BaseException:
                # A flush during close must not replace the producer's error.
                with suppress(OSError):
                    writer.close()
                raise
            try:
                writer.close()
            except OSError as error:
                pipe_error = error
                raise
            return result

        try:
            with reader:
                try:
                    producer = pool.submit(feed)
                    run_pipeline(
                        stages,
                        stdin=reader,
                        stderr_dir=work,
                        description=description,
                        fail_fast=len(stages) > 1,
                    )
                finally:
                    # A tail of excluded contigs won't see a broken pipe.
                    stop.set()
        except WGSExtractError:
            # run_pipeline has reaped the children and our read end is closed.
            # Windows may report a broken pipe as EINVAL, including on flush.
            try:
                producer.result()
            except OSError as error:
                if error is not pipe_error or not (
                    isinstance(error, BrokenPipeError)
                    or (os.name == "nt" and error.errno == errno.EINVAL)
                ):
                    raise
            raise
        return producer.result()


def _normalize_resource(
    source: str,
    reference: str,
    work: str,
    clinical: bool,
    origin: str,
    *,
    columns: str = "",
    headers: Sequence[str] = (),
    snv_query: str | None = None,
    sort_table_stream: bool = False,
) -> tuple[str, ResultWarning | None]:
    lengths = reference_lengths(reference)
    stages: list[list[str]] = []
    if columns:
        fields = columns.split(",")
        check_table_build(source, fields, lengths, reference, work)
        subset = select_snv_rows(source, snv_query, work) if snv_query else None

        def write(emit: Callable[[str], int], stop: Event) -> tuple[int, bool]:
            return write_table(source, fields, headers, lengths, subset, emit, stop)
    else:
        source = vcf_text_path(source, Path(work, "resource-input.vcf.gz"))
        header = run_command(
            ["bcftools", "view", "-h", source], capture_output=True
        ).stdout
        contigs = vcf_chromosomes(source)
        incompatible_mito = check_contig_lengths(header, lengths, is_resource=True)
        allowed = {
            c for c in contigs if match_chromosome_name(c, lengths)
        } - incompatible_mito
        mapping = chromosome_rename_mapping(contigs, lengths)
        if mapping:
            rename_path = Path(work, "resource-chromosomes.txt")
            names = "".join(f"{a}\t{b}\n" for a, b in mapping)
            rename_path.write_text(names, encoding="utf-8", newline="\n")
            stages.append(
                ["bcftools", "annotate", "--rename-chrs", str(rename_path), "-Ou", "-"]
            )

        def write(emit: Callable[[str], int], stop: Event) -> tuple[int, bool]:
            return _write_vcf(
                source,
                emit,
                header,
                contigs,
                clinical,
                allowed,
                incompatible_mito,
                stop=stop,
            )

    # Check unsplit resources so a row with several ALTs counts only once.
    # Compute drops from records, not bcftools' version-dependent summary.
    kept = str(Path(work, "resource.checked.vcf.gz"))
    validate = ["bcftools", "norm", "-f", reference, "-c", "x"]
    if sort_table_stream:
        stages.extend([validate + ["-Ou", "-"], _sort_command("-", kept, work)])
    else:
        stages.append(validate + ["-Oz", "-o", kept, "-"])
    total, has_multiallelic = _stream_resource(write, stages, work)
    output = str(Path(work, "resource.vcf.gz"))
    if sort_table_stream and not has_multiallelic:
        # The sorted biallelic stream is already final. Count retained records
        # from its index instead of scanning the compressed VCF again.
        Path(kept).replace(output)
        ensure_vcf_indexed(output)
        retained = int(
            run_command(["bcftools", "index", "-n", output], capture_output=True).stdout
        )
        return output, ref_mismatch_warning(total - retained, total, origin)

    warning = ref_mismatch_warning(total - record_count(kept), total, origin)
    if has_multiallelic:
        run_pipeline(
            [
                ["bcftools", "norm", "-m", "-any", "--old-rec-tag", SPLIT_TAG, "-Ou", kept],
                ["bcftools", "norm", "-f", reference, "-c", "e", "-Ou", "-"],
                _sort_command("-", output, work),
            ],
            description="Annotation resource allele normalization",
            stderr_dir=work,
        )  # fmt: skip
    else:
        run_command(_sort_command(kept, output, work), capture_output=True)
    Path(kept).unlink()
    ensure_vcf_indexed(output)
    return output, warning


def _compose(query: str, resource: str, work: str, thresholds: vc.Thresholds) -> str:
    """Look up MNV components in a disk-backed SNV index; never infer cis."""
    source_header = run_command(
        ["bcftools", "view", "-h", query], capture_output=True
    ).stdout
    current_result().add_metrics(clinvar_mnv_indexed_records=0)
    column_header = next(
        s for s in source_header.splitlines() if s.startswith("#CHROM")
    )
    if "##FORMAT=<ID=PS," not in source_header or len(column_header.split("\t")) != 10:
        return query
    targets = []
    intervals: dict[str, list[tuple[int, int]]] = {}
    with gzip.open(resource, "rt", encoding="utf-8") as source:
        for line in source:
            if line.startswith("#"):
                continue
            target = line.rstrip().split("\t")
            ref, alt = (a.upper() for a in target[3:5])
            if (
                len(ref) < 2
                or len(ref) != len(alt)
                or not set(ref + alt) <= set("ACGT")
                or any(r == a for r, a in zip(ref, alt, strict=True))
            ):
                continue
            targets.append(target)
            intervals.setdefault(target[0], []).append(
                (int(target[1]), int(target[1]) + len(ref) - 1)
            )
    if not targets:
        return query
    merged = {}
    for chrom, spans in intervals.items():
        compact: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if compact and start <= compact[-1][1] + 1:
                compact[-1] = (compact[-1][0], max(end, compact[-1][1]))
            else:
                compact.append((start, end))
        merged[chrom] = ([s for s, _ in compact], [e for _, e in compact])
    output = Path(work, "composed.vcf")
    with closing(sqlite3.connect(Path(work, "snvs.sqlite"))) as db, db:
        db.execute(
            "CREATE TABLE alleles (chrom TEXT, pos INTEGER, ref TEXT, alt TEXT, end INTEGER, record TEXT)"
        )
        db.execute("CREATE VIRTUAL TABLE spans USING rtree(record_id, start, end)")
        with (
            gzip.open(query, "rt", encoding="utf-8") as source,
            output.open("w", encoding="utf-8", newline="\n") as handle,
        ):
            header = []
            for line in source:
                if line.startswith("#"):
                    header.append(line.rstrip())
                if line.startswith("#CHROM"):
                    for tag in ("DP", "GQ"):
                        if f"##FORMAT=<ID={tag}," not in source_header:
                            handle.write(
                                f'##FORMAT=<ID={tag},Number=1,Type=Integer,Description="Minimum component {tag}; missing if unavailable">\n'
                            )
                    handle.write(
                        f"##INFO=<ID={ce.COMPONENTS},Number=1,Type=String,"
                        'Description="Phase-supported MNV components (URL-encoded JSON)">\n'
                    )
                    for tag in (ce.COMPONENT_CONF, ce.COMPONENT_REASONS):
                        handle.write(
                            f'##INFO=<ID={tag},Number=1,Type=String,Description="Worst technical support of MNV components">\n'
                        )
                if line.startswith("#"):
                    handle.write(line)
                    continue
                f = line.rstrip().split("\t")
                info = dict(item.partition("=")[::2] for item in f[7].split(";"))
                pos = int(f[1])
                end = max(
                    pos + len(f[3]) - 1,
                    int(info["END"]) if info.get("END", "").isdigit() else pos,
                )
                starts, ends = merged.get(f[0], ([], []))
                index = bisect_right(starts, end) - 1
                if index < 0 or ends[index] < pos:
                    continue
                inserted = db.execute(
                    "INSERT INTO alleles VALUES (?, ?, ?, ?, ?, ?)",
                    (f[0], int(f[1]), f[3].upper(), f[4].upper(), end, line.rstrip()),
                )
                db.execute(
                    "INSERT INTO spans VALUES (?, ?, ?)",
                    (inserted.lastrowid, int(f[1]), end),
                )
            db.execute("CREATE INDEX allele ON alleles (chrom, pos, ref, alt)")
            current_result().add_metrics(
                clinvar_mnv_indexed_records=db.execute(
                    "SELECT count(*) FROM alleles"
                ).fetchone()[0]
            )
            if targets:
                emitted: set[tuple[str, str, str, str]] = set()
                for target in targets:
                    ref, alt = (a.upper() for a in target[3:5])
                    if (
                        len(ref) < 2
                        or len(ref) != len(alt)
                        or not set(ref + alt) <= set("ACGT")
                    ):
                        continue
                    key = (target[0], target[1], ref, alt)
                    if key in emitted:
                        continue
                    existing = db.execute(
                        "SELECT record FROM alleles WHERE chrom=? AND pos=? AND ref=? AND alt=?",
                        key,
                    ).fetchall()
                    if any(
                        len(fields := str(row[0]).split("\t")) == 10
                        and "1"
                        in dict(
                            zip(
                                fields[8].split(":"), fields[9].split(":"), strict=False
                            )
                        )
                        .get("GT", ".")
                        .replace("|", "/")
                        .split("/")
                        for row in existing
                    ):
                        continue
                    parts = []
                    for offset, (r, a) in enumerate(zip(ref, alt, strict=True)):
                        if r == a:
                            continue
                        rows = db.execute(
                            "SELECT record FROM alleles WHERE chrom=? AND pos=? AND ref=? AND alt=?",
                            (target[0], int(target[1]) + offset, r, a),
                        ).fetchall()
                        if len(rows) != 1:
                            break
                        parts.append(str(rows[0][0]).split("\t"))
                    else:
                        part_keys = {
                            (int(p[1]), p[3].upper(), p[4].upper()) for p in parts
                        }
                        start, end = int(target[1]), int(target[1]) + len(ref) - 1
                        overlaps = db.execute(
                            "SELECT a.pos, a.ref, a.alt, a.record FROM spans s JOIN alleles a ON a.rowid=s.record_id "
                            "WHERE s.start<=? AND s.end>=? AND a.chrom=? AND a.pos<=? AND a.end>=?",
                            (end, start, target[0], end, start),
                        )
                        extras = [
                            str(row[3]).split("\t")
                            for row in overlaps
                            if (row[0], row[1], row[2]) not in part_keys
                        ]
                        combined = _combined(target, parts, header, thresholds, extras)
                        if combined:
                            handle.write("\t".join(combined) + "\n")
                            emitted.add(key)
    candidates = str(Path(work, "mnv-candidates.vcf.gz"))
    run_command(
        [
            "bcftools",
            "sort",
            "-T",
            str(Path(work, "compose-sort")),
            "-Oz",
            "-o",
            candidates,
            str(output),
        ],
        capture_output=True,
    )
    ensure_vcf_indexed(candidates)
    union_header = Path(work, "mnv-header.txt")
    union_header.write_text(
        run_command(["bcftools", "view", "-h", candidates], capture_output=True).stdout,
        encoding="utf-8",
        newline="\n",
    )
    aligned_query = str(Path(work, "query-with-mnv-header.vcf.gz"))
    run_command(
        ["bcftools", "reheader", "-h", str(union_header), "-o", aligned_query, query],
        capture_output=True,
    )
    ensure_vcf_indexed(aligned_query)
    unsorted = str(Path(work, "with-mnvs.vcf.gz"))
    run_command(
        ["bcftools", "concat", "-a", "-Oz", "-o", unsorted, aligned_query, candidates],
        capture_output=True,
    )
    result = str(Path(work, "composed.vcf.gz"))
    run_command(
        [
            "bcftools",
            "sort",
            "-T",
            str(Path(work, "compose-sort-final")),
            "-Oz",
            "-o",
            result,
            unsorted,
        ],
        capture_output=True,
    )
    ensure_vcf_indexed(result)
    return result


def _combined(
    target: list[str],
    parts: list[list[str]],
    header: list[str],
    thresholds: vc.Thresholds,
    extras: list[list[str]],
) -> list[str] | None:
    if len(parts) < 2:
        return None
    fmts = [dict(zip(p[8].split(":"), p[9].split(":"), strict=False)) for p in parts]
    gts = [f.get("GT", ".").split("|") for f in fmts]
    if any(len(g) != 2 or not set(g) <= {"0", "1"} for g in gts):
        return None
    ps = [f.get("PS", ".") for f in fmts]
    if len(set(ps)) != 1 or ps[0] == ".":
        return None
    carried = [all(g[h] == "1" for g in gts) for h in (0, 1)]
    for extra in extras:
        if len(extra) != 10:
            return None
        fmt = dict(zip(extra[8].split(":"), extra[9].split(":"), strict=False))
        gt = fmt.get("GT", ".")
        if gt in {"0", "0/0", "0|0"}:
            continue
        extra_gt = gt.split("|")
        if (
            len(extra_gt) != 2
            or not set(extra_gt) <= {"0", "1"}
            or fmt.get("PS", ".") != ps[0]
        ):
            return None
        carried = [c and a == "0" for c, a in zip(carried, extra_gt, strict=True)]
    if not any(carried):
        return None
    if any(
        IMPUTED_TAG in dict(item.partition("=")[::2] for item in p[7].split(";"))
        for p in parts
    ):
        return None
    # No AD/likelihood inference: component reads do not measure MNV support.
    values = ["|".join("1" if c else "0" for c in carried), ps[0]]
    for tag in ("DP", "GQ"):
        nums = [f.get(tag, ".") for f in fmts]
        values.append(
            str(min(int(n) for n in nums)) if all(n.isdigit() for n in nums) else "."
        )
    filters = sorted(
        {v for p in parts for v in p[6].split(";") if v not in {"PASS", "."}}
    )
    provenance = quote(
        json.dumps(
            [
                {
                    "chrom": p[0],
                    "pos": int(p[1]),
                    "ref": p[3],
                    "alt": p[4],
                    "format": p[8],
                    "sample": p[9],
                    "info": p[7],
                }
                for p in parts
            ],
            separators=(",", ":"),
        ),
        safe="",
    )
    summary = next(
        s
        for s in vc.label_records(
            [*header, *("\t".join(p) for p in parts)],
            thresholds,
            suppress_rare_imputed=False,
        )
        if isinstance(s, vc.ConfidenceSummary)
    )
    component_conf = max(
        (f.confidence.label for f in summary.findings), key=vc.LABELS.index
    )
    reasons = (
        "|".join(sorted({r for f in summary.findings for r in f.confidence.reasons}))
        or "."
    )
    return [
        target[0],
        target[1],
        ".",
        target[3].upper(),
        target[4].upper(),
        ".",
        ";".join(filters) or "PASS",
        f"{ce.COMPONENTS}={provenance};{ce.COMPONENT_CONF}={component_conf};{ce.COMPONENT_REASONS}={reasons}",
        "GT:PS:DP:GQ",
        ":".join(values),
    ]


def normalized_clinvar_resource(source: str, reference: str, work: str) -> str:
    """The validated, left-aligned ClinVar resource used for matching."""
    from .resource_cache import normalized_resource

    return normalized_resource(
        source,
        reference,
        ["", [], True, ce.GERMLINE],
        lambda: _normalize_resource(source, reference, work, True, source),
    )


def normalized_inputs(
    query: str,
    resource: str,
    reference: str,
    work: str,
    clinical: bool,
    thresholds: vc.Thresholds | None = None,
    columns: str = "",
    headers: Sequence[str] = (),
    snv_table: bool = False,
    resource_source: str | None = None,
    *,
    prepare_table: bool = False,
    build_checked: bool = False,
    pre_normalized: bool = False,
    threads: int | str = 1,
) -> tuple[str, str, str]:
    is_vcf = is_vcf_path(resource, bcf=False)
    col_fields = [c for c in columns.split(",") if c]
    if not is_vcf and ("REF" not in col_fields or "ALT" not in col_fields):
        if not build_checked:
            check_annotation_build_concordance(
                query,
                resource,
                columns,
                "Annotation",
                reference=reference,
                resource_source=resource_source,
            )
        # Coordinate-only tables (e.g. PhyloP TSV without REF/ALT) look up by
        # position: do not left-align/shift query indel positions before lookup.
        if "CHROM" in col_fields and "POS" in col_fields:
            return query, resource, columns
        normalized_query = (
            _reuse_normalized_query(query, reference, work)
            if pre_normalized
            else _normalize_query(query, reference, work, threads=threads)
        )
        return normalized_query, resource, columns
    normalized_query = (
        _reuse_normalized_query(query, reference, work)
        if pre_normalized
        else _normalize_query(query, reference, work, threads=threads)
    )
    from .resource_cache import normalized_resource

    source = resource
    converted_columns = (
        columns
        if is_vcf
        else ",".join(c for c in columns.split(",") if c.startswith("INFO/"))
    )

    def build() -> tuple[str, ResultWarning | None]:
        return _normalize_resource(
            source,
            reference,
            work,
            clinical,
            resource_source or source,
            columns="" if is_vcf else columns,
            headers=headers,
            snv_query=normalized_query if snv_table else None,
            sort_table_stream=prepare_table and not is_vcf,
        )

    if snv_table and not is_vcf:
        resource, warning = build()
        if warning:
            warn(warning.code, warning.message, **warning.details)
    else:
        resource = normalized_resource(
            resource_source or source,
            reference,
            ["", [], True, ce.GERMLINE]
            if clinical and is_vcf
            else [columns, list(headers), clinical],
            build,
        )
    if clinical:
        normalized_query = _compose(
            normalized_query, resource, work, thresholds or vc.thresholds_from()
        )
    return normalized_query, resource, converted_columns
