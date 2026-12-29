"""Annotation input checks against the reference FASTA and query build."""

import gzip
import re
import subprocess
import tempfile
import zlib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from functools import cache
from pathlib import Path

from wgsextract_cli.core.alignment.metadata import vcf_detection_header
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.builds import (
    BUILD_PATH_TOKENS,
    T2T_HG002_ALIASES,
    T2T_PR1_ALIASES,
    canonical_build,
    reference_header_name,
    vcf_accession_builds,
)
from wgsextract_cli.core.chromosomes import chromosome_name, is_mitochondrial
from wgsextract_cli.core.cytobands import CHROMOSOME_LENGTHS
from wgsextract_cli.core.file_probes import checking
from wgsextract_cli.core.methylation_annotations import (
    chromosomes as methylation_chromosomes,
)
from wgsextract_cli.core.ref_library.resolver import header_contig_lengths
from wgsextract_cli.core.result_warnings import (
    RESOURCE_REF_MISMATCH_EXCLUDED,
    ResultWarning,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen, run_command
from wgsextract_cli.core.variant_files import (
    header_attributes,
    is_vcf_path,
    match_chromosome_name,
    vcf_index_chromosomes,
)

_PRIMARY_CONTIG_ORDER = (*(f"chr{i}" for i in range(1, 23)), "chrX", "chrY")
_GNOMAD_V4_RE = re.compile(r"\bgnomad\s+v?4(?:\.\d+)?\b", re.IGNORECASE)
_GNOMAD_V2_RE = re.compile(r"\bgnomad\s+v?2(?:\.\d+)?\b", re.IGNORECASE)
_BUILD_COLUMN_NAMES = frozenset({"genome", "build", "assembly"})
_FASTA_SUFFIX_RE = re.compile(
    r"\.(?:fa|fna|fasta)(?:\.gz|\.bgz|\.bgzf)?$", re.IGNORECASE
)
_MAJOR_BUILD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "T2T PR1",
        re.compile(
            r"(?<![a-z0-9])(?:t2t[-_ ]?pr1|pr1|thg1243v3|hg01243[_-]?v3)(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "T2T HG002",
        re.compile(
            r"(?<![a-z0-9])(?:t2t[-_ ]?hg002|hg002xy|thgv27|thgv20)(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "T2T CHM13",
        re.compile(
            r"(?<![a-z0-9])(?:"
            r"t2t[-_ ]?chm13(?:v[0-9.]+)?|"
            r"chm13(?:v[0-9.]+y?)?|"
            r"t2tv(?:20[ua]?|2\.0|2|11|10|09)|"
            r"hppv11?|"
            r"hs1"
            r")(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "GRCh38",
        re.compile(
            r"(?<![a-z0-9])(?:"
            + "|".join(map(re.escape, BUILD_PATH_TOKENS["hg38"]))
            + r")(?:p[0-9]+)?(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "GRCh37",
        re.compile(
            r"(?<![a-z0-9])(?:"
            + "|".join(map(re.escape, BUILD_PATH_TOKENS["hg19"]))
            + r")(?:p[0-9]+)?(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
)
_BARE_T2T_RE = re.compile(r"(?<![a-z0-9])t2t(?![a-z0-9])", re.IGNORECASE)
_TBI_MAX_COORD = 536_870_912
_CSI_MAX_COORD = 2_147_483_647

# Fewer checked resource records can't tell a stale row or two from a wrong build.
_WRONG_BUILD_MIN_RECORDS = 20
# An allele table's build check reads this many rows from blocks spread
# through the file: its first rows can't tell, as hg19 and hg38 share some
# leading coordinates (chr1's first gene, OR4F5, has the same in both).
_BUILD_SAMPLE_ROWS = 1000
_BUILD_SAMPLE_BLOCKS = 64
# Every block htslib and bgzip write starts with this gzip header.
_BGZF_HEADER = b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"


def reference_lengths(reference: str) -> dict[str, int]:
    fai = Path(reference + ".fai")
    if not fai.is_file():
        raise WGSExtractError(
            f"Reference FASTA index missing: {fai}; run samtools faidx."
        )
    lengths = {}
    for line in fai.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        try:
            length = int(fields[1])
            if not fields[0] or length < 0:
                raise ValueError("invalid contig length")
        except (IndexError, ValueError) as exc:
            raise WGSExtractError(f"Malformed reference FASTA index: {fai}") from exc
        lengths[fields[0]] = length
    return lengths


def check_contig_lengths(
    header: str, lengths: dict[str, int], *, is_resource: bool
) -> set[str]:
    incompatible_mito = set()
    for contig, length in header_contig_lengths(header).items():
        alias = match_chromosome_name(contig, list(lengths))
        expected = lengths.get(alias or "")
        if expected is not None and expected != length:
            if (
                is_resource
                and alias is not None
                and is_mitochondrial(alias)
                and {length, expected} == {16569, 16571}
            ):
                incompatible_mito.add(contig)
                continue
            raise WGSExtractError(
                f"Reference/build mismatch: {contig} has length {length}, FASTA has {expected}."
            )
    return incompatible_mito


def warn_skipped_contigs(skipped: set[str], count: int) -> None:
    if skipped:
        warn(
            "annotation_contigs_not_in_reference",
            f"Excluded {count} resource records on contigs absent from the reference FASTA; these cannot be matched. No sample records were excluded.",
            count=count,
            contigs=",".join(sorted(skipped)),
        )


def record_count(vcf: str | Path) -> int:
    with gzip.open(vcf, "rb") as records:
        return sum(1 for line in records if not line.startswith(b"#"))


def _spread_lines(path: str) -> list[str]:
    """Complete lines from BGZF blocks spread evenly through ``path``, without
    reading the rest of it."""
    size = Path(path).stat().st_size
    blocks: dict[int, list[str]] = {}
    with open(path, "rb") as stream:
        for i in range(_BUILD_SAMPLE_BLOCKS):
            offset = size * i // _BUILD_SAMPLE_BLOCKS
            stream.seek(offset)
            data = stream.read(1 << 17)  # a block (<= 64 KiB) starts in the first half
            start = data.find(_BGZF_HEADER)
            while start != -1 and offset + start not in blocks:
                try:
                    text = zlib.decompressobj(31).decompress(data[start:])
                except zlib.error:  # header-like bytes inside compressed data
                    start = data.find(_BGZF_HEADER, start + 1)
                    continue
                lines = text.decode(errors="replace").split("\n")
                # A block starts and ends mid-line, except the file's first.
                blocks[offset + start] = lines[0 if offset + start == 0 else 1 : -1]
    per_block = _BUILD_SAMPLE_ROWS // max(len(blocks), 1)
    return [line for lines in blocks.values() for line in lines[:per_block]]


def _refuse_wrong_build(differ: int, checked: int, resource: str) -> None:
    if checked >= _WRONG_BUILD_MIN_RECORDS and differ * 2 > checked:
        raise WGSExtractError(
            f"Reference/build mismatch: {differ} of {checked} records in {resource} "
            "have a REF base that differs from the reference FASTA; the resource "
            "is likely for another genome build."
        )


def check_table_build(
    source: str, fields: list[str], lengths: dict[str, int], reference: str, work: str
) -> None:
    """Refuse an allele table for another build. Only its rows at the query's
    SNVs are normalized, too few for a small query to show the build, and a
    table has no contig lengths to compare; so check rows from across it."""
    chrom, pos, ref, alt = (fields.index(c) for c in ("CHROM", "POS", "REF", "ALT"))
    names: dict[str, str | None] = {}
    sites, beyond = [], 0
    for line in _spread_lines(source):
        row = line.rstrip("\r").split("\t")
        if line.startswith("#") or len(row) < len(fields):
            continue
        if row[chrom] not in names:
            names[row[chrom]] = match_chromosome_name(row[chrom], lengths)
        name = names[row[chrom]]
        if (
            not name
            or is_mitochondrial(name)  # hg19's chrM is another sequence
            or not row[pos].isdigit()
            or len(row[ref]) != 1
            or len(row[alt]) != 1
            or not {row[ref], row[alt]} <= set("ACGT")
        ):
            continue
        if int(row[pos]) > lengths[name]:
            beyond += 1
        else:
            sites.append(f"{name}\t{row[pos]}\t.\t{row[ref]}\t{row[alt]}\t.\t.\t.\n")
    if len(sites) + beyond < _WRONG_BUILD_MIN_RECORDS:
        return
    sample, kept = Path(work, "build-sample.vcf"), Path(work, "build-sample.vcf.gz")
    with sample.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("##fileformat=VCFv4.2\n")
        handle.writelines(f"##contig=<ID={c},length={n}>\n" for c, n in lengths.items())
        handle.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
        handle.writelines(sites)
    run_command(
        ["bcftools", "norm", "-f", reference, "-c", "x", "-Oz", "-o", str(kept),
         str(sample)],
        capture_output=True,
    )  # fmt: skip
    checked = len(sites) + beyond
    _refuse_wrong_build(checked - record_count(kept), checked, Path(source).name)


def ref_mismatch_warning(
    removed: int, total: int, resource: str
) -> ResultWarning | None:
    """Describe resource records ``bcftools norm -c x`` dropped for a REF
    that differs from the FASTA; refuse a resource that mostly differs, as it
    is for another build and its chance matches would annotate wrong variants."""
    path = Path(resource)
    _refuse_wrong_build(removed, total, path.name)
    if not removed:
        return None
    return ResultWarning(
        RESOURCE_REF_MISMATCH_EXCLUDED,
        f"Excluded {removed} of {total} records in {path.name} whose REF base "
        "differs from the reference FASTA (e.g. hg19 bases left in a GRCh38 "
        "table); they annotate no variant. No sample records were excluded.",
        {
            "count": removed,
            "total": total,
            "resource": path.name,
            "resource_path": str(path.resolve()),
        },
    )


@cache
def _known_primary_lengths() -> dict[str, dict[int, str | None]]:
    """Map canonical primary contig name -> {length: unique Major Build}."""
    by_chrom: dict[str, dict[int, str | None]] = {c: {} for c in _PRIMARY_CONTIG_ORDER}
    for key, major in (("hg19", "GRCh37"), ("hg38", "GRCh38")):
        for chrom, length in zip(
            _PRIMARY_CONTIG_ORDER, CHROMOSOME_LENGTHS[key], strict=True
        ):
            existing = by_chrom[chrom].get(length)
            by_chrom[chrom][length] = (
                major if existing is None or existing == major else None
            )
    for chrom_info in methylation_chromosomes("t2t"):
        if chrom_info.name in by_chrom:
            existing = by_chrom[chrom_info.name].get(chrom_info.length)
            by_chrom[chrom_info.name][chrom_info.length] = (
                "T2T CHM13" if existing is None or existing == "T2T CHM13" else None
            )
    return by_chrom


def _builds_conflict(left: str | None, right: str | None) -> bool:
    """Whether two Major Build labels contradict each other.

    Bare ``"T2T"`` conflicts with GRCh37/GRCh38, while remaining compatible
    (though unverified) with specific T2T builds (T2T CHM13, T2T HG002, T2T PR1).
    """
    if not left or not right or left == right:
        return False
    if left == "T2T" and right.startswith("T2T "):
        return False
    if right == "T2T" and left.startswith("T2T "):
        return False
    return True


def _builds_verified_match(left: str | None, right: str | None) -> bool:
    """Whether two Major Build labels confirm the same non-ambiguous assembly."""
    return bool(left and right and left == right and left != "T2T")


def _combine_compatible_builds(left: str | None, right: str | None) -> str | None:
    """Combine two non-conflicting Major Build labels, preferring specific T2T over bare T2T."""
    if not left:
        return right
    if not right:
        return left
    if left == "T2T" and right.startswith("T2T "):
        return right
    return left


def _collapse_build_set(builds: set[str], *, source_label: str) -> str | None:
    """Collapse a set of detected Major Build labels, refusing contradictions."""
    if not builds:
        return None
    if "T2T" in builds and any(b.startswith("T2T ") for b in builds):
        builds = builds - {"T2T"}
    if len(builds) > 1:
        raise UsageError(
            f"Conflicting genome build declarations in {source_label}: "
            + ", ".join(sorted(builds))
            + "."
        )
    return next(iter(builds))


def _extract_major_builds(text: str) -> set[str]:
    """Extract Major Build identifiers from metadata/filename text, preserving
    distinct T2T assemblies (T2T CHM13, T2T HG002, T2T PR1) and marking bare
    't2t' as the ambiguous 'T2T' label."""
    found: set[str] = set()
    for major, pattern in _MAJOR_BUILD_PATTERNS:
        if pattern.search(text):
            found.add(major)
    if not any(b.startswith("T2T ") for b in found) and _BARE_T2T_RE.search(text):
        found.add("T2T")
    return found


def _exact_assembly_build(value: str, *, source_label: str) -> str | None:
    """Interpret an explicit assembly/genome value (e.g. ##assembly=, genome col)."""
    cleaned = value.strip().strip('"').strip("'")
    if not cleaned:
        return None
    key = cleaned.lower()
    if key in T2T_PR1_ALIASES:
        return "T2T PR1"
    if key in T2T_HG002_ALIASES:
        return "T2T HG002"
    if key == "t2t":
        return "T2T"
    canon = canonical_build(cleaned, exact=True)
    if canon == "hg19":
        return "GRCh37"
    if canon == "hg38":
        return "GRCh38"
    if canon == "t2t":
        return "T2T CHM13"
    return _collapse_build_set(
        _extract_major_builds(cleaned), source_label=source_label
    )


def _filename_major_build(filename: str) -> str | None:
    """Extract a Major Build from a resource/reference basename alone."""
    stem = _FASTA_SUFFIX_RE.sub("", filename).strip().lower()
    if stem in T2T_PR1_ALIASES:
        return "T2T PR1"
    if stem in T2T_HG002_ALIASES:
        return "T2T HG002"
    if stem == "t2t":
        return "T2T"
    return _collapse_build_set(_extract_major_builds(filename), source_label=filename)


def _primary_build_from_lengths(
    lengths: Mapping[str, int], *, source_label: str
) -> str | None:
    """Identify the human Major Build from diagnostic primary chromosome lengths,
    refusing internally inconsistent headers."""
    if not lengths:
        return None
    known = _known_primary_lengths()
    inferred: set[str] = set()
    for contig, length in lengths.items():
        canon = chromosome_name(contig, prefixed=True, ignore_case=True)
        if canon not in known:
            continue
        matched = known[canon].get(length)
        if matched:
            inferred.add(matched)
    return _collapse_build_set(inferred, source_label=f"{source_label} contig lengths")


def _vcf_header_metadata_build(header: str, *, source_label: str) -> str | None:
    """Major Build declared by VCF ##assembly=, ##reference=, or ##contig assembly=,
    or by the accessions its contigs are named with."""
    names = {"hg19": "GRCh37", "hg38": "GRCh38", "t2t": "T2T CHM13"}
    found = {names[build] for build in vcf_accession_builds(header)}
    for line in header.splitlines():
        lower = line.lower()
        if lower.startswith("##assembly="):
            declared = _exact_assembly_build(
                line.partition("=")[2], source_label=source_label
            )
            if declared:
                found.add(declared)
        elif lower.startswith("##reference="):
            ref_name = reference_header_name(line.partition("=")[2])
            declared = _filename_major_build(ref_name)
            if declared:
                found.add(declared)
        elif line.startswith("##contig=<") and line.endswith(">"):
            assembly = header_attributes(line[10:-1]).get("assembly")
            if assembly:
                declared = _exact_assembly_build(assembly, source_label=source_label)
                if declared:
                    found.add(declared)
    return _collapse_build_set(found, source_label=f"{source_label} header")


def _resolve_vcf_header_build(
    header: str, lengths: Mapping[str, int], *, source_label: str
) -> str | None:
    """Resolve a VCF header's Major Build from both contig lengths and metadata,
    refusing any contradiction between the two."""
    length_build = _primary_build_from_lengths(lengths, source_label=source_label)
    meta_build = _vcf_header_metadata_build(header, source_label=source_label)
    if _builds_conflict(length_build, meta_build):
        raise UsageError(
            f"Conflicting genome build declarations in {source_label}: "
            f"contig lengths indicate {length_build}, but header metadata "
            f"declares {meta_build}."
        )
    return _combine_compatible_builds(length_build, meta_build)


def _is_bgzf_file(source: str) -> bool:
    """Return whether ``source`` is an existing BGZF file without raising on missing paths."""
    if not Path(source).is_file():
        return False
    try:
        return is_bgzf(source)
    except WGSExtractError:
        return False


def _table_build(source: str, *, resource_source: str | None = None) -> str | None:
    """Infer a TSV annotation resource's Major Build from header lines,
    an explicit genome/build column, or its filename."""
    resource_name = Path(resource_source or source).name
    header_builds: set[str] = set()
    column_build: str | None = None
    last_header_cols: list[str] | None = None
    if Path(source).is_file():
        opener = (
            gzip.open
            if source.lower().endswith((".gz", ".bgz")) or _is_bgzf_file(source)
            else open
        )
        try:
            with opener(source, "rt", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if line.startswith("##"):
                        lower = line.lower()
                        if lower.startswith(("##assembly=", "##genome=", "##build=")):
                            declared = _exact_assembly_build(
                                line.partition("=")[2], source_label=resource_name
                            )
                            if declared:
                                header_builds.add(declared)
                            continue
                        if lower.startswith("##reference="):
                            ref_name = reference_header_name(line.partition("=")[2])
                            declared = _filename_major_build(ref_name)
                            if declared:
                                header_builds.add(declared)
                            continue
                        line_builds = _extract_major_builds(line)
                        if not line_builds:
                            if _GNOMAD_V4_RE.search(line):
                                line_builds = {"GRCh38"}
                            elif _GNOMAD_V2_RE.search(line):
                                line_builds = {"GRCh37"}
                        header_builds.update(line_builds)
                        continue
                    if line.startswith("#"):
                        last_header_cols = [
                            col.strip().lstrip("#").lower()
                            for col in line.rstrip("\r\n").split("\t")
                        ]
                        header_builds.update(_extract_major_builds(line))
                        continue
                    if last_header_cols:
                        for idx, name in enumerate(last_header_cols):
                            if name in _BUILD_COLUMN_NAMES:
                                row = line.rstrip("\r\n").split("\t")
                                if idx < len(row):
                                    column_build = _exact_assembly_build(
                                        row[idx], source_label=resource_name
                                    )
                                break
                    break
        except (OSError, zlib.error):
            pass
    header_build = _collapse_build_set(header_builds, source_label=resource_name)
    if _builds_conflict(header_build, column_build):
        raise UsageError(
            f"Conflicting genome build declarations in {resource_name}: "
            f"header declares {header_build}, but genome column declares {column_build}."
        )
    declared = _combine_compatible_builds(column_build, header_build)
    if declared:
        return declared
    return _filename_major_build(resource_name)


def _sample_table_lines(source: str) -> list[str]:
    """Read representative rows from a BGZF or plain TSV without scanning the full file."""
    if not Path(source).is_file():
        return []
    if _is_bgzf_file(source):
        return _spread_lines(source)
    opener = gzip.open if source.lower().endswith((".gz", ".bgz")) else open
    lines: list[str] = []
    try:
        with opener(source, "rt", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.startswith("#"):
                    lines.append(line.rstrip("\r\n"))
                    if len(lines) >= _BUILD_SAMPLE_ROWS:
                        break
    except (OSError, zlib.error):
        return []
    return lines


def _probe_indexed_out_of_bounds(
    resource: str,
    lengths: Mapping[str, int],
    resource_name: str,
    label: str,
    *,
    is_vcf: bool,
    chrom_idx: int = 0,
    pos_idx: int = 1,
    exclude_contigs: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """Use an existing .tbi/.csi index to probe past every known contig end in
    one O(contigs) index lookup, refusing any out-of-bounds record without
    scanning the full resource. Return False if no index is present."""
    has_tbi = Path(resource + ".tbi").is_file()
    has_csi = Path(resource + ".csi").is_file()
    if not (has_tbi or has_csi) or not lengths:
        return False
    max_coord = _TBI_MAX_COORD if has_tbi else _CSI_MAX_COORD
    if is_vcf:
        contigs = vcf_index_chromosomes(resource)
    else:
        with checking("indexed contigs", resource):
            res = run_command(["tabix", "-l", resource], capture_output=True)
        contigs = [line for line in (res.stdout or "").splitlines() if line.strip()]
    if not contigs:
        return True
    probes: list[tuple[str, str, int]] = []
    for res_contig in contigs:
        if res_contig in exclude_contigs:
            continue
        alias = match_chromosome_name(res_contig, lengths)
        if alias is None:
            continue
        contig_len = lengths[alias]
        if 0 < contig_len < max_coord:
            probes.append((res_contig, alias, contig_len))
    if not probes:
        return True
    probe_by_contig = {
        res_contig: (alias, contig_len) for res_contig, alias, contig_len in probes
    }
    with tempfile.TemporaryDirectory(prefix=".wgse_bounds_") as work:
        regions = Path(work, "oob-regions.tsv")
        regions.write_text(
            "".join(
                f"{res_contig}\t{contig_len + 1}\t{max_coord}\n"
                for res_contig, _alias, contig_len in probes
            ),
            encoding="utf-8",
            newline="\n",
        )
        cmd = (
            [
                "bcftools",
                "query",
                "-R",
                str(regions),
                "-f",
                "%CHROM\t%POS\n",
                resource,
            ]
            if is_vcf
            else ["tabix", "-R", str(regions), resource]
        )
        first_line = ""
        with (
            tempfile.TemporaryFile() as err_file,
            popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=err_file,
                text=True,
            ) as proc,
        ):
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        first_line = stripped
                        break
            except BaseException:
                if proc.poll() is None:
                    proc.kill()
                with suppress(OSError):
                    proc.stdout.close()
                proc.wait()
                raise
            if first_line and proc.poll() is None:
                proc.kill()
            with suppress(OSError):
                proc.stdout.close()
            rc = proc.wait()
            if not first_line and rc != 0:
                err_file.seek(0)
                detail = err_file.read().decode("utf-8", errors="replace").strip()
                raise WGSExtractError(
                    f"{label} coordinate bounds probe failed for {resource_name}: "
                    f"{detail or f'exit code {rc}'}"
                )
        if first_line:
            row = first_line.split("\t")
            c_idx, p_idx = (0, 1) if is_vcf else (chrom_idx, pos_idx)
            if len(row) > max(c_idx, p_idx):
                chrom, pos_text = row[c_idx], row[p_idx]
                alias, contig_len = probe_by_contig.get(chrom, (chrom, 0))
                pos_display = f"{int(pos_text):,}" if pos_text.isdigit() else pos_text
                raise UsageError(
                    f"{label} reference/build mismatch: {resource_name} has coordinate "
                    f"{chrom}:{pos_display} beyond contig {alias} length "
                    f"{contig_len:,}; the resource is likely for another genome build."
                )
    return True


def _check_table_coordinate_bounds(
    source: str,
    fields: Sequence[str],
    lengths: Mapping[str, int],
    resource_name: str,
    label: str,
) -> None:
    """Refuse a table whose sampled coordinates exceed the query/reference contig lengths."""
    if not lengths or "CHROM" not in fields or "POS" not in fields:
        return
    chrom_idx, pos_idx = fields.index("CHROM"), fields.index("POS")
    names: dict[str, str | None] = {}
    for line in _sample_table_lines(source):
        if not line or line.startswith("#"):
            continue
        row = line.rstrip("\r").split("\t")
        if len(row) <= max(chrom_idx, pos_idx):
            continue
        chrom = row[chrom_idx]
        if chrom not in names:
            names[chrom] = match_chromosome_name(chrom, lengths)
        matched = names[chrom]
        if not matched or not row[pos_idx].isdigit():
            continue
        pos = int(row[pos_idx])
        if pos > lengths[matched]:
            raise UsageError(
                f"{label} reference/build mismatch: {resource_name} has coordinate "
                f"{chrom}:{pos:,} beyond contig {matched} length {lengths[matched]:,}; "
                "the resource is likely for another genome build."
            )


def _warn_build_unverified(
    label: str,
    resource_name: str,
    query_build: str | None,
    resource_build: str | None,
    *,
    is_bigwig: bool = False,
) -> None:
    advice = (
        "Verify that the bigWig track matches the query VCF's genome assembly "
        "(bigWig tracks store per-base scores without REF alleles)."
        if is_bigwig
        else (
            "Pass --ref with the matching reference FASTA to validate coordinates "
            "and REF alleles."
        )
    )
    warn(
        "annotation_build_unverified",
        f"Could not verify genome build concordance between the query VCF and "
        f"{label} resource {resource_name} "
        f"(query build: {query_build or 'unknown'}, "
        f"resource build: {resource_build or 'unknown'}). "
        f"{advice}",
        label=label,
        resource=resource_name,
        query_build=query_build,
        resource_build=resource_build,
    )


def check_bigwig_build_concordance(
    query_vcf: str,
    bw_lengths: Mapping[str, int],
    bigwig_path: str,
    label: str,
) -> None:
    """Validate query VCF contig lengths and assembly metadata against a bigWig
    track's sequence dictionary before generating scores."""
    query_header = vcf_detection_header(query_vcf)
    query_lengths = header_contig_lengths(query_header)
    query_build = _resolve_vcf_header_build(
        query_header, query_lengths, source_label="query VCF"
    )
    mismatched = [
        f"{name} ({length:,} vs {bw_lengths[other]:,})"
        for name, length in query_lengths.items()
        if (other := match_chromosome_name(name, list(bw_lengths)))
        and bw_lengths[other] != length
    ]
    if mismatched:
        raise UsageError(
            f"The VCF was called against a different reference than the {label} "
            f"scores; contig lengths differ (VCF vs the {label} scores): "
            + ", ".join(mismatched[:5])
            + (f" and {len(mismatched) - 5} more" if len(mismatched) > 5 else "")
        )
    bw_name = Path(bigwig_path).name
    bw_build = _primary_build_from_lengths(
        bw_lengths, source_label=bw_name
    ) or _filename_major_build(bw_name)
    if _builds_conflict(query_build, bw_build):
        raise UsageError(
            f"{label} reference/build mismatch: query VCF is {query_build}, "
            f"but {bw_name} is {bw_build}."
        )
    if not _builds_verified_match(query_build, bw_build):
        _warn_build_unverified(label, bw_name, query_build, bw_build, is_bigwig=True)


def check_annotation_build_concordance(
    query_vcf: str,
    resource: str,
    columns: str,
    label: str,
    *,
    reference: str | None = None,
    resource_source: str | None = None,
) -> None:
    """Verify build concordance between the query VCF (and reference FASTA, if
    provided) and the annotation resource before annotating.

    Runs for all annotators — including when ``reference`` is None and for
    non-REF/ALT coordinate tables such as user PhyloP/GERP tables. Refuses
    contradictory builds with UsageError, and warns when build concordance
    cannot be determined without a reference FASTA (or for non-REF/ALT tables).
    """
    query_header = vcf_detection_header(query_vcf)
    query_lengths = header_contig_lengths(query_header)
    query_build = _resolve_vcf_header_build(
        query_header, query_lengths, source_label="query VCF"
    )

    if reference:
        ref_lengths = reference_lengths(reference)
        ref_name = Path(reference).name
        for contig, length in query_lengths.items():
            alias = match_chromosome_name(contig, list(ref_lengths))
            expected = ref_lengths.get(alias or "")
            if expected is not None and expected != length:
                raise UsageError(
                    f"{label} reference/build mismatch: query VCF contig {contig} "
                    f"has length {length:,}, but reference FASTA {ref_name} has "
                    f"{expected:,}."
                )
        ref_build = _primary_build_from_lengths(
            ref_lengths, source_label=f"reference FASTA {ref_name}"
        ) or _filename_major_build(ref_name)
        if _builds_conflict(query_build, ref_build):
            raise UsageError(
                f"{label} reference/build mismatch: query VCF is {query_build}, "
                f"but reference FASTA {ref_name} is {ref_build}."
            )
        expected_lengths: Mapping[str, int] = ref_lengths or query_lengths
        expected_build = _combine_compatible_builds(query_build, ref_build)
    else:
        expected_lengths = query_lengths
        expected_build = query_build

    resource_name = Path(resource_source or resource).name
    fields = [c for c in columns.split(",") if c]

    if is_vcf_path(resource, bcf=False):
        res_header = vcf_detection_header(resource)
        res_lengths = header_contig_lengths(res_header)
        exempt_mito_contigs: set[str] = set()
        if expected_lengths and res_lengths:
            for contig, length in res_lengths.items():
                alias = match_chromosome_name(contig, list(expected_lengths))
                expected = expected_lengths.get(alias or "")
                if expected is None:
                    continue
                if expected != length:
                    # Only the FASTA-backed path strips incompatible Yoruba/rCRS
                    # mitochondrial records in matching.py; without a FASTA,
                    # disagreeing chrM lengths would silently mis-annotate chrM.
                    if (
                        reference is not None
                        and alias is not None
                        and is_mitochondrial(alias)
                        and {length, expected} == {16569, 16571}
                    ):
                        exempt_mito_contigs.add(contig)
                        continue
                    raise UsageError(
                        f"{label} reference/build mismatch: {resource_name} contig "
                        f"{contig} has length {length:,}, but the "
                        f"{'reference FASTA' if reference else 'query VCF'} has "
                        f"{expected:,}."
                    )
        res_build = _resolve_vcf_header_build(
            res_header, res_lengths, source_label=resource_name
        ) or _filename_major_build(resource_name)
        if _builds_conflict(expected_build, res_build):
            raise UsageError(
                f"{label} reference/build mismatch: query VCF is {expected_build}, "
                f"but {resource_name} is {res_build}."
            )
        if expected_lengths:
            _probe_indexed_out_of_bounds(
                resource,
                expected_lengths,
                resource_name,
                label,
                is_vcf=True,
                exclude_contigs=exempt_mito_contigs,
            )
        if not reference and not _builds_verified_match(expected_build, res_build):
            _warn_build_unverified(label, resource_name, expected_build, res_build)
        return

    res_build = _table_build(resource, resource_source=resource_source)
    if _builds_conflict(expected_build, res_build):
        raise UsageError(
            f"{label} reference/build mismatch: query VCF is {expected_build}, "
            f"but {resource_name} is {res_build}."
        )
    if expected_lengths and "CHROM" in fields and "POS" in fields:
        probed = _probe_indexed_out_of_bounds(
            resource,
            expected_lengths,
            resource_name,
            label,
            is_vcf=False,
            chrom_idx=fields.index("CHROM"),
            pos_idx=fields.index("POS"),
        )
        if not probed:
            _check_table_coordinate_bounds(
                resource, fields, expected_lengths, resource_name, label
            )
    is_non_allele_table = "REF" not in fields or "ALT" not in fields
    if (not reference or is_non_allele_table) and not _builds_verified_match(
        expected_build, res_build
    ):
        _warn_build_unverified(label, resource_name, expected_build, res_build)
