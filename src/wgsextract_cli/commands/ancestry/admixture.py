"""`ancestry admixture`: admixture-style ancestry proportions of one sample.

The sample's genotypes at the ancestry reference's ~187,000 LD-pruned SNPs
(core/ancestry_reference.py) are projected onto the reference's fixed
ADMIXTURE allele frequencies at K=7 and K=12 (core/ancestry.py). Inputs:

- BAM/CRAM: reads at the sites (``bcftools mpileup``), as genotype
  likelihoods at the sample's own read error rate, so low coverage widens the
  intervals with little bias (#2257);
- VCF: the sample's calls. A variants-only VCF omits hom-ref sites, so its
  missing sites are hom-ref only when it is a whole-genome call set (as `qc
  relate` decides); otherwise ancestry from it would be biased and it is
  refused. An all-sites VCF's missing sites are unknown. With reference
  evidence (a gVCF input, or the gVCF its caller published beside it), a
  missing site is hom-ref only where the gVCF calls it callable reference;
- microarray raw data (23andMe, AncestryDNA, FTDNA, MyHeritage...): the
  genotypes at the chip's markers that are reference sites, with known
  reverse-strand calls corrected and strand-ambiguous dosages omitted
  (_ancestry_microarray.py);
- a consensus FASTA (.cfa.gz, `consensus cfasta`): its calls at the sites.

``--paint`` also paints each chromosome with local ancestry (_painting.py).
It reads a BAM/CRAM or gVCF through the sample's consensus FASTA, made first
when missing (_cfasta.py), except a BAM/CRAM too shallow for diploid calls,
which is painted from its reads' genotype likelihoods.

See docs/ancestry.md.
"""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

import io
import logging
import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Final

import numpy as np

if TYPE_CHECKING:
    from wgsextract_cli.core.pgs import IntervalIndex

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._runtime import cancel_event
from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
from wgsextract_cli.commands.ancestry._ancestry_card import render_card_html
from wgsextract_cli.core import (
    ancestry,
    ancestry_reference,
    genotype_qc,
    reference_evidence,
    sample_workspace,
    variant_confidence,
)
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_group_samples
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.builds import canonical_build, resolve_build
from wgsextract_cli.core.chromosomes import chromosome_aliases, chromosome_name
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.paths import absolute_path, expand_path
from wgsextract_cli.core.raw.cfasta_ancestry import extract_cfasta_admixture_dosages
from wgsextract_cli.core.ref_library.assets import (
    input_stem,
)
from wgsextract_cli.core.reference_resolver import (
    ReferenceLibrary,
    header_contig_lengths,
    read_fai_lengths,
)
from wgsextract_cli.core.result_card import set_card_html, set_card_title
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import (
    WGSExtractError,
    popen,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    calculate_bam_md5,
    is_vcf_path,
    vcf_header_chromosomes,
    verify_paths_exist,
)
from wgsextract_cli.core.vcf_input import is_gvcf
from wgsextract_cli.core.vcf_samples import (
    header_samples,
    sample_file_args,
    vcf_sample_index,
)
from wgsextract_cli.core.working_copies import (
    AccessPattern,
    slow_source,
    working_alignment,
    working_cram_reference,
)
from wgsextract_cli.policy import default_clinical_disclaimer

from ..health.common import open_alignment
from . import _cfasta, _painting
from ._ancestry_microarray import microarray_genotypes
from ._relate_vcf import (
    VARIANTS_ONLY_MAX_REF_RECORDS,
    WGS_MIN_AUTOSOMES,
    WGS_MIN_DENSITY,
    WGS_MIN_RATIO,
    record_density,
)

FACT: Final = "ancestry"
GUIDE = "docs/ancestry.md"
# Sites with data below which the proportions are refused, and below which
# they are reported with a warning (docs/ancestry.md, measured in #620).
MIN_SITES = 2_000
WARN_SITES = 10_000
# Mean reads per panel site, uncovered ones included, below which the estimate
# is at most of medium confidence: small shares fade (measured in #2257).
HIGH_CONFIDENCE_DEPTH = 1.0
_PASSING = (".", "PASS")
# The regional view's `k` value, metric prefix and card section; a View is
# (K or REGIONS_VIEW, projection, its components).
REGIONS_VIEW = "regions"
View = tuple[str, ancestry.Projection, list[ancestry_reference.Component]]
_SLUG = re.compile(r"[^a-z0-9]+")
# Python 3.15's dataclasses resolve a field annotation's names; the alias keeps
# numpy unloaded.
type _Array = np.ndarray


@dataclass(frozen=True)
class Genotypes:
    """The sample's data at the reference sites it covers."""

    rows: _Array  # rows of the reference arrays, in genome order
    likelihoods: _Array  # (n, 3)
    build: str
    method: str
    sites_available: int  # reference sites on the input's build
    depth: float | None = None  # mean reads per covered site (BAM/CRAM)
    read_error: float | None = None  # the fitted rate (BAM/CRAM)
    # The gVCF that decided the sites the VCF doesn't list, and their states.
    reference_evidence: dict[str, Any] | None = None


def _slug(name: str) -> str:
    return _SLUG.sub("_", name.lower()).strip("_")


def _input_kind(path: str) -> str:
    lower = path.lower()
    if lower.endswith((".bam", ".cram")):
        return "alignment"
    if _cfasta.is_cfasta(path):
        return "cfasta"
    if is_vcf_path(path):
        return "vcf"
    return "microarray"


def _index(
    items: Iterable[tuple[tuple[str, int], int]],
) -> dict[tuple[str, int], list[int]]:
    """Site rows by (contig, position); a few positions have two SNPs."""
    index: dict[tuple[str, int], list[int]] = {}
    for key, row in items:
        index.setdefault(key, []).append(row)
    return index


def _given_build(params: AncestryAdmixtureParams) -> str | None:
    return canonical_build(params.build) if params.build else None


def _contig(chrom: int, chr_prefix: bool) -> str:
    return chromosome_name(str(chrom), prefixed=chr_prefix)


# --- BAM / CRAM ---------------------------------------------------------------


def _diagnostic_tail(stderr: IO[bytes]) -> str:
    size = stderr.seek(0, io.SEEK_END)
    stderr.seek(max(0, size - 3200))
    return stderr.read().decode(errors="replace")[-800:]


def _pileup(
    path: str, reference: str, regions: Path, contig: str
) -> Iterator[tuple[int, str, str, list[int]]]:
    """(pos, REF, ALTs, AD) of the sites in ``regions`` (one contig's) with
    reads."""
    mpileup = ["bcftools", "mpileup", "-f", reference, "-R", str(regions), "-a", "FORMAT/AD", "-B", "-I", "-q", "20", "-Q", "20",
               "-d", "500", "-Ou", path]  # fmt: skip
    query = ["bcftools", "query", "-f", "%POS\t%REF\t%ALT\t[%AD]\n"]
    with (
        tempfile.TemporaryFile(dir=regions.parent) as pile_stderr,
        tempfile.TemporaryFile(dir=regions.parent) as query_stderr,
        popen(mpileup, stdout=subprocess.PIPE, stderr=pile_stderr) as pile,
    ):
        with popen(
            query,
            stdin=pile.stdout,
            stdout=subprocess.PIPE,
            stderr=query_stderr,
            text=True,
        ) as q:
            assert pile.stdout is not None and q.stdout is not None
            pile.stdout.close()
            for line in q.stdout:
                pos, ref, alts, ad = line.rstrip("\n").split("\t")
                yield (
                    int(pos),
                    ref,
                    alts,
                    [int(x) if x != "." else 0 for x in ad.split(",")],
                )
        errors = []
        for tool, status, stderr in (
            ("mpileup", pile.wait(), pile_stderr),
            ("query", q.returncode, query_stderr),
        ):
            if status:
                errors.append(
                    f"bcftools {tool} failed on {contig}: {_diagnostic_tail(stderr)}"
                )
        if errors:
            raise WGSExtractError("\n".join(errors))


def _require_one_sample(path: str, reference: str | None = None) -> None:
    samples = sorted(read_group_samples(get_bam_header(path, reference) or ""))
    if len(samples) > 1:
        raise WGSExtractError(
            "ancestry admixture needs a single-sample alignment; "
            f"{Path(path).name} has read groups of {len(samples)} samples "
            f"({', '.join(samples)})."
        )


def _alignment_genotypes(
    params: AncestryAdmixtureParams,
    reference: ancestry_reference.SiteReference,
    work: Path,
    read_error: float | None = None,
    *,
    copies: ExitStack | None = None,
) -> tuple[Genotypes, str, str | None]:
    """The reads at the sites of ``reference``, as likelihoods at
    ``read_error``; without one it is fitted, which needs the K=7 view."""
    aln = open_alignment(params, purpose="ancestry admixture", any_build=True)
    _require_one_sample(aln.path, aln.reference)
    build = resolve_build(
        params.build,
        aln.lengths,
        header=aln.header or None,
        allowed=("hg19", "hg38", "t2t"),
        source=Path(aln.path).name,
        require=True,
    )
    assert build is not None
    fasta = aln.require_reference()
    sites = reference.sites(build)
    verify_dependencies(["bcftools"])
    by_contig: dict[str, list[int]] = {}
    for i, chrom in enumerate(sites.chrom):
        contig = _contig(int(chrom), aln.chr_prefix)
        if contig in aln.lengths:
            by_contig.setdefault(contig, []).append(i)
    if not by_contig:
        raise WGSExtractError(
            f"{Path(aln.path).name} has none of the autosomes; ancestry needs them."
        )
    for n, (contig, rows) in enumerate(by_contig.items()):
        with (work / f"sites.{n}.tsv").open("w", encoding="utf-8", newline="\n") as f:
            f.writelines(f"{contig}\t{sites.pos[i]}\n" for i in rows)
    regions = {contig: work / f"sites.{n}.tsv" for n, contig in enumerate(by_contig)}
    lookup = _index(
        ((contig, int(sites.pos[i])), i)
        for contig, rows in by_contig.items()
        for i in rows
    )
    available = sum(len(rows) for rows in by_contig.values())
    counts: dict[int, tuple[int, int]] = {}
    requested_workers = max(1, min(int(aln.threads), len(by_contig)))
    access: AccessPattern = (
        "concurrent-regions" if requested_workers > 1 else "multi-pass"
    )
    disk = [
        (str(work), max(4 * 1024 * 1024, available * 64)),
        (aln.outdir, 4 * 1024 * 1024),
    ]
    with ExitStack() as local_copies:
        held = copies if copies is not None else local_copies
        reads = working_alignment(
            held,
            aln.path,
            access=access,
            scope_fraction=1.0,
            disk=disk,
            indexed=True,
        )
        tool_ref = (
            working_cram_reference(
                held,
                reads,
                fasta,
                access=access,
                scope_fraction=1.0,
                disk=disk,
            )
            or fasta
        )
        workers = requested_workers
        slow_inputs = [
            Path(candidate).name
            for candidate in dict.fromkeys((reads, tool_ref))
            if slow_source(candidate)
        ]
        if workers > 1 and slow_inputs:
            logging.info(
                "Capping ancestry pileup workers to 1 while reading directly from "
                "slow storage (%s) to avoid concurrent disk-head seeks.",
                ", ".join(slow_inputs),
            )
            workers = 1

        def one(contig: str) -> list[tuple[int, int, int]]:
            found = []
            for pos, ref, alts, ad in _pileup(reads, tool_ref, regions[contig], contig):
                names = alts.upper().split(",")
                for i in lookup.get((contig, pos), ()):
                    if ref.upper() != sites.ref[i]:
                        continue
                    alt = sites.alt[i]
                    alt_reads = ad[names.index(alt) + 1] if alt in names else 0
                    if ad[0] + alt_reads:
                        found.append((i, ad[0], alt_reads))
            return found

        logging.info(
            f"Reading {Path(aln.path).name} at {available:,} ancestry sites ({build})..."
        )
        cancel = cancel_event()
        with ContextThreadPoolExecutor(workers) as pool:
            for found in pool.map(
                one, sorted(by_contig, key=lambda c: -len(by_contig[c]))
            ):
                if cancel is not None and cancel.is_set():
                    raise WGSExtractError("Cancelled.")
                counts.update((i, (r, a)) for i, r, a in found)
    order = sorted(counts)
    ref_reads = np.array([counts[i][0] for i in order])
    alt_reads = np.array([counts[i][1] for i in order])
    covered = sites.index[order]
    if read_error is None:
        assert isinstance(reference, ancestry_reference.AncestryReference)
        read_error = ancestry.READ_ERROR_RANGE[1]  # too few sites: refused later
        if len(covered) >= MIN_SITES:
            read_error = ancestry.fit_read_error(
                reference.frequencies(7)[covered], ref_reads, alt_reads
            )
            logging.info(f"Fitted read error rate: {read_error:.3%}")
    genotypes = Genotypes(
        rows=covered,
        likelihoods=ancestry.genotype_likelihoods(ref_reads, alt_reads, read_error),
        build=build,
        method="read counts at the sites (bcftools mpileup), as genotype likelihoods",
        sites_available=available,
        depth=float((ref_reads + alt_reads).mean()) if order else 0.0,
        read_error=read_error,
    )
    return genotypes, aln.path, fasta


# --- VCF ------------------------------------------------------------------------


def _dosage(gt: str, k: int | None) -> int | None:
    """Copies of ALT allele ``k`` (None: a reference-only record) in a call
    made only of REF and that allele."""
    alleles = gt.replace("|", "/").split("/")
    allowed = {"0", str(k)} if k else {"0"}
    if not gt or "." in alleles or not set(alleles) <= allowed or len(alleles) != 2:
        return None
    return sum(a == str(k) for a in alleles) if k else 0


def _vcf_genotypes(
    params: AncestryAdmixtureParams,
    reference: ancestry_reference.SiteReference,
    work: Path,
) -> tuple[Genotypes, str, str | None]:
    vcf = expand_path(params.input)
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout
    names = header_samples(header)
    sample = names[vcf_sample_index(names, params.sample, path=vcf)]
    current_result().add_metrics(vcf_sample=sample, vcf_multisample=len(names) > 1)
    # The input when it is a gVCF, else the gVCF its caller published beside it.
    gvcf = vcf if is_gvcf(vcf, header) else reference_evidence.companion(vcf)
    read = reference_evidence.readable(gvcf, sample, work) if gvcf else None
    if gvcf and read is None:
        warn(
            "ancestry_reference_evidence_other_sample",
            "The gVCF beside the input holds another sample; it was not used.",
            reference_evidence=gvcf,
        )
    genotypes = vcf_genotypes(
        vcf,
        reference,
        work,
        sample=sample,
        build=params.build,
        evidence=read,
        reference_fasta=(
            ReferenceLibrary(params.ref, None, input_path=vcf).fasta
            if read is not None and params.ref
            else None
        ),
    )
    if read is not None and gvcf != vcf:
        current_result().add_input(gvcf, reference_evidence.ROLE)
    return genotypes, vcf, None


def vcf_genotypes(
    vcf: str,
    reference: ancestry_reference.SiteReference,
    work: Path,
    *,
    sample: str | None = None,
    build: str | None = None,
    confident: IntervalIndex | None = None,
    evidence: str | None = None,
    reference_fasta: str | None = None,
    required_reference_ploidy: int | None = None,
) -> Genotypes:
    """A VCF sample's genotypes at the reference sites (also used by `score
    pgs` for its PCA projection). With ``evidence``, an indexed gVCF whose
    first sample is the sample (reference_evidence.readable), a site the VCF
    lists no variant at is hom-ref only where the gVCF calls it callable
    reference. Without it, a whole-genome variants-only VCF's absent sites are
    hom-ref. Either way only inside ``confident`` when it is given."""
    verify_dependencies(["bcftools"])
    if evidence is not None and reference_fasta:
        verify_dependencies(["samtools"])
    header = run_command(["bcftools", "view", "-h", vcf], capture_output=True).stdout
    lengths = header_contig_lengths(header)
    build = resolve_build(
        build,
        lengths,
        header=header,
        allowed=("hg19", "hg38", "t2t"),
        source=Path(vcf).name,
        require=True,
    )
    assert build is not None
    if evidence is None and is_gvcf(vcf, header):
        raise WGSExtractError(
            f"{Path(vcf).name} is a gVCF; its no-call blocks can't be told from "
            "reference blocks. Give the BAM/CRAM, or a VCF called from it."
        )
    names = header_samples(header)
    sample = names[vcf_sample_index(names, sample, path=vcf)]
    sites = reference.sites(build)
    contigs = vcf_header_chromosomes(header)
    chr_prefix = "chr1" in contigs or "1" not in contigs
    regions = work / "sites.tsv"
    with regions.open("w", encoding="utf-8", newline="\n") as f:
        f.writelines(
            f"{_contig(int(c), chr_prefix)}\t{p}\n"
            for c, p in zip(sites.chrom, sites.pos, strict=True)
        )
    lookup = _index(
        ((_contig(int(c), chr_prefix), int(p)), i)
        for i, (c, p) in enumerate(zip(sites.chrom, sites.pos, strict=True))
    )
    query = ["bcftools", "query", "--allow-undef-tags", "-T", str(regions), *sample_file_args(work, sample),
             "-f", "%CHROM\t%POS\t%REF\t%ALT\t%FILTER[\t%GT\t%FT\t%DP\t%GQ]\n", vcf]  # fmt: skip
    thresholds = variant_confidence.thresholds_from(None)
    source = reference_evidence.ReferenceEvidence(evidence) if evidence else None
    called: dict[int, int] = {}
    unknown: set[int] = set()
    ref_only = passing = 0
    for line in run_command(query, capture_output=True).stdout.splitlines():
        contig, pos, ref, alts, filt, gt, sample_filter, dp, gq = line.split("\t")
        names = alts.upper().split(",")
        for i in lookup.get((contig, int(pos)), ()):
            if ref.upper() != sites.ref[i] or i in called:
                continue
            k = names.index(sites.alt[i]) + 1 if sites.alt[i] in names else None
            if k is None and (
                evidence is not None or not set(names) <= {".", "<*>", "<NON_REF>"}
            ):
                # With a gVCF, its classifier decides reference-only records.
                continue
            passed = filt in _PASSING and sample_filter in _PASSING
            dosage = _dosage(gt, k) if passed else None
            if evidence is not None and dosage == 0:
                # The classifier applies the same DP/GQ floor to hom-ref,
                # including explicit 0/0 records with a concrete ALT.
                continue
            if source is not None:
                passed = (
                    passed
                    and dp not in {"", "."}
                    and float(dp) >= thresholds.min_depth
                    and (
                        source.quality_model != reference_evidence.GQ
                        or (gq not in {"", "."} and float(gq) >= thresholds.min_gq)
                    )
                )
            dosage = _dosage(gt, k) if passed else None
            if dosage is None:
                unknown.add(i)
                continue
            passing += 1
            ref_only += dosage == 0
            called[i] = dosage
    variants_only = passing > 0 and ref_only <= VARIANTS_ONLY_MAX_REF_RECORDS * passing
    filled = 0
    states: Counter[str] = Counter()
    if evidence is not None:
        absent = [
            i
            for i in range(len(sites.pos))
            if i not in called
            and i not in unknown
            and (
                confident is None
                or confident.contains(str(int(sites.chrom[i])), int(sites.pos[i]))
            )
        ]
        known = {
            alias: length
            for contig, length in (
                read_fai_lengths(reference_fasta) if reference_fasta else {}
            ).items()
            for alias in chromosome_aliases(contig)
        }
        source = reference_evidence.ReferenceEvidence(
            evidence, known, required_reference_ploidy=required_reference_ploidy
        )
        located = _index(
            ((_contig(int(sites.chrom[i]), chr_prefix), int(sites.pos[i])), i)
            for i in absent
        )
        fill: list[int] = []
        for (site_contig, site_pos, _), state in reference_evidence.site_states(
            source,
            ((c, p, p) for c, p in located),
            thresholds,
        ):
            rows = located[(site_contig, site_pos)]
            states[state.value] += len(rows)
            if state is reference_evidence.State.CALLABLE_REFERENCE:
                fill.extend(rows)
        from wgsextract_cli.core.reference_bases import verified_reference_bases

        bases = verified_reference_bases(
            evidence,
            [
                (_contig(int(sites.chrom[i]), chr_prefix), int(sites.pos[i]))
                for i in fill
            ],
            work,
            reference_fasta,
        )
        for i in fill:
            if (
                bases.get((_contig(int(sites.chrom[i]), chr_prefix), int(sites.pos[i])))
                == sites.ref[i]
            ):
                called[i] = 0
                filled += 1
    elif variants_only:
        freq = reference.allele_frequency()[sites.index].astype(np.float64)
        expected = float((1 - (1 - freq) ** 2).sum())
        nonref = [i for i, d in called.items() if d]
        ratio = len(nonref) / expected if expected else 0.0
        autosomes = len({int(sites.chrom[i]) for i in nonref}) / 22
        density = record_density(vcf, header)
        whole_genome = (
            ratio >= WGS_MIN_RATIO
            and autosomes >= WGS_MIN_AUTOSOMES
            and density is not None
            and density >= WGS_MIN_DENSITY
        )
        if not whole_genome:
            raise WGSExtractError(
                f"{Path(vcf).name} lists only variants, and not across the whole "
                f"genome ({ratio:.0%} of the expected variant sites, on "
                f"{autosomes:.0%} of the autosomes), so a site it lacks may be "
                "hom-ref or never looked at. Ancestry from its variants alone "
                "would be biased; give the BAM/CRAM, an all-sites VCF or a "
                f"whole-genome VCF. See {GUIDE}."
            )
        for i in range(len(sites.pos)):
            if i in called or i in unknown:
                continue
            if confident is None or confident.contains(
                str(int(sites.chrom[i])), int(sites.pos[i])
            ):
                called[i] = 0
                filled += 1
    order = sorted(called)
    method = "VCF genotype calls"
    if evidence is not None:
        method += f" (gVCF: {filled:,} missing sites callable reference, hom-ref)"
    elif filled:
        method += f" (whole-genome variants-only VCF: {filled:,} missing sites hom-ref)"
    genotypes = Genotypes(
        rows=sites.index[order],
        likelihoods=ancestry.hard_call_likelihoods(
            np.array([called[i] for i in order], dtype=np.int64)
        ),
        build=build,
        method=method,
        sites_available=len(sites.pos),
        reference_evidence=None
        if evidence is None
        else {"missing_site_states": dict(sorted(states.items()))},
    )
    return genotypes


# --- Projection and output --------------------------------------------------------------


def pca_projection(
    genotypes: Genotypes, reference: ancestry_reference.AncestryReference
) -> tuple[np.ndarray, float]:
    """The sample's 10 reference PCs from its called genotypes, and the share
    of the reference sites they use (see core/ancestry.py)."""
    pca = reference.pca()
    dosage = np.full(len(pca["frequency"]), np.nan)
    dosage[genotypes.rows] = genotypes.likelihoods.argmax(axis=1)
    have = ~np.isnan(dosage)
    pcs = ancestry.principal_components(
        pca["frequency"][have], pca["loadings"][have], dosage[have]
    )
    return pcs, float(have.mean())


def _resolved_reference_fasta(path: str, ref: Path | None) -> Path | None:
    """Resolve the alignment's reference FASTA from ``--ref`` (file or library folder)
    or the configured reference library without downloading."""
    given = expand_path(ref) if ref else None
    library = ReferenceLibrary(
        given,
        calculate_bam_md5(path),
        skip_full_search=True,
        input_path=path,
        verify_download=False,
    )
    if not library.fasta:
        return None
    return Path(library.fasta)


def _too_shallow_to_call(
    path: str,
    outdir: Path,
    ref: Path | None,
    *,
    resolved_fasta: Path | None = None,
) -> bool:
    """Whether the alignment's autosomes are known to be below the depth that
    diploid calls need (qc_min_diploid_depth)."""
    # --ref may be omitted or a library folder; decoding a CRAM needs the FASTA.
    # Its download is checked by the route that reads it: reusing a cFASTA doesn't.
    fasta = (
        str(resolved_fasta)
        if resolved_fasta is not None
        else (
            str(found_fasta)
            if (found_fasta := _resolved_reference_fasta(path, ref)) is not None
            else (expand_path(ref) if ref else None)
        )
    )
    found = genotype_qc.target_depths(path, str(outdir), fasta)
    return bool(
        found and genotype_qc.low_depth_targets(found[0], [genotype_qc.AUTOSOMES])
    )


def _confidence(
    sites: int, widest: float, panel_depth: float | None = None
) -> sample_workspace.Confidence:
    if sites < WARN_SITES or widest > 0.2:
        return "low"
    if widest > 0.1 or (
        panel_depth is not None and panel_depth < HIGH_CONFIDENCE_DEPTH
    ):
        return "medium"
    return "high"


def run_ancestry(params: AncestryAdmixtureParams) -> None:
    path = expand_path(params.input)
    verify_paths_exist({"--input": path})
    kind = _input_kind(path)
    if kind == "cfasta" and params.sample is not None:
        raise WGSExtractError("--sample requires VCF input.")
    if params.paint == _painting.SUBCONTINENTAL and kind == "microarray":
        raise WGSExtractError(
            "--paint subcontinental requires whole-genome site density "
            "(BAM/CRAM, consensus FASTA, or whole-genome VCF) and is not "
            "supported on microarray inputs. Use --paint continental instead."
        )
    reflib = ancestry_reference.library_for(
        expand_path(params.ref) if params.ref else None
    )
    reference = ancestry_reference.load(reflib, cancel=cancel_event())
    regions = ancestry_reference.load_regions(reflib, cancel=cancel_event())
    # Continental painting has its own file; sub-continental painting uses K=12
    # from the base reference directly.
    groups = (
        ancestry_reference.load_painting(reflib, cancel=cancel_event())
        if params.paint == _painting.CONTINENTAL
        else None
    )
    if params.paint == _painting.CONTINENTAL and groups is None:
        raise WGSExtractError(
            "--paint continental needs the chromosome painting reference; run "
            "'wgsextract data get ancestry' (or add --download) to add it."
        )
    outdir = Path(expand_path(params.outdir or absolute_path(path).parent))
    outdir.mkdir(parents=True, exist_ok=True)
    result = current_result()
    cfasta = path
    if kind == "alignment":
        _require_one_sample(path)
    if (
        params.paint
        and kind == "alignment"
        and _too_shallow_to_call(path, outdir, params.ref)
    ):
        logging.info(
            "Painting from the reads' genotype likelihoods: the depth is too low "
            "for the diploid calls of a cFASTA."
        )
    elif params.paint and (kind == "alignment" or (kind == "vcf" and is_gvcf(path))):
        # Painting reads a BAM/CRAM or gVCF through the sample's cFASTA
        # (creating <stem>_snp.indel.cnv.g.vcf.gz -> <stem>.cfa.gz when missing).
        cfasta = _cfasta.routed_cfasta(params, path, outdir)
        kind = "cfasta"
    elif kind == "alignment":
        # Non-paint Ancestral Roots reuses a manifest-verified cFASTA for this
        # exact alignment and resolved reference FASTA when one already exists,
        # and otherwise runs fast targeted panel-site read likelihoods directly
        # instead of calling a full-genome gVCF. Shallow (<15x) alignments and
        # runs without a resolved reference FASTA stay on reads.
        resolved_fasta = _resolved_reference_fasta(path, params.ref)
        if resolved_fasta is not None and not _too_shallow_to_call(
            path, outdir, params.ref, resolved_fasta=resolved_fasta
        ):
            existing = _cfasta.find_existing_cfasta(
                path, outdir, ref=resolved_fasta, require_provenance=True
            )
            if existing is not None:
                logging.info(
                    f"Reading from the existing consensus FASTA {existing.name}."
                )
                result.add_input(existing, _cfasta.ROLE)
                cfasta = str(existing)
                kind = "cfasta"
    chip = None
    with (
        tempfile.TemporaryDirectory(
            dir=scratch_parent(outdir), prefix=".wgse_ancestry_"
        ) as tmp,
        ExitStack() as copies,
    ):
        work = Path(tmp)

        def read(
            sites: ancestry_reference.SiteReference,
            read_error: float | None = None,
        ) -> tuple[Genotypes, str, str | None]:
            if kind == "alignment":
                return _alignment_genotypes(
                    params, sites, work, read_error, copies=copies
                )
            if kind == "vcf":
                return _vcf_genotypes(params, sites, work)
            if kind == "cfasta":
                order, dosages, rb, avail = extract_cfasta_admixture_dosages(
                    cfasta, sites, build_override=params.build
                )
                lks = ancestry.hard_call_likelihoods(np.array(dosages, dtype=np.int64))
                method = f"consensus FASTA calls (positions on {ancestry_reference.BUILDS[rb]})"
                return (
                    Genotypes(
                        rows=sites.sites(rb).index[order],
                        likelihoods=lks,
                        build=rb,
                        method=method,
                        sites_available=avail,
                    ),
                    path,
                    None,
                )
            return microarray_genotypes(params, sites)

        genotypes, source, fasta = read(reference)
        if params.paint == _painting.SUBCONTINENTAL and _painting.chip_density(
            genotypes
        ):
            raise WGSExtractError(
                "--paint subcontinental requires whole-genome site density "
                "(BAM/CRAM, consensus FASTA, or whole-genome VCF). This input "
                f"covers only {len(genotypes.rows):,} of "
                f"{genotypes.sites_available:,} base sites; use --paint "
                "continental instead."
            )
        if groups is not None and _painting.chip_density(genotypes):
            logging.info("Reading the painting reference's chip sites...")
            candidate = read(groups, genotypes.read_error)[0]
            if len(candidate.rows):
                chip = candidate
    result.add_input(source, "input")
    result.add_input(reference.path, "ancestry_reference")
    if regions is not None:
        result.add_input(regions.path, "ancestry_regions_reference")
    if groups is not None:
        result.add_input(groups.path, "ancestry_painting_reference")
    if fasta:
        result.set_reference(fasta)
    n = len(genotypes.rows)
    if n < MIN_SITES:
        raise WGSExtractError(
            f"Only {n:,} of the {genotypes.sites_available:,} ancestry sites have "
            f"data in {Path(source).name} (at least {MIN_SITES:,} are needed). "
            f"Is it a subset of the genome, or very low coverage? See {GUIDE}."
        )
    stem = f"{input_stem(source)}.ancestry"
    table = outdir / f"{stem}.tsv"
    projections = {}
    for k in ancestry_reference.KS:
        logging.info(f"Estimating proportions at K={k} from {n:,} sites...")
        projections[k] = ancestry.project(
            reference.frequencies(k)[genotypes.rows],
            genotypes.likelihoods,
            bootstrap=params.bootstrap,
        )
    views: list[View] = [
        (str(k), projection, reference.components(k))
        for k, projection in projections.items()
    ]
    if regions is not None:
        p_regions, used = regions.select(genotypes.rows)
        regional = int(used.sum())
        if regional < MIN_SITES:
            logging.warning(
                f"Skipping the regional view: it shares only {regional:,} sites "
                f"with this file ({MIN_SITES:,} are needed). The K=7 and K=12 "
                "views are unaffected."
            )
        else:
            if regional < WARN_SITES:
                logging.warning(
                    f"The regional view has {regional:,} sites here (under "
                    f"{WARN_SITES:,}), so its intervals are wide; read a group of "
                    "neighbouring regions together."
                )
            logging.info(f"Estimating regional proportions from {regional:,} sites...")
            views.append((
                REGIONS_VIEW,
                ancestry.project(
                    p_regions,
                    genotypes.likelihoods[used],
                    bootstrap=params.bootstrap,
                ),
                regions.components(),
            ))  # fmt: skip
    if regions is None:
        logging.info(
            "The regional view isn't installed; run 'wgsextract data get ancestry' "
            "(or add --download) to add it."
        )
    with (
        atomic_output(table) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as f,
    ):
        f.write(
            "k\tcomponent\tregion\tproportion\tlower_95\tupper_95\treference_populations\n"
        )
        for view, projection, components in views:
            for j in np.argsort(-projection.proportions):
                c = components[j]
                pops = ", ".join(c.top_populations)
                f.write(
                    f"{view}\t{c.name}\t{c.region}\t{projection.proportions[j]:.4f}\t"
                    f"{projection.lower[j]:.4f}\t{projection.upper[j]:.4f}\t{pops}\n"
                )
    result.set_manifest_stem(outdir / stem)
    result.add_output(table, "ancestry_table", kind="tsv")
    k7 = projections[7]
    widest = float((k7.upper - k7.lower).max()) if params.bootstrap else 0.0
    panel_depth = (
        genotypes.depth * n / genotypes.sites_available
        if genotypes.depth is not None
        else None
    )
    confidence = _confidence(n, widest, panel_depth)
    metrics: dict[str, float | int | str | None] = {
        "ancestry_sites": n,
        "ancestry_sites_available": genotypes.sites_available,
        "ancestry_depth": round(genotypes.depth, 2)
        if genotypes.depth is not None
        else None,
        "ancestry_panel_depth": round(panel_depth, 2)
        if panel_depth is not None
        else None,
        "ancestry_read_error": round(genotypes.read_error, 6)
        if genotypes.read_error is not None
        else None,
        "ancestry_build": genotypes.build,
        "ancestry_reference_version": reference.version,
        "ancestry_regions_version": regions.version if regions is not None else None,
        "ancestry_confidence": confidence,
    }
    populations = {}
    for view, projection, components in views:
        prefix = "ancestry_regions" if view == REGIONS_VIEW else f"ancestry_k{view}"
        for c, value, lo, hi in zip(components, projection.proportions,
                                    projection.lower, projection.upper, strict=True):  # fmt: skip
            component_key = f"{prefix}_{_slug(c.name)}"
            metrics[component_key] = round(float(value), 4)
            populations[component_key] = list(c.top_populations)
            if params.bootstrap:
                metrics[f"{component_key}_lower"] = round(float(lo), 4)
                metrics[f"{component_key}_upper"] = round(float(hi), 4)
    if genotypes.reference_evidence is not None:
        states = genotypes.reference_evidence["missing_site_states"]
        for state, count in states.items():
            metrics[f"ancestry_missing_sites_{state}"] = count
    if kind != "alignment":
        # Hard calls only: the projection of read-count likelihoods is biased.
        pcs, share = pca_projection(genotypes, reference)
        metrics["ancestry_pca_sites_fraction"] = round(share, 4)
        for i, value in enumerate(pcs, 1):
            metrics[f"ancestry_pc{i}"] = round(float(value), 4)
    result.add_metrics(**metrics)
    result.set_details({"reference_populations": populations})
    _report(views, genotypes, n)
    painted = ""
    if params.paint:
        painted = _painting.run(
            params.paint,
            genotypes,
            reference,
            groups,
            outdir / f"{stem}.painting.tsv",
            chip,
            proportions=projections[12].proportions
            if params.paint == _painting.SUBCONTINENTAL
            else None,
        )
    set_card_title(result, "Ancestral Roots")
    set_card_html(
        result,
        render_card_html(
            views,
            sites=n,
            sites_available=genotypes.sites_available,
            build=genotypes.build,
            depth=genotypes.depth,
            bootstrap=bool(params.bootstrap),
        )
        + painted,
    )
    value = {
        c.name: round(float(q), 3)
        for c, q in zip(reference.components(7), k7.proportions, strict=True)
        if q >= 0.005
    }
    if not result.metrics.get("vcf_multisample"):
        sample_workspace.record(
            FACT,
            source,
            value,
            method=f"ADMIXTURE-model projection, K=7, HGDP+1KG reference v{reference.version}, "
            f"{n:,} sites, {genotypes.method}",
            confidence=confidence,
        )
    if n < WARN_SITES:
        warn(
            "ancestry_few_sites",
            f"Only {n:,} ancestry sites have data, so the proportions are rough "
            f"(see the intervals in {table.name}).",
            sites=n,
        )


def _report(views: list[View], genotypes: Genotypes, n: int) -> None:
    depth = (
        f", mean depth {genotypes.depth:.1f}x" if genotypes.depth is not None else ""
    )
    human_output(
        f"Ancestry proportions from {n:,} of {genotypes.sites_available:,} sites "
        f"({genotypes.build}{depth}). "
        f"{default_clinical_disclaimer('admixture_populations')}"
    )
    for view, projection, components in views:
        human_output("\nRegions:" if view == REGIONS_VIEW else f"\nK={view}:")
        for j in np.argsort(-projection.proportions):
            if projection.upper[j] < 0.005:
                continue
            human_output(
                f"  {components[j].name:<42} {projection.proportions[j]:6.1%}  "
                f"({projection.lower[j]:.1%}-{projection.upper[j]:.1%})"
            )


cmd_ancestry = cli_handler(AncestryAdmixtureParams, run_ancestry)
