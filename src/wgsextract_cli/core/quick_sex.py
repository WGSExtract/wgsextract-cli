"""Offline sex screening for first inspection and Y-lineage preflight."""

from __future__ import annotations

import csv
import re
import subprocess
import sys
import zipfile
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import unquote

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.metrics import (
    IdxStat,
    cached_sex_call,
    contig_key,
    infer_sex_call,
)
from wgsextract_cli.core.artifact_facts import (
    header_lengths,
    header_samples,
    index_paths,
    read_header,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.process_registry import run_captured
from wgsextract_cli.core.ref_library.assets import read_fai_lengths
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.sample_facts import Fact
from wgsextract_cli.core.sample_state import WorkspaceState
from wgsextract_cli.core.sample_types import Confidence, is_observed_sex
from wgsextract_cli.core.sample_workspace import SampleWorkspace, workspace_for
from wgsextract_cli.core.sex_inference import (
    coverage_windows,
    nonpar_interval,
    same_sex_assembly,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.variant_files import is_vcf_path

DEFAULT_TIME_LIMIT = 3.0
WINDOWS_TIME_LIMIT = 10.0
TIME_LIMIT: float | None = None
_REFERENCED_CRAM_TIME_LIMIT = 30.0
_VARIANTS_PER_WINDOW = 128
_ALIGNMENT_METHOD = "chrX/chrY depth"
_VARIANT_METHOD = "non-PAR chrX/chrY genotypes"
_CFASTA_METHOD = "non-PAR chrX/chrY consensus calls"
_KIT_METHOD = "microarray sex-chromosome markers"
_CFASTA_MAX_UNINDEXED_BYTES = 2 * 1024 * 1024
_CFASTA_HET_CHARS = frozenset("RYSWKMryswkm")
_LEGACY_METHODS = {
    "DNA-test kit sex-chromosome markers": _KIT_METHOD,
    "insufficient DNA-test kit sex-chromosome markers": (
        "insufficient microarray sex-chromosome markers"
    ),
}
_BASES = frozenset("ACGT")
_GVCF_ALTS = {"<NON_REF>", "<*>"}
_REFERENCE_ALTS = _GVCF_ALTS | {"."}
MULTISAMPLE_REASON = "the file could not be confirmed to describe exactly one sample"


@dataclass(frozen=True)
class SexEvidence:
    value: str = "Unknown"
    method: str = "no sex-chromosome evidence"
    confidence: Confidence = "low"
    declared: bool = False

    @classmethod
    def from_fact(cls, fact: Fact) -> SexEvidence:
        confidence: Confidence = (
            "high"
            if fact.confidence == "high"
            else "medium"
            if fact.confidence == "medium"
            else "low"
        )
        method = fact.method or (
            "declared" if fact.source == "override" else "recorded evidence"
        )
        return cls(
            str(fact.value),
            _LEGACY_METHODS.get(method, method),
            confidence,
            fact.source == "override",
        )

    @property
    def supported(self) -> bool:
        return self.value in {"Male", "Female"} and (
            self.declared or self.confidence != "low"
        )


def combine_sex(evidence: Iterable[SexEvidence]) -> SexEvidence:
    """A declaration wins; conflicting declarations or measurements do not vote."""
    items = list(evidence)
    declared = [item for item in items if item.declared]
    relevant = declared or [item for item in items if item.supported]
    if len({item.value for item in relevant}) > 1:
        return SexEvidence(method="files disagree about sample sex")
    if relevant:
        return max(relevant, key=lambda item: item.confidence == "high")
    if len(items) == 1:
        return items[0]
    return SexEvidence(method="no conclusive sex evidence across files")


def _time_limit() -> float:
    """Default quick-screen budget; Windows needs headroom for multi-window spawns."""
    if TIME_LIMIT is not None:
        return TIME_LIMIT
    return WINDOWS_TIME_LIMIT if sys.platform == "win32" else DEFAULT_TIME_LIMIT


def _output(command: list[str], deadline: float, budget: float | None = None) -> str:
    checkpoint()
    tool = get_tool_path(command[0])
    if not tool:
        raise FileNotFoundError(command[0])
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(
            command[0], _time_limit() if budget is None else budget
        )
    env = restricted_hts_env(command, None)
    return run_captured(
        [*_tool_command_parts(tool), *command[1:]],
        check=True,
        timeout=timeout,
        env=dict(env) if env is not None else None,
        checkpoint=checkpoint,
    ).stdout


def _indexed_fasta(ref: Path) -> bool:
    if "##idx##" in str(ref):
        return False
    paths = [ref, Path(f"{ref}.fai")]
    if ref.name.lower().endswith((".gz", ".bgz")):
        paths.append(Path(f"{ref}.gzi"))
    return all(read_scope.may_follow(path) and path.is_file() for path in paths)


def _alignment(
    path: Path,
    indexed: str,
    kind: str,
    ref: Path | None,
    output: Callable[[list[str]], str],
    *,
    full_alignment: bool,
) -> SexEvidence:
    header = output(["samtools", "view", "-H", str(path)])
    if len(header_samples(header, kind)) > 1:
        return SexEvidence(method=MULTISAMPLE_REASON)
    lengths = header_lengths(header)
    if kind == "cram":
        if ref:
            if not _indexed_fasta(ref):
                return SexEvidence(
                    method="the CRAM reference is not indexed or is outside the allowed folders"
                )
            # HTSlib falls back to the header URI for contigs absent from the
            # FASTA. Multi-reference slices can need more than the queried contig.
            indexed_lengths = read_fai_lengths(ref)
            if not lengths or any(
                length <= 0 or indexed_lengths.get(name) != length
                for name, length in lengths.items()
            ):
                return SexEvidence(
                    method="the supplied FASTA does not match all CRAM contigs"
                )
        else:
            for uri in re.findall(r"^@SQ\t[^\n]*\tUR:([^\t\n]+)", header, re.MULTILINE):
                local = Path(unquote(uri.removeprefix("file://")))
                if not read_scope.may_follow(local):
                    return SexEvidence(
                        method="the CRAM reference is outside the allowed folders"
                    )
                if local.is_file() and not _indexed_fasta(local):
                    return SexEvidence(method="the CRAM reference is not indexed")
    rows = [
        IdxStat(name=name, length=length, mapped=0, unmapped=0)
        for name, length in lengths.items()
    ]
    call = infer_sex_call(
        rows,
        alignment=indexed,
        reference=str(ref) if ref and kind == "cram" else None,
        quick_output=output,
        allow_low_pass=full_alignment,
    )
    return SexEvidence(
        call.sex,
        _ALIGNMENT_METHOD
        if call.sex != "Unknown" and "low-pass" not in call.method
        else call.method,
        call.confidence,
    )


@dataclass(frozen=True)
class _WindowGenotypes:
    variants: list[tuple[str, ...]]
    no_call_sites: int
    explicit_no_call_bases: int
    has_nonmissing_allele: bool

    @property
    def has_records(self) -> bool:
        return bool(self.no_call_sites or self.has_nonmissing_allele)


def _window_genotypes(
    indexed: str,
    contig: str,
    interval: tuple[int, int],
    output: Callable[[list[str]], str],
) -> _WindowGenotypes:
    start, end = interval
    query = output(
        [
            "bcftools",
            "query",
            "--allow-undef-tags",
            "-r",
            f"{contig}:{start}-{end}",
            "-f",
            r"%POS\t%END\t%REF\t%ALT\t%FILTER[\t%GT\t%FT]\n",
            indexed,
        ]
    )
    variants: dict[int, tuple[str, ...]] = {}
    no_call_sites = 0
    last_no_call_pos = None
    no_call_bases = 0
    no_call_through = start - 1
    has_nonmissing_allele = False
    for row in query.splitlines():
        fields = row.split("\t")
        if len(fields) < 6:
            continue
        position, last, ref, alt, passed, gt = fields[:6]
        sample_ft = fields[6] if len(fields) > 6 else "."
        if (
            passed not in {".", "PASS"}
            or sample_ft not in {".", "PASS", ""}
            or ref not in _BASES
        ):
            continue
        primary, sep, symbolic = alt.partition(",")
        variant = primary in _BASES and (not sep or symbolic in _GVCF_ALTS)
        if not variant and alt not in _REFERENCE_ALTS:
            continue
        alleles = tuple(re.split(r"[/|]", gt))
        if any(allele not in {"0", "1", "."} for allele in alleles):
            continue
        if not variant and "1" in alleles:
            continue
        pos = int(position)
        block = alt in _GVCF_ALTS
        stop = int(last) if block else pos
        if stop < start or pos > end:
            continue
        if all(allele == "." for allele in alleles):
            if pos != last_no_call_pos:
                no_call_sites += 1
                last_no_call_pos = pos
            if block:
                # Count the union of no-call blocks clipped to this window.
                left = max(pos, start, no_call_through + 1)
                right = min(stop, end)
                no_call_bases += max(0, right - left + 1)
                no_call_through = max(no_call_through, right)
        else:
            has_nonmissing_allele = True
        # Dense reference blocks must not use up the variant sample. Keep
        # scanning even after the cap: later Y records may contradict no-calls.
        if variant and len(variants) < _VARIANTS_PER_WINDOW:
            variants.setdefault(pos, alleles)
    return _WindowGenotypes(
        list(variants.values()), no_call_sites, no_call_bases, has_nonmissing_allele
    )


def _variants(indexed: str, output: Callable[[list[str]], str]) -> SexEvidence:
    header = output(["bcftools", "view", "-h", indexed])
    if len(header_samples(header, "vcf")) != 1:
        return SexEvidence(method=MULTISAMPLE_REASON)
    by_chrom = {
        contig_key(name): (name, length)
        for name, length in header_lengths(header).items()
    }
    if not same_sex_assembly(
        by_chrom.get("X", ("", 0))[1], by_chrom.get("Y", ("", 0))[1]
    ):
        return SexEvidence(method="missing recognised chrX/chrY assembly coordinates")
    windows: dict[str, list[_WindowGenotypes]] = {}
    for chrom in ("X", "Y"):
        contig, length = by_chrom.get(chrom, ("", 0))
        bounds = nonpar_interval(chrom, length)
        if bounds is None:
            return SexEvidence(
                method="missing recognised chrX/chrY assembly coordinates"
            )
        windows[chrom] = [
            _window_genotypes(indexed, contig, interval, output)
            for interval in coverage_windows(*bounds, count=4, width=500_000)
        ]
    called_x = [
        gt
        for window in windows["X"]
        for gt in window.variants
        if "." not in gt and "1" in gt
    ]
    het_x = sum(len(gt) == 2 and len(set(gt)) == 2 for gt in called_x)
    y_windows = windows["Y"]
    y = [gt for window in y_windows for gt in window.variants]
    called_y = sum(set(gt) == {"1"} for gt in y)
    if len(called_x) >= 30 and sum(window.has_records for window in windows["X"]) >= 2:
        if (
            het_x / len(called_x) <= 0.02
            and called_y >= 12
            and sum(
                any(set(gt) == {"1"} for gt in window.variants) for window in y_windows
            )
            >= 2
        ):
            return SexEvidence("Male", _VARIANT_METHOD, "medium")
        # No records on Y is not evidence that Y was assayed.
        if (
            het_x >= 12
            and het_x / len(called_x) >= 0.20
            and (
                sum(window.no_call_sites for window in y_windows) >= 20
                or sum(window.explicit_no_call_bases for window in y_windows) >= 50_000
            )
            and sum(window.no_call_sites > 0 for window in y_windows) >= 2
            and not any(window.has_nonmissing_allele for window in y_windows)
        ):
            return SexEvidence("Female", _VARIANT_METHOD, "medium")
    return SexEvidence(method="insufficient or conflicting non-PAR genotypes")


def _cfasta_window_stats(seq: str) -> tuple[int, int]:
    """Return ``(called_bases, het_snv_bases)`` in a ``.cfa`` sequence slice."""
    unread = seq.count("N") + seq.count("n")
    called = len(seq) - unread
    if called <= 0:
        return 0, 0
    hets = sum(seq.count(ch) for ch in _CFASTA_HET_CHARS)
    return called, hets


def _cfasta(path: Path) -> SexEvidence:
    """Bounded non-PAR chrX/chrY sex screening on an indexed (or tiny) ``.cfa``."""
    from wgsextract_cli.core.raw.reader import ConsensusFastaReader

    for suffix in (".fai", ".gzi"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists() and not read_scope.may_follow(sidecar):
            return SexEvidence(method="the input is unavailable for sex screening")

    with ConsensusFastaReader(path) as reader:
        if reader.metadata.get("uncalled", "").strip().lower() == "ref":
            return SexEvidence(
                method="reference-filled cFASTA cannot infer sex from callability"
            )
        if reader.indexed:
            by_chrom = {
                contig_key(name): (name, length)
                for name, length in reader.contig_lengths.items()
            }
            x_name, x_len = by_chrom.get("X", ("", 0))
            y_name, y_len = by_chrom.get("Y", ("", 0))
            if not same_sex_assembly(x_len, y_len):
                return SexEvidence(
                    method="missing recognised chrX/chrY assembly coordinates"
                )
            x_bounds = nonpar_interval("X", x_len)
            y_bounds = nonpar_interval("Y", y_len)
            if x_bounds is None or y_bounds is None:
                return SexEvidence(
                    method="missing recognised chrX/chrY assembly coordinates"
                )
            x_entry = reader.main_contigs[x_name]
            y_entry = reader.main_contigs[y_name]
            x_called = x_hets = 0
            for start, end in coverage_windows(*x_bounds, count=4, width=500_000):
                c, h = _cfasta_window_stats(
                    reader.fetch_raw_slice(x_entry, start - 1, end)
                )
                x_called += c
                x_hets += h
            y_called = y_total = 0
            for start, end in coverage_windows(*y_bounds, count=4, width=500_000):
                seg = reader.fetch_raw_slice(y_entry, start - 1, end)
                c, _ = _cfasta_window_stats(seg)
                y_called += c
                y_total += len(seg)
        elif (
            not reader.compressed and path.stat().st_size <= _CFASTA_MAX_UNINDEXED_BYTES
        ):
            x_seq = y_seq = ""
            for header, seq, _ins in reader.iter_contigs():
                key = contig_key(header.name)
                if key == "X":
                    x_seq = seq
                elif key == "Y":
                    y_seq = seq
            if not x_seq or not y_seq:
                return SexEvidence(
                    method="missing recognised chrX/chrY assembly coordinates"
                )
            if same_sex_assembly(len(x_seq), len(y_seq)):
                if xb := nonpar_interval("X", len(x_seq)):
                    x_seq = x_seq[xb[0] - 1 : xb[1]]
                if yb := nonpar_interval("Y", len(y_seq)):
                    y_seq = y_seq[yb[0] - 1 : yb[1]]
            x_called, x_hets = _cfasta_window_stats(x_seq)
            y_called, _ = _cfasta_window_stats(y_seq)
            y_total = len(y_seq)
        else:
            return SexEvidence(method="no local index; sex was not checked")

    y_frac = (y_called / y_total) if y_total > 0 else 0.0
    if x_called >= 50:
        x_het_rate = x_hets / x_called
        if x_het_rate < 0.0002 and y_called >= 50 and y_frac >= 0.05:
            return SexEvidence("Male", _CFASTA_METHOD, "medium")
        if x_het_rate >= 0.0002 and y_total >= 50 and y_frac < 0.01:
            return SexEvidence("Female", _CFASTA_METHOD, "medium")
    return SexEvidence(method="insufficient or conflicting non-PAR consensus calls")


def screen_vcf_sex(path: str | Path) -> SexEvidence:
    """Quality-filtered, distributed non-PAR chrX/chrY sex screen on an indexed VCF/BCF."""
    target = Path(path).absolute()
    if not target.is_file() or "##idx##" in str(target):
        return SexEvidence(method="the input is unavailable for sex screening")
    kind = "bcf" if target.suffix.lower() == ".bcf" else "vcf"
    indexes = index_paths(target, kind)
    if not indexes:
        return SexEvidence(method="no local index; sex was not checked")
    indexed = f"{target}##idx##{indexes[0]}"
    budget = _time_limit()
    deadline = monotonic() + budget

    def output(command: list[str]) -> str:
        return _output(command, deadline, budget)

    try:
        return _variants(indexed, output)
    except (OSError, ValueError, subprocess.SubprocessError, WGSExtractError):
        return SexEvidence(method="local sex-chromosome evidence could not be read")


def detect_sex(
    path: Path,
    *,
    ref: Path | None = None,
    raw: bool = False,
    full_alignment: bool = False,
) -> SexEvidence:
    """Read bounded, local evidence only. Never build an index or write input files."""
    path = path.absolute()
    if not read_scope.may_follow(path) or not path.is_file() or "##idx##" in str(path):
        return SexEvidence(method="the input is unavailable for sex screening")
    try:
        if raw:
            from wgsextract_cli.core.microarray.raw_info import quick_raw_sex

            sex = quick_raw_sex(path)
            if sex:
                return SexEvidence(sex.split()[0], _KIT_METHOD, "medium")
            return SexEvidence(method="insufficient microarray sex-chromosome markers")
        from wgsextract_cli.core.raw.reader import is_cfasta_path

        if is_cfasta_path(path):
            return _cfasta(path)
        kind = path.suffix.lower()[1:]
        if is_vcf_path(path):
            kind = "bcf" if kind == "bcf" else "vcf"
        elif kind not in {"bam", "cram"}:
            return SexEvidence(method="this file type has no quick sex detector")
        indexes = index_paths(path, kind)
        if not indexes:
            return SexEvidence(method="no local index; sex was not checked")
        indexed = f"{path}##idx##{indexes[0]}"
        # A reference-dependent CRAM may reload a compressed reference
        # contig per window. Keep browsing bounded by the quick budget.
        budget = (
            _REFERENCED_CRAM_TIME_LIMIT
            if kind == "cram" and ref is not None and full_alignment
            else _time_limit()
        )
        deadline = monotonic() + budget

        def output(command: list[str]) -> str:
            return _output(command, deadline, budget)

        if kind in {"bam", "cram"}:
            return _alignment(
                path, indexed, kind, ref, output, full_alignment=full_alignment
            )
        return _variants(indexed, output)
    except (
        OSError,
        EOFError,
        ValueError,
        csv.Error,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
        zlib.error,
        WGSExtractError,
    ):
        return SexEvidence(method="local sex-chromosome evidence could not be read")


def verified_single_sample_variant(path: Path) -> bool:
    """Confirm a VCF/BCF's scope without requiring an index or scanning records."""
    if not read_scope.may_follow(path) or not path.is_file():
        return False
    kind = "bcf" if path.suffix.casefold() == ".bcf" else "vcf"
    header = read_header(path, kind)
    return bool(header and len(header_samples(header, kind)) == 1)


def file_sex(
    path: Path,
    *,
    ref: Path | None = None,
    raw: bool = False,
    workspace: SampleWorkspace | None = None,
    record: bool = True,
    outdir: Path | None = None,
    full_alignment: bool = False,
    doc: WorkspaceState | None = None,
) -> tuple[SexEvidence, SexEvidence | None]:
    """Effective and observed evidence; a declaration does not hide a detection."""
    workspace = workspace or workspace_for(path)
    safe = (
        workspace is not None
        and read_scope.may_follow(workspace.path)
        and read_scope.may_follow(path)
    )
    evidence = None
    observed = None
    if safe and is_vcf_path(path) and not verified_single_sample_variant(path):
        # A folder describes one person, not every column of a cohort VCF.
        # The sample header is available without a variant index.
        evidence = SexEvidence(method=MULTISAMPLE_REASON)
    if evidence is None and workspace and safe:
        observed = workspace.detected("sex", path, doc=doc)
    if observed and observed.value == "Unknown":
        observed = None
    if observed:
        evidence = SexEvidence.from_fact(observed)
    if (
        evidence is None
        and path.suffix.lower() in {".bam", ".cram"}
        and read_scope.may_follow(path)
    ):
        cached = cached_sex_call(str(path), str(outdir) if outdir else None)
        if cached and cached.sex != "Unknown" and cached.confidence != "low":
            evidence = SexEvidence(cached.sex, cached.method, cached.confidence)
    if evidence is None:
        evidence = detect_sex(path, ref=ref, raw=raw, full_alignment=full_alignment)
    # A thin quick screen must not prevent a later full (low-pass) measurement.
    if (
        not observed
        and workspace
        and safe
        and record
        and evidence.supported
        and is_observed_sex(evidence.value)
    ):
        workspace.record(
            "sex",
            path,
            evidence.value,
            method=evidence.method,
            confidence=evidence.confidence,
        )
    if workspace and safe:
        overrides = (
            workspace.file_overrides(path, doc)
            if evidence.method == MULTISAMPLE_REASON
            else workspace.overrides(path, doc)
        )
        if (declared := overrides.get("sex")) is not None:
            return SexEvidence(declared, "declared", "high", True), evidence
    return evidence, evidence
