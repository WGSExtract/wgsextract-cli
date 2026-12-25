"""Translate the shared bcftools sex/PAR contract into caller intervals."""

import hashlib
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeVar

from wgsextract_cli.api._specs.call_variants import (
    VcfClair3Params,
    VcfDeepvariantParams,
    VcfGatkParams,
)
from wgsextract_cli.commands.call.setup import CallerSetup
from wgsextract_cli.commands.inspect.metrics import sample_sex
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.chromosomes import accession_names_enabled
from wgsextract_cli.core.ref_library.assets import read_fai_lengths, sequence_dictionary
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.region_selection import Intervals, selected_intervals
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.sample_ploidy import (
    accession_ploidy_rules,
    names_by_accession,
    ploidy_args,
    ploidy_contig_kind,
)
from wgsextract_cli.core.temp_directory import link_new_file, scratch_parent
from wgsextract_cli.core.utils import (
    UsageError,
    WGSExtractError,
    run_command,
    run_pipeline,
)


@dataclass(frozen=True)
class PloidyInterval:
    chrom: str
    start: int
    end: int
    ploidy: int


def _sex_contig(chrom: str) -> str | None:
    kind = ploidy_contig_kind(chrom)
    if not accession_names_enabled() and chrom.upper().startswith(("CM", "CP")):
        return None  # only RefSeq names have a sex without accession names
    return kind if kind in {"X", "Y", "M"} else None


def _policy(
    rows: list[list[str]], selected: Intervals, sex: str
) -> list[PloidyInterval]:
    rules = []
    try:
        for chrom, first_text, last_text, code, value in rows:
            if code in {sex, "*"}:
                start = int(first_text) - 1 if first_text != "*" else None
                end = int(last_text) if last_text != "*" else None
                ploidy = int(value)
                if (start is not None and start < 0) or (end is not None and end < 1):
                    raise ValueError
                if start is not None and end is not None and end <= start:
                    raise ValueError
                if ploidy not in {0, 1, 2}:
                    raise ValueError
                rules.append((chrom, start, end, ploidy))
    except ValueError as exc:
        raise WGSExtractError(
            "Malformed or unsupported reference ploidy rule."
        ) from exc
    named = {row[0] for row in rows}
    result: list[PloidyInterval] = []
    for chrom, spans in selected.items():
        # As in bcftools, an accession the table names keeps only its own rules.
        own = chrom in named and names_by_accession(chrom)
        key = None if own else _sex_contig(chrom)
        relevant = [
            row
            for row in rules
            if row[0] in {chrom, "*"}
            or (key is not None and _sex_contig(row[0]) == key)
        ]
        for start, end in spans:
            breaks = {start, end}
            for _, first, last, _ in relevant:
                for bound in (first, last):
                    if bound is not None:
                        breaks.add(max(start, min(end, bound)))
            points = sorted(breaks)
            for left, right in zip(points, points[1:], strict=False):
                matches = [
                    row
                    for row in relevant
                    if (row[1] is None or row[1] <= left)
                    and (row[2] is None or row[2] >= right)
                ]
                specific = [row for row in matches if row[0] != "*"]
                values = {row[3] for row in specific or matches} or {2}
                if len(values) != 1:
                    raise WGSExtractError(
                        "Overlapping reference ploidy rules disagree."
                    )
                ploidy = values.pop()
                if (
                    result
                    and result[-1].chrom == chrom
                    and result[-1].end == left
                    and result[-1].ploidy == ploidy
                ):
                    result[-1] = replace(result[-1], end=right)
                else:
                    result.append(PloidyInterval(chrom, left, right, ploidy))
    return result


def calling_ploidy(
    alignment: str,
    reference: str,
    library: ReferenceLibrary,
    directory: str,
    region: str | None,
    *,
    commas: bool = True,
    default_contigs: set[str] | frozenset[str] | None = None,
) -> list[PloidyInterval]:
    """Zero-based half-open intervals, including ploidy-zero exclusions.

    Sex resolution uses the same workspace override/inference as bcftools,
    refusing Unknown sex when the selected regions have sex-dependent ploidy.
    No scan is needed for an autosome-only or sex-independent request.
    """
    lengths = read_fai_lengths(reference)
    if not lengths:
        if reference.endswith(".gz") and not is_bgzf(reference):
            lengths = {
                row["SN"]: int(row["LN"])
                for row in sequence_dictionary(reference) or ()
            }
        else:
            from wgsextract_cli.core.fasta_index import build_fasta_indexes

            build_fasta_indexes(reference)
            lengths = read_fai_lengths(reference)
    if not lengths:
        raise WGSExtractError(
            "Cannot determine reference contigs for the ploidy policy."
        )
    try:
        selected = (
            selected_intervals(region, lengths, commas=commas) if region else None
        )
    except (ValueError, OSError) as exc:
        raise WGSExtractError(f"Invalid calling region: {exc}") from exc
    selected = (
        selected
        if selected is not None
        else {
            chrom: [(0, length)]
            for chrom, length in lengths.items()
            if default_contigs is None or chrom in default_contigs
        }
    )
    special = any(_sex_contig(chrom) in {"X", "Y"} for chrom in selected)
    if not special and not library.ploidy_file:
        return [
            PloidyInterval(
                chrom,
                start,
                end,
                1 if _sex_contig(chrom) == "M" else 2,
            )
            for chrom, spans in selected.items()
            for start, end in spans
        ]
    kind, source = ploidy_args(None, None, library, options=None)
    if kind == "--ploidy-file":
        text = Path(source).read_text(encoding="utf-8")
    else:
        from wgsextract_cli.core.ref_library.processing import _ploidy_content

        text = _ploidy_content(source)
    rows = [
        line.split()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not rows or any(len(row) != 5 for row in rows):
        raise WGSExtractError("Malformed reference library ploidy file.")
    sexes = {row[3] for row in rows}
    if not sexes <= {"M", "F", "*"} or ("*" not in sexes and sexes != {"M", "F"}):
        raise WGSExtractError(
            "This caller does not support a single-sex or custom-sex ploidy table. "
            "Provide M and F rules or a sex-neutral '*' fallback."
        )
    rows += accession_ploidy_rules(rows, selected)
    male, female = _policy(rows, selected, "M"), _policy(rows, selected, "F")
    if male == female:
        return female
    sex = sample_sex(alignment, directory, reference=reference)
    if sex is not None:
        current_result().add_metrics(calling_sex=sex)
    if sex not in {"Male", "Female"}:
        raise UsageError(
            f"Unknown sex for {alignment}: refusing sex-dependent ploidy. "
            "Declare sex with `library facts set --input FILE --sex Male|Female`, "
            "limit --region to sex-independent contigs, or use a sex-independent "
            "ploidy policy (for example, a sex-independent reference ploidy file "
            "or `call small --caller bcftools --ploidy 2`)."
        )
    return male if sex == "Male" else female


def haploid_contig_policy(
    alignment: str,
    reference: str,
    library: ReferenceLibrary,
    directory: str,
    intervals: list[PloidyInterval],
) -> list[PloidyInterval]:
    """Uncrop haploid contigs so deletions can see PAR beyond the selection."""
    haploid = {i.chrom for i in intervals if i.ploidy == 1}
    full = calling_ploidy(
        alignment,
        reference,
        library,
        directory,
        None,
        default_contigs=haploid,
    )
    return [i for i in intervals if i.chrom not in haploid] + full


def policy_sex(intervals: list[PloidyInterval]) -> str:
    """The sex a ploidy policy was made for: M when an X or Y interval is
    haploid, F when Y is excluded (ploidy 0), else "" (it doesn't say)."""
    sexes = {
        (_sex_contig(i.chrom), i.ploidy)
        for i in intervals
        if _sex_contig(i.chrom) in {"X", "Y"}
    }
    if ("X", 1) in sexes or ("Y", 1) in sexes:
        return "M"
    return "F" if ("Y", 0) in sexes else ""


def write_intervals(path: Path, intervals: list[PloidyInterval]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(f"{i.chrom}\t{i.start}\t{i.end}\n" for i in intervals)
    path = path.with_stem(f"{path.stem}-{hashlib.sha256(content.encode()).hexdigest()}")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".policy-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        try:
            link_new_file(temporary, path)
        except FileExistsError:
            if path.read_text(encoding="utf-8") != content:
                raise WGSExtractError(
                    f"Calling policy input has changed: {path}"
                ) from None
    finally:
        temporary.unlink(missing_ok=True)
    return str(path)


def require_diploid(intervals: list[PloidyInterval], caller: str) -> None:
    if any(i.ploidy != 2 for i in intervals):
        raise WGSExtractError(
            f"{caller} does not support this sex/PAR ploidy policy. "
            "Use the CPU GATK/Clair3 path or Google's DeepVariant pipeline."
        )


P = TypeVar("P", VcfClair3Params, VcfDeepvariantParams, VcfGatkParams)


@dataclass(frozen=True)
class GvcfEngine:
    """The engine that writes ``--reference-evidence gvcf``'s gVCF, as its
    provenance records it."""

    engine: str
    version: str
    bands: str = ""
    min_mapping_quality: int | None = None


def call_partitioned(
    params: P,
    setup: CallerSetup,
    name: str,
    run: Callable[[P, int, CallerSetup | None, bool, str | None], None],
    gvcf: GvcfEngine | None = None,
    *,
    gpu_ploidy: bool = False,
    allows_cram31: bool = False,
) -> None:
    """Run haploid and diploid jobs separately, then gather in reference order.

    ``run`` writes the VCF, and with ``gvcf`` the caller's raw gVCF at the
    path it is given. ``gpu_ploidy``: ``run`` calls a haploid partition on
    the GPU too. Each partition's gVCF is cut at its edges, gathered and
    published as ``<name>.g.vcf.gz`` with its provenance."""
    from wgsextract_cli.commands.call.setup import record_variants
    from wgsextract_cli.core.atomic_output import output_publication_scope
    from wgsextract_cli.core.output_checks import warn_if_no_variants
    from wgsextract_cli.core.variant_files import (
        ensure_vcf_indexed,
        publish_indexed_vcf,
    )

    from .reference_evidence import (
        caller_provenance,
        clip_gvcf,
        gather_gvcf,
        publish_callset,
        publish_gvcf,
        record_gvcf,
    )

    default_contigs = None
    if name == "clair3":
        from wgsextract_cli.commands.call.clair3 import _MAJOR_CONTIGS

        default_contigs = _MAJOR_CONTIGS
    intervals = calling_ploidy(
        str(params.input),
        setup.ref,
        setup.lib,
        setup.outdir,
        params.region,
        default_contigs=default_contigs,
    )
    active = {i.ploidy for i in intervals if i.ploidy}
    if not active:
        raise WGSExtractError("The sex/ploidy policy excludes every requested base.")
    from ._naming import vcf_output_name

    output = Path(
        setup.outdir, vcf_output_name(params.input, ("snp", "indel"), caller=name)
    )
    out_gvcf = Path(
        setup.outdir,
        vcf_output_name(params.input, ("snp", "indel"), caller=name, gvcf=True),
    )
    provenance = (
        caller_provenance(
            gvcf.engine,
            gvcf.version,
            intervals,
            # Clair3 calls chr1-22, X and Y unless told otherwise.
            params.region is not None or default_contigs is not None,
            bands=gvcf.bands,
            min_mapping_quality=gvcf.min_mapping_quality,
        )
        if gvcf
        else None
    )
    if active == {2} and all(i.ploidy == 2 for i in intervals):
        if provenance is None:
            run(params, 2, setup, True, None)
            return
        with (
            tempfile.TemporaryDirectory(
                dir=scratch_parent(setup.outdir), prefix=".wgse_gvcf_"
            ) as work,
            tempfile.TemporaryDirectory(
                dir=setup.outdir, prefix=".wgse_calls_"
            ) as publish,
        ):
            raw, cut = Path(work, "raw.g.vcf.gz"), Path(work, "cut.g.vcf.gz")
            with output_publication_scope():
                run(
                    replace(params, outdir=Path(publish)),
                    2,
                    replace(setup, outdir=publish),
                    False,
                    str(raw),
                )
                clip_gvcf(str(raw), intervals, setup.ref, str(cut))
                publish_gvcf(str(cut), str(Path(publish, out_gvcf.name)), provenance)
            publish_callset(Path(publish), output, out_gvcf)
        record_variants(
            str(output),
            "variants",
            warn_if_no_variants(str(output), setup.ref, params.region),
        )
        record_gvcf(str(out_gvcf))
        return
    if params.gpu and not gpu_ploidy:
        require_diploid(intervals, f"{name} --gpu")
    if getattr(params, "scatter", False):
        raise WGSExtractError(
            "GATK --scatter does not support sex/PAR ploidy partitions."
        )
    if name == "gatk" and not allows_cram31 and params.region is None:
        from wgsextract_cli.core.alignment.cram_staging import cram_version

        version = cram_version(str(params.input))
        if version is not None and version >= (3, 1):
            raise WGSExtractError(
                "Whole-genome GATK CRAM 3.1 ploidy partitions require BAM input. "
                "Convert to BAM first, or select a bounded --region."
            )
    from wgsextract_cli.core.dependency_checks import verify_dependencies

    verify_dependencies(["bcftools", "tabix", *(["samtools"] if gvcf else [])])
    called = [i for i in intervals if i.ploidy]
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(setup.outdir), prefix=".ploidy_"
    ) as work:
        parts: list[str] = []
        evidence: list[str] = []
        for ploidy in sorted(active):
            part = Path(work, str(ploidy))
            partition = [i for i in intervals if i.ploidy == ploidy]
            bed = write_intervals(part / "regions.bed", partition)
            raw = part / "raw.g.vcf.gz"
            # The final manifest must name only persistent outputs.
            with output_publication_scope():
                run(
                    replace(params, outdir=part, region=bed),
                    ploidy,
                    replace(setup, outdir=str(part)),
                    False,
                    str(raw) if gvcf else None,
                )
            bounded = str(part / "bounded.vcf.gz")
            # Callers may emit variants overlapping an interval edge; each POS
            # belongs to exactly one ploidy partition.
            run_command(
                [
                    "bcftools",
                    "view",
                    "-R",
                    bed,
                    "--regions-overlap",
                    "0",
                    "-Oz",
                    "-o",
                    bounded,
                    str(part / output.name),
                ]
            )
            ensure_vcf_indexed(bounded)
            parts.append(bounded)
            if gvcf:
                clipped = str(part / "bounded.g.vcf.gz")
                clip_gvcf(str(raw), partition, setup.ref, clipped, called)
                for suffix in ("", ".tbi"):
                    Path(f"{raw}{suffix}").unlink(missing_ok=True)
                evidence.append(clipped)
        with tempfile.TemporaryDirectory(
            dir=setup.outdir, prefix=".wgse_calls_"
        ) as publish:
            staged_vcf = Path(publish, output.name)
            run_pipeline(
                [
                    ["bcftools", "concat", "-a", "-Ou", *parts],
                    ["bcftools", "sort", "-T", work, "-Oz", "-o", staged_vcf, "-"],
                ],
                description="Partitioned variant gather",
                stderr_dir=work,
                fail_fast=True,
            )
            if provenance is None:
                publish_indexed_vcf(staged_vcf, output)
            else:
                gathered = str(Path(work, "gathered.g.vcf.gz"))
                gather_gvcf(evidence, work, gathered)
                ensure_vcf_indexed(staged_vcf)
                with output_publication_scope():
                    publish_gvcf(
                        gathered, str(Path(publish, out_gvcf.name)), provenance
                    )
                publish_callset(Path(publish), output, out_gvcf)
    record_variants(
        str(output),
        "variants",
        warn_if_no_variants(str(output), setup.ref, params.region),
    )
    if provenance:
        record_gvcf(str(out_gvcf))
