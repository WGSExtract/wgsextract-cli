from __future__ import annotations

import contextlib
import glob
import gzip
import logging
import os
import re
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TextIO

from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
from wgsextract_cli.commands.microarray.reuse import SIDECAR_SUFFIX
from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.imputed_vcf import imputation_info
from wgsextract_cli.core.microarray.command_output import command_lines
from wgsextract_cli.core.microarray.identity import identity_policy
from wgsextract_cli.core.microarray.quality import MicroarrayQuality, quality_policy
from wgsextract_cli.core.microarray.raw_parse import SNV_BASES
from wgsextract_cli.core.microarray.templates import GenotypeTally, sort_alleles
from wgsextract_cli.core.results import MANIFEST_SUFFIX, current_result, warn
from wgsextract_cli.core.temp_directory import move_file, scratch_parent
from wgsextract_cli.core.utils import (
    WGSExtractError,
    run_command,
)
from wgsextract_cli.core.variant_files import (
    chromosome_aliases,
    match_chromosome_name,
)

_command_lines = command_lines

_SNP_SHAPED_BASES = SNV_BASES | {"N"}
_REFERENCE_ONLY_ALTS = {".", "<NON_REF>", "<*>", "<X>"}


# A small region's targets can all be homozygous reference; this many can't.
MIN_TARGETS_TO_EXPECT_A_VARIANT = 1000


def _normalize_microarray_genotype(value: str) -> str | None:
    """Return a two-letter SNP genotype (haploid calls doubled, heterozygous
    alleles in alphabetical order), "--", or None. Alleles are split on the
    GT separators, so a haploid "AT" is one two-base allele, not A/T."""
    alleles = re.split(r"[/|]", value.upper())
    missing = {"", ".", "N"}
    if all(allele in missing for allele in alleles):
        return "--"
    if len(alleles) > 2 or any(
        allele not in SNV_BASES and allele not in missing for allele in alleles
    ):
        return None
    if any(allele in missing for allele in alleles):
        return "--"
    return sort_alleles("".join(alleles)) if len(alleles) == 2 else alleles[0] * 2


def _combined_kit_chrom(chrom: str) -> str:
    return chromosome_name(chrom, prefixed=False)


def _open_text(path: str) -> TextIO:
    if path.endswith((".gz", ".bgz")):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def _fasta_chromosomes(ref_fasta: str) -> dict[str, int]:
    """The FASTA's contigs and their lengths."""
    fai_path = ref_fasta + ".fai"
    if not Path(fai_path).exists():
        # samtools faidx builds the .fai (and .gzi for bgzipped FASTA).
        from wgsextract_cli.core.fasta_index import build_fasta_indexes

        build_fasta_indexes(ref_fasta)
    with open(fai_path, encoding="utf-8") as f_fai:
        return {(f := line.split("\t"))[0]: int(f[1]) for line in f_fai if line.strip()}


def _reference_alleles(
    ref_fasta: str, ref_vcf_tab: str, outdir: str
) -> dict[tuple[str, str], str]:
    """Fetch the reference base of every target SNP in one samtools pass."""
    fasta_chroms = _fasta_chromosomes(ref_fasta)
    region_to_target: dict[str, tuple[str, str]] = {}
    fd, region_file = tempfile.mkstemp(suffix=".regions", dir=scratch_parent(outdir))
    try:
        with (
            os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f_reg,
            _open_text(ref_vcf_tab) as f_in,
        ):
            for line in f_in:
                if line.startswith("#"):
                    continue
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 2:
                    continue
                chrom, pos = parts[0], parts[1]
                fasta_chrom = match_chromosome_name(chrom, fasta_chroms)
                if fasta_chrom:
                    region = f"{fasta_chrom}:{pos}-{pos}"
                    f_reg.write(region + "\n")
                    region_to_target[region] = (chrom, pos)

        ref_alleles: dict[tuple[str, str], str] = {}
        current = None
        for line in _command_lines(
            ["samtools", "faidx", "--region-file", region_file, ref_fasta], outdir
        ):
            if line.startswith(">"):
                current = region_to_target.get(line[1:].strip())
            elif current:
                ref_alleles[current] = line.strip().upper()
        return ref_alleles
    finally:
        Path(region_file).unlink()


def _validate_quality_sample(
    policy: MicroarrayQuality,
    out_vcf: str,
    outdir: str,
    *,
    identity_enabled: bool = False,
) -> None:
    if policy.needs_fields or identity_enabled:
        samples = [
            line
            for line in _command_lines(["bcftools", "query", "-l", out_vcf], outdir)
            if line.strip()
        ]
        if len(samples) != 1:
            raise WGSExtractError(
                "Microarray call-policy options require a single-sample VCF; "
                "select one sample with bcftools view -s first."
            )


def _write_vcf_mode_kit(
    f_out: TextIO,
    *,
    params: MicroarrayMakeParams,
    outdir: str,
    out_vcf: str,
    ref_fasta: str,
    ref_vcf_tab: str,
    reasons: dict[tuple[str, str], str] | None = None,
    restrict_reference_fill: bool = False,
    trim_identity_alts: bool = False,
) -> None:
    policy = quality_policy(params)
    vcf_header = run_command(["bcftools", "view", "-h", out_vcf], capture_output=True)
    if imputation_info(vcf_header.stdout.splitlines()) is not None:
        policy = replace(policy, assume_hom_ref=False)
    identity = identity_policy(params)
    fields = policy.needs_fields or identity.needs_alleles
    _validate_quality_sample(policy, out_vcf, outdir, identity_enabled=identity.enabled)
    variant_calls: dict[tuple[str, str], str] = {}
    variant_reasons: dict[tuple[str, str], str] = {}
    strand_masked: set[tuple[str, str]] = set()
    unsupported: set[tuple[str, str]] = set()
    # Positions with a SNP-shaped record, which alone mark a contig as called.
    snp_records: set[tuple[str, str]] = set()
    query = "%CHROM\t%POS\t[%TGT]\t%REF\t%ALT\n"
    if fields:
        query = "%CHROM\t%POS\t[%TGT\t%DP\t%GQ]\t%REF\t%ALT\t%FILTER\n"
    ref_at = 5 if fields else 3
    for line in _command_lines(
        [
            "bcftools",
            "query",
            *(["-u"] if fields else []),
            "-f",
            query,
            out_vcf,
        ],
        outdir,
    ):
        parts = line.rstrip("\n").split("\t")
        if len(parts) <= ref_at + 1:
            continue
        ref, alt = parts[ref_at].upper(), parts[ref_at + 1].upper()
        # A reference-only record or a SNP ALT can support a SNP call.
        # The anchor of an indel-only record cannot, even with GT=0/0 (#1249).
        genotype = (
            _normalize_microarray_genotype(parts[2])
            if ref in _SNP_SHAPED_BASES
            and (
                alt in _REFERENCE_ONLY_ALTS
                or any(allele in _SNP_SHAPED_BASES for allele in alt.split(","))
            )
            else None
        )
        snp_shaped = genotype is not None
        reason = "missing_gt" if genotype == "--" else "called"
        identity_rejection = None
        if fields and len(parts) >= 8:
            rejection = policy.rejection(parts[3], parts[4], parts[-1])
            if rejection:
                genotype, reason = "--", rejection
            if trim_identity_alts and identity.needs_alleles:
                # Keep the selected sample's biallelic strand check without
                # stripping the record ALTs used to classify the site.
                observed = set(re.split(r"[/|]", parts[2].upper()))
                alt = ",".join(
                    allele for allele in alt.split(",") if allele in observed
                )
            rejection = identity.rejection("", ref, alt)
            if rejection:
                genotype, reason = "--", rejection
                identity_rejection = rejection
        keys = [(alias, parts[1]) for alias in chromosome_aliases(parts[0])]
        if snp_shaped:
            snp_records.update(keys)
        if genotype is None:
            if not (policy.min_dp or policy.min_gq or policy.exclude_filtered):
                # Ungated, a SNP record at the marker keeps its call, but an
                # indel alone is no evidence of the reference (#1249).
                unsupported.update(keys)
                continue
            genotype, reason = "--", "unsupported_allele"
        for key in keys:
            if identity_rejection == "strand_ambiguous":
                strand_masked.add(key)
            # A later duplicate must not restore a deliberately masked site.
            masked = key in strand_masked
            variant_calls[key] = "--" if masked else genotype
            if reasons is not None:
                variant_reasons[key] = "strand_ambiguous" if masked else reason
    for key in unsupported - variant_calls.keys():
        variant_calls[key] = "--"
        variant_reasons[key] = "unsupported_allele"
    logging.info(f"Found {len(variant_calls)} variants in input VCF matching targets.")
    # Absent targets read as the reference only on chromosomes the VCF has
    # SNP records on: a woman's VCF has no chrY, which mustn't become Y
    # genotypes, nor may a mismapped chrY indel make it look covered.
    called_contigs = {alias for alias, _pos in snp_records}
    if restrict_reference_fill:
        # Extra panel hits must not make legacy-only targets appear covered.
        called_contigs = set()
        for line in _target_lines(params, ref_vcf_tab, outdir):
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and (parts[0], parts[1]) in snp_records:
                called_contigs.add(parts[0])

    logging.info("Pre-fetching reference alleles for target SNPs...")
    ref_alleles = (
        _reference_alleles(ref_fasta, ref_vcf_tab, outdir)
        if policy.assume_hom_ref and not (policy.min_dp or policy.min_gq)
        else {}
    )
    logging.info(f"Pre-fetched {len(ref_alleles)} reference alleles.")

    with contextlib.ExitStack() as stack:
        targets: Iterator[str] = (
            _command_lines(
                [
                    "tabix",
                    "-h",
                    "--",
                    ref_vcf_tab,
                    *_in_targets_naming(params.region, ref_vcf_tab),
                ],
                outdir,
            )
            if params.region
            else stack.enter_context(_open_text(ref_vcf_tab))
        )
        ref_col_idx = -1
        written = matched = 0
        for line in targets:
            if line.startswith("#"):
                header = line.strip().split("\t")
                if "REF" in header:
                    ref_col_idx = header.index("REF")
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom, pos, rsid = parts[0], parts[1], parts[2]

            genotype = variant_calls.get((chrom, pos))
            reason = variant_reasons.get((chrom, pos), "called")
            written += 1
            matched += genotype is not None
            if genotype is None and chrom not in called_contigs:
                genotype = "--"
                reason = "absent_contig"
            elif genotype is None and not policy.assume_hom_ref:
                genotype, reason = "--", "absent_from_vcf"
            elif genotype is None and (policy.min_dp or policy.min_gq):
                genotype, reason = (
                    "--",
                    policy.rejection(".", ".", "PASS") or "missing_gt",
                )
            elif genotype is None:
                ref_base = ""
                if ref_col_idx != -1 and len(parts) > ref_col_idx:
                    ref_base = parts[ref_col_idx].upper()
                if not ref_base:
                    ref_base = ref_alleles.get((chrom, pos), "")
                if ref_base in SNV_BASES:
                    genotype, reason = ref_base * 2, "assumed_hom_ref"
                else:
                    genotype, reason = "--", "ambiguous_reference"

            rejection = identity.rejection(rsid)
            if rejection:
                genotype, reason = "--", rejection
            f_out.write(f"{rsid}\t{_combined_kit_chrom(chrom)}\t{pos}\t{genotype}\n")
            if reasons is not None:
                reasons[(_combined_kit_chrom(chrom), pos)] = reason
    if written >= MIN_TARGETS_TO_EXPECT_A_VARIANT and not matched:
        if identity.enabled:
            logging.warning(
                f"None of {out_vcf}'s variants match the kit's {written:,} targets. "
                "Check the input build and selected marker/call policies."
            )
            return
        # Absent targets are filled as reference only on contigs with a call
        # at a target, so with none matched every marker is a no-call.
        logging.warning(
            f"None of {out_vcf}'s variants are at the kit's {written:,} target "
            "positions, so absent markers are written as no-calls. Check that "
            f"the VCF's genome build matches the targets ({ref_vcf_tab})."
        )


def _in_targets_naming(region: str, targets: str) -> list[str]:
    """The region's contigs as the targets file names them (1 vs chr1)."""
    from wgsextract_cli.core.region_selection import (
        comma_region_items,
        format_region,
        region_coordinates,
    )

    named = set(
        run_command(["tabix", "-l", targets], capture_output=True).stdout.split()
    )
    regions = []
    for part in comma_region_items(region):
        contig, start, end = (
            (part, 1, None) if part in named else region_coordinates(part)
        )
        contig = match_chromosome_name(contig, named) or contig
        regions.append(format_region(contig, start, end))
    return regions


def _write_alignment_mode_kit(
    f_out: TextIO,
    *,
    outdir: str,
    out_vcf: str,
    policy: MicroarrayQuality | None = None,
    params: MicroarrayMakeParams | None = None,
    reasons: dict[tuple[str, str], str] | None = None,
) -> None:
    policy = policy or MicroarrayQuality()
    identity = identity_policy(params)
    fields = policy.needs_fields or identity.needs_alleles
    _validate_quality_sample(policy, out_vcf, outdir, identity_enabled=identity.enabled)
    rows = called = 0
    query = "%ID\t%CHROM\t%POS\t[%TGT]\n"
    if fields:
        query = "%ID\t%CHROM\t%POS\t[%TGT\t%DP\t%GQ]\t%REF\t%ALT\t%QUAL\t%FILTER\n"
    for line in _command_lines(
        [
            "bcftools",
            "query",
            *(["-u"] if fields else []),
            "-f",
            query,
            out_vcf,
        ],
        outdir,
    ):
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 4:
            continue
        snp_id, chrom, pos, tgt = parts[:4]
        if snp_id == ".":
            snp_id = f"pos_{chrom}_{pos}"
        normalized = _normalize_microarray_genotype(tgt)
        genotype = normalized or "--"
        reason = (
            "unsupported_allele"
            if normalized is None
            else ("missing_gt" if genotype == "--" else "called")
        )
        if fields and len(parts) >= 10:
            # bcftools call omits GQ at monomorphic sites. For this
            # single-sample, internally called VCF, QUAL with ALT "." is
            # confidence in the reference call, not variant confidence.
            gq = parts[5]
            if gq == "." and parts[7] == "." and genotype == parts[6] * 2:
                gq = parts[8]
            rejection = policy.rejection(parts[4], gq, parts[-1])
            if rejection:
                genotype, reason = "--", rejection
            rejection = identity.rejection(snp_id, parts[6], parts[7])
        else:
            rejection = identity.rejection(snp_id)
        if rejection:
            genotype, reason = "--", rejection
        f_out.write(f"{snp_id}\t{_combined_kit_chrom(chrom)}\t{pos}\t{genotype}\n")
        if reasons is not None and reason != "called":
            reasons[(_combined_kit_chrom(chrom), pos)] = reason
        rows += 1
        called += genotype != "--"
    if not called:
        # mpileup writes no records at all when no read overlaps any target.
        found = (
            f"All {rows:,} target genotypes are no-calls (--)"
            if rows
            else ("No target genotypes were produced, so the kit is empty")
        )
        if rows and (
            policy.min_dp
            or policy.min_gq
            or policy.exclude_filtered
            or identity.enabled
        ):
            gates = (
                "configured marker-identity/quality gates"
                if identity.enabled
                else "configured quality/FILTER gates"
            )
            logging.warning(
                f"{found}: no genotype passed the {gates}. "
                "Check the thresholds and input evidence."
            )
        else:
            logging.warning(
                f"{found}: the input has no reads at the kit's positions, or the "
                "reference doesn't match it."
            )


def _target_lines(
    params: MicroarrayMakeParams, targets: str, outdir: str
) -> Iterator[str]:
    if params.region:
        yield from _command_lines(
            ["tabix", "--", targets, *_in_targets_naming(params.region, targets)],
            outdir,
        )
    else:
        with _open_text(targets) as source:
            yield from source


def _read_evidence(
    params: MicroarrayMakeParams, targets: str, outdir: str, ref_fasta: str
) -> dict[tuple[str, str], str]:
    fd, bed = tempfile.mkstemp(suffix=".call-reasons.bed", dir=scratch_parent(outdir))
    evidence: dict[tuple[str, str], str] = {}
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as destination:
            for line in _target_lines(params, targets, outdir):
                if line.startswith("#") or not line.strip():
                    continue
                chrom, pos, *_ = line.rstrip("\n").split("\t")
                if pos.isdigit() and int(pos) > 0:
                    destination.write(f"{chrom}\t{int(pos) - 1}\t{pos}\n")
        regions = (
            _in_targets_naming(params.region, targets) if params.region else [None]
        )
        for mapq in (0, 10):
            for region in regions:
                for line in _command_lines(
                    [
                        "samtools",
                        "depth",
                        "--reference",
                        ref_fasta,
                        *(["-r", region] if region else []),
                        "-b",
                        bed,
                        "-q",
                        "0",
                        "-Q",
                        str(mapq),
                        str(params.input),
                    ],
                    outdir,
                ):
                    fields = line.rstrip("\n").split("\t")
                    if len(fields) >= 3 and int(fields[2]) > 0:
                        evidence[(_combined_kit_chrom(fields[0]), fields[1])] = (
                            "low_mapq" if mapq == 0 else "missing_gt"
                        )
        return evidence
    finally:
        Path(bed).unlink(missing_ok=True)


def _write_reason_report(
    combined: str,
    params: MicroarrayMakeParams,
    targets: str,
    outdir: str,
    is_vcf: bool,
    reasons: dict[tuple[str, str], str],
    ref_fasta: str,
) -> None:
    calls = {}
    with open(combined, encoding="utf-8") as source:
        for line in source:
            if not line.startswith("#"):
                fields = line.rstrip("\n").split("\t")
                if len(fields) >= 4:
                    calls[(fields[1], fields[2])] = fields[3]
    from wgsextract_cli.core.output_location import reports_dir_for

    evidence = {} if is_vcf else _read_evidence(params, targets, outdir, ref_fasta)
    report_dir = reports_dir_for(Path(combined).parent)
    report_dir.mkdir(parents=True, exist_ok=True)
    report = str(report_dir / (Path(combined).stem + "_reasons.tsv"))
    staged = report + ".tmp"
    counts: dict[str, int] = {}
    try:
        with open(staged, "w", encoding="utf-8", newline="\n") as destination:
            destination.write("# RSID\tCHROM\tPOS\tRESULT\tCALL_REASON\n")
            for line in _target_lines(params, targets, outdir):
                if line.startswith("#") or not line.strip():
                    continue
                chrom, pos, rsid, *_ = line.rstrip("\n").split("\t")
                key = (_combined_kit_chrom(chrom), pos)
                genotype = calls.get(key, "--")
                reason = reasons.get(
                    key, "called" if genotype != "--" else "missing_gt"
                )
                if not is_vcf and genotype == "--" and reason == "missing_gt":
                    reason = evidence.get(key, "no_reads")
                destination.write(f"{rsid}\t{key[0]}\t{pos}\t{genotype}\t{reason}\n")
                counts[reason] = counts.get(reason, 0) + 1
        move_file(staged, report)
        current_result().add_metrics(
            **{f"call_reason_{reason}": count for reason, count in counts.items()}
        )
    finally:
        Path(staged).unlink(missing_ok=True)


def _write_microarray_combined_kit(
    *,
    params: MicroarrayMakeParams,
    outdir: str,
    base_name: str,
    is_vcf: bool,
    out_vcf: str,
    ref_fasta: str,
    ref_vcf_tab: str,
    restrict_reference_fill: bool = False,
    trim_identity_alts: bool = False,
    provenance_line: str | None = None,
) -> str:
    combined_kit_txt = str(Path(outdir, f"{base_name}_CombinedKit.txt"))
    logging.info(f"Extracting genotypes to {combined_kit_txt}...")
    start_ext = time.time()
    policy = quality_policy(params)
    reasons: dict[tuple[str, str], str] | None = {} if policy.call_reasons else None

    tmp_txt = combined_kit_txt + ".tmp"
    try:
        with open(tmp_txt, "w", encoding="utf-8", newline="\n") as f_out:
            if provenance_line:
                f_out.write(provenance_line.rstrip("\r\n") + "\n")
            f_out.write("# RSID\tCHROM\tPOS\tRESULT\n")
            if is_vcf:
                _write_vcf_mode_kit(
                    f_out,
                    params=params,
                    outdir=outdir,
                    out_vcf=out_vcf,
                    ref_fasta=ref_fasta,
                    ref_vcf_tab=ref_vcf_tab,
                    reasons=reasons,
                    restrict_reference_fill=restrict_reference_fill,
                    trim_identity_alts=trim_identity_alts,
                )
            else:
                _write_alignment_mode_kit(
                    f_out,
                    outdir=outdir,
                    out_vcf=out_vcf,
                    policy=policy,
                    params=params,
                    reasons=reasons,
                )
        move_file(tmp_txt, combined_kit_txt)
        if reasons is not None:
            _write_reason_report(
                combined_kit_txt,
                params,
                ref_vcf_tab,
                outdir,
                is_vcf,
                reasons,
                ref_fasta,
            )
    except (OSError, gzip.BadGzipFile, subprocess.SubprocessError, ValueError) as e:
        raise WGSExtractError(f"Failed to generate CombinedKit.txt: {e}") from e
    finally:
        if Path(tmp_txt).exists():
            Path(tmp_txt).unlink()

    logging.info(f"Extraction took {time.time() - start_ext:.2f}s")
    return combined_kit_txt


def zip_kit(path: str) -> str:
    """Move a written vendor kit into ``<name>.zip`` beside it, as WGS Extract
    v4 did, and return the zip's path. The plain file is deleted; the
    CombinedKit, which later steps read, is never zipped."""
    plain = Path(path)
    target = plain.with_suffix(".zip")
    staged = target.with_name(target.name + ".tmp")
    try:
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.write(plain, arcname=plain.name)
        os.replace(staged, target)
    except OSError:
        staged.unlink(missing_ok=True)
        raise
    plain.unlink()
    # A sidecar from before kits were zipped would describe the deleted file.
    Path(str(plain) + SIDECAR_SUFFIX).unlink(missing_ok=True)
    return str(target)


_AADR_SUFFIXES = (".bed", ".bim", ".fam", ".snp", ".ind", ".geno", ".provenance.txt")


def zip_aadr(output_prefix: str) -> str:
    """Bundle an AADR panel's PLINK/EIGENSTRAT files and provenance into
    ``<output_prefix>.zip`` and remove the loose files."""
    members = [
        Path(f"{output_prefix}{suffix}")
        for suffix in _AADR_SUFFIXES
        if Path(f"{output_prefix}{suffix}").is_file()
    ]
    target = Path(f"{output_prefix}.zip")
    staged = target.with_name(target.name + ".tmp")
    try:
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
            for member in members:
                archive.write(member, arcname=member.name)
        os.replace(staged, target)
    except OSError:
        staged.unlink(missing_ok=True)
        raise
    for member in members:
        member.unlink(missing_ok=True)
    return str(target)


def record_kit(
    path: str,
    fmt: str,
    tally: GenotypeTally,
    liftover: Mapping[str, int] | None = None,
) -> None:
    """Register one vendor-format kit, its genotype counts and the liftover
    outcomes it was made with."""
    current_result().add_output(
        path,
        "vendor_kit",
        metrics={
            "format": fmt,
            "sites": tally.sites,
            "called": tally.called,
            "no_call_rate": round(tally.no_call_rate, 6),
            **(liftover or {}),
        },
    )


def record_liftover(liftover: Mapping[str, int]) -> None:
    """Record the hg38-to-hg19 liftover outcomes (``liftover_*`` counts) as run
    metrics, warning when sites were dropped as ambiguous or colliding."""
    result = current_result()
    if "liftover_lifted" in result.metrics:
        return
    result.add_metrics(**liftover)
    ambiguous = liftover.get("liftover_ambiguous", 0)
    collision = liftover.get("liftover_collision", 0)
    if ambiguous or collision:
        warn(
            "liftover_ambiguous",
            f"{ambiguous:,} sites have more than one hg19 placement and "
            f"{collision:,} share an hg19 position with another site; they are "
            "exported as no-calls rather than placed arbitrarily.",
            ambiguous=ambiguous,
            collision=collision,
        )


def replay_liftover() -> None:
    """Restore the run's liftover outcomes from reused outputs that carry them."""
    for record in current_result().outputs:
        liftover = {
            key: int(value)
            for key, value in record.metrics.items()
            if key.startswith("liftover_") and isinstance(value, int)
        }
        if "liftover_lifted" in liftover:
            record_liftover(liftover)
            return


def record_aadr(outdir: str, base_name: str, panel: str) -> None:
    """Register the PLINK/EIGENSTRAT files written for one AADR panel."""
    prefix = glob.escape(f"{base_name}_AADR_{panel}")
    for path in sorted(Path(outdir).glob(f"{prefix}.*")):
        if path.is_file() and not path.name.endswith((MANIFEST_SUFFIX, SIDECAR_SUFFIX)):
            current_result().add_output(path, "aadr", metrics={"panel": panel})


def record_kept(
    path: str | None,
    outdir: str,
    role: str,
    metrics: Mapping[str, int] | None = None,
) -> None:
    """Register a file this run left in ``outdir`` (not a scratch-dir copy)."""
    if (
        path
        and Path(path).is_file()
        and (Path(path).parent.resolve() == Path(outdir).resolve())
    ):
        current_result().add_output(path, role, metrics=metrics)


def record_microarray_run(
    outdir: str,
    base_name: str,
    combined_kit: str,
    autosomal: GenotypeTally,
    *,
    sample: str | None = None,
) -> None:
    """Name the manifest after the sample and record the CombinedKit, when it
    is kept, and its autosomal genotype summary."""
    result = current_result()
    result.set_manifest_stem(Path(outdir, f"{base_name}_microarray"))
    record_kept(combined_kit, outdir, "combined_kit")
    if sample:
        result.add_metrics(sample=sample)
    result.add_metrics(
        autosomal_called=autosomal.called,
        autosomal_homozygosity=round(autosomal.homozygosity, 6)
        if autosomal.called
        else None,
    )
