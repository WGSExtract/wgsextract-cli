"""Offline sex screening for first inspection and Y-lineage preflight."""

from __future__ import annotations

import csv
import re
import subprocess
import zipfile
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import unquote

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.alignment.metrics import IdxStat, contig_key, infer_sex_call
from wgsextract_cli.core.artifact_facts import (
    header_lengths,
    header_samples,
    index_paths,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.ref_library.lookup import restricted_hts_env
from wgsextract_cli.core.sample_facts import Fact
from wgsextract_cli.core.sample_types import Confidence, is_observed_sex
from wgsextract_cli.core.sample_workspace import SampleWorkspace, workspace_for
from wgsextract_cli.core.sex_inference import (
    coverage_windows,
    nonpar_interval,
    same_sex_assembly,
)
from wgsextract_cli.core.tool_commands import _tool_command_parts

_TIME_LIMIT = 3.0
_COUNT_LIMIT = 128
_ALIGNMENT_METHOD = "chrX/chrY depth"
_VARIANT_METHOD = "non-PAR chrX/chrY genotypes"
_KIT_METHOD = "DNA-test kit sex-chromosome markers"
_VARIANT_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz", ".bcf")
MULTISAMPLE_REASON = "the file does not describe exactly one sample"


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
        return cls(
            str(fact.value),
            fact.method
            or ("declared" if fact.source == "override" else "recorded evidence"),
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


def _output(command: list[str], deadline: float) -> str:
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command[0], _TIME_LIMIT)
    tool = get_tool_path(command[0])
    if not tool:
        raise FileNotFoundError(command[0])
    return subprocess.run(
        [*_tool_command_parts(tool), *command[1:]],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=restricted_hts_env(command, None),
    ).stdout


def _alignment(
    path: Path,
    indexed: str,
    kind: str,
    ref: Path | None,
    output: Callable[[list[str]], str],
) -> SexEvidence:
    header = output(["samtools", "view", "-H", str(path)])
    if len(header_samples(header, kind)) > 1:
        return SexEvidence(method=MULTISAMPLE_REASON)
    if kind == "cram":
        if ref and not read_scope.may_follow(ref):
            return SexEvidence(
                method="the CRAM reference is outside the allowed folders"
            )
        # A local @SQ UR is another file the tool might follow when decoding.
        for uri in re.findall(r"^@SQ\t[^\n]*\tUR:([^\t\n]+)", header, re.MULTILINE):
            local = unquote(uri.removeprefix("file://"))
            if not read_scope.may_follow(local):
                return SexEvidence(
                    method="the CRAM reference is outside the allowed folders"
                )
    rows = [
        IdxStat(name=name, length=length, mapped=0, unmapped=0)
        for name, length in header_lengths(header).items()
    ]
    call = infer_sex_call(
        rows,
        alignment=indexed,
        reference=str(ref) if ref else None,
        quick_output=output,
    )
    return SexEvidence(
        call.sex,
        _ALIGNMENT_METHOD if call.sex != "Unknown" else call.method,
        call.confidence,
    )


def _window_genotypes(
    indexed: str,
    contig: str,
    interval: tuple[int, int],
    output: Callable[[list[str]], str],
) -> list[tuple[str, ...]]:
    start, end = interval
    query = output(
        [
            "bcftools",
            "query",
            "-r",
            f"{contig}:{start}-{end}",
            "-f",
            r"%POS\t%REF\t%ALT\t%FILTER[\t%GT]\n",
            indexed,
        ]
    )
    sites: dict[str, tuple[str, ...]] = {}
    for row in query.splitlines():
        position, ref, alt, passed, gt = row.split("\t")
        if not start <= int(position) <= end or passed not in {".", "PASS"}:
            continue
        if ref not in {"A", "C", "G", "T"} or alt not in {
            "A",
            "C",
            "G",
            "T",
            "<NON_REF>",
            "<*>",
            ".",
        }:
            continue
        alleles = tuple(re.split(r"[/|]", gt))
        if any(allele not in {"0", "1", "."} for allele in alleles):
            continue
        if alt not in {"A", "C", "G", "T"} and "1" in alleles:
            continue
        sites.setdefault(position, alleles)
        if len(sites) >= _COUNT_LIMIT:
            break
    return list(sites.values())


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
    windows: dict[str, list[list[tuple[str, ...]]]] = {}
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
        gt for window in windows["X"] for gt in window if "." not in gt and "1" in gt
    ]
    het_x = sum(len(gt) == 2 and len(set(gt)) == 2 for gt in called_x)
    y = [gt for window in windows["Y"] for gt in window]
    called_y = sum(set(gt) == {"1"} for gt in y)
    if len(called_x) >= 30 and sum(bool(window) for window in windows["X"]) >= 2:
        if (
            het_x / len(called_x) <= 0.02
            and called_y >= 12
            and sum(any(set(gt) == {"1"} for gt in window) for window in windows["Y"])
            >= 2
        ):
            return SexEvidence("Male", _VARIANT_METHOD, "medium")
        # No records on Y is not evidence that Y was assayed.
        if (
            het_x >= 12
            and het_x / len(called_x) >= 0.20
            and len(y) >= 20
            and sum(bool(window) for window in windows["Y"]) >= 2
            and all(all(allele == "." for allele in gt) for gt in y)
        ):
            return SexEvidence("Female", _VARIANT_METHOD, "medium")
    return SexEvidence(method="insufficient or conflicting non-PAR genotypes")


def detect_sex(
    path: Path, *, ref: Path | None = None, raw: bool = False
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
            return SexEvidence(
                method="insufficient DNA-test kit sex-chromosome markers"
            )
        lower = path.name.lower()
        kind = path.suffix.lower()[1:]
        if lower.endswith(_VARIANT_SUFFIXES):
            kind = "bcf" if kind == "bcf" else "vcf"
        elif kind not in {"bam", "cram"}:
            return SexEvidence(method="this file type has no quick sex detector")
        indexes = index_paths(path, kind)
        if not indexes:
            return SexEvidence(method="no local index; sex was not checked")
        indexed = f"{path}##idx##{indexes[0]}"
        deadline = monotonic() + _TIME_LIMIT

        def output(command: list[str]) -> str:
            return _output(command, deadline)

        if kind in {"bam", "cram"}:
            return _alignment(path, indexed, kind, ref, output)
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


def file_sex(
    path: Path,
    *,
    ref: Path | None = None,
    raw: bool = False,
    workspace: SampleWorkspace | None = None,
    record: bool = True,
) -> tuple[SexEvidence, SexEvidence | None]:
    """Effective and observed evidence; a declaration does not hide a detection."""
    workspace = workspace or workspace_for(path)
    safe = workspace is not None and read_scope.may_follow(workspace.path)
    observed = workspace.detected("sex", path) if workspace and safe else None
    if observed and observed.value == "Unknown":
        observed = None
    evidence = (
        SexEvidence.from_fact(observed)
        if observed
        else detect_sex(path, ref=ref, raw=raw)
    )
    if evidence.method == MULTISAMPLE_REASON:
        return evidence, evidence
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
    declared = workspace.overrides(path).get("sex") if workspace and safe else None
    if declared is not None:
        return SexEvidence(declared, "declared", "high", True), evidence
    return evidence, evidence
