"""Export callable, allele-specific genotypes and masks for local REGENIE."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TextIO

from wgsextract_cli.api._runtime import checkpoint
from wgsextract_cli.api._specs.cohort import CohortExportBurdenParams
from wgsextract_cli.commands.cohort import CohortAnalysis, CohortScan
from wgsextract_cli.commands.cohort_counts import chromosome_sites
from wgsextract_cli.commands.cohort_inputs import local_path, read_json
from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.dependency_checks import verify_dependencies
from wgsextract_cli.core.results import current_result, human_output, warn
from wgsextract_cli.core.utils import UsageError

_SCHEMA = "wgsextract.burden_masks/1"
_TOKEN = re.compile(r"[A-Za-z0-9._-]+\Z")
_CHROM = re.compile(r"(?:chr)?([1-9]|1[0-9]|2[0-2])\Z")
_BASES = ("A", "C", "G", "T")
_PCS = tuple(f"PC{i}" for i in range(1, 11))
_GT = ("0/0", "0/1", "1/1")


@dataclass(frozen=True)
class MaskSpec:
    variants: dict[str, dict[int, set[tuple[str, str]]]]
    annotations: dict[tuple[str, int, str, str], dict[str, str]]
    masks: dict[str, list[str]]


def _token(value: object) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value) or value == ".":
        raise ValueError
    return value


def _read_masks(path: Path, build: str) -> MaskSpec:
    try:
        data = read_json(path)
        if data.get("schema") != _SCHEMA:
            raise ValueError
        assembly = data["assembly"]
        if not isinstance(assembly, str) or canonical_build(assembly) != build:
            raise UsageError("The burden mask assembly must match the cohort assembly.")
        if (
            not isinstance(data["annotation_version"], str)
            or not data["annotation_version"].strip()
        ):
            raise ValueError
        if not isinstance(data["masks"], dict) or not data["masks"]:
            raise ValueError
        masks = {}
        for name, categories in data["masks"].items():
            if not isinstance(categories, list) or not categories:
                raise ValueError
            checked = [_token(category) for category in categories]
            if len(checked) != len(set(checked)) or "NULL" in checked:
                raise ValueError
            masks[_token(name)] = checked
        categories_in_masks = {
            category for categories in masks.values() for category in categories
        }
        if len(categories_in_masks) > 63:
            raise ValueError
        if not isinstance(data["variants"], list) or not data["variants"]:
            raise ValueError
        variants: dict[str, dict[int, set[tuple[str, str]]]] = {}
        annotations: dict[tuple[str, int, str, str], dict[str, str]] = {}
        gene_chromosomes: dict[str, str] = {}
        for item in data["variants"]:
            match = _CHROM.fullmatch(item["chrom"])
            pos, ref, alt = item["pos"], item["ref"], item["alt"]
            if not match or type(pos) is not int or pos < 1:
                raise ValueError
            if ref not in _BASES or alt not in _BASES or ref == alt:
                raise ValueError
            gene, category = _token(item["gene"]), _token(item["category"])
            chrom = match[1]
            if (
                category not in categories_in_masks
                or gene_chromosomes.setdefault(gene, chrom) != chrom
            ):
                raise ValueError
            genes = annotations.setdefault((chrom, pos, ref, alt), {})
            if gene in genes:
                raise ValueError
            genes[gene] = category
            variants.setdefault(chrom, {}).setdefault(pos, set()).add((ref, alt))
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise UsageError(
            f"Invalid burden mask manifest; expected {_SCHEMA} with normalized autosomal SNVs and unique variant/gene annotations."
        ) from error
    return MaskSpec(variants, annotations, masks)


def _output(path: Path) -> TextIO:
    return open(
        path,
        "x",
        encoding="utf-8",
        newline="\n",
        opener=lambda name, flags: os.open(name, flags, 0o600),
    )


def _write_covariates(
    dest: Path, scan: CohortScan, labels: list[str], minimum_overlap: float
) -> None:
    with _output(dest) as stream:
        stream.write("\t".join(("FID", "IID", *_PCS, "ANCESTRY", "PCA_OVERLAP")) + "\n")
        for number, (label, row) in enumerate(zip(labels, scan.joined, strict=True), 1):
            ancestry = row["ancestry"]
            if not isinstance(ancestry, dict):
                raise UsageError(
                    f"Participant #{number} needs a matched ancestry admixture PCA result."
                )
            if (
                overlap := float(ancestry["ancestry_pca_sites_fraction"])
            ) < minimum_overlap:
                raise UsageError(
                    f"Participant #{number} is below the minimum PCA site overlap."
                )
            pcs = [str(ancestry[f"ancestry_{pc.lower()}"]) for pc in _PCS]
            related = row["relatedness"]
            population = (
                related.get("superpopulation", "NA")
                if isinstance(related, dict)
                else "NA"
            )
            stream.write(
                "\t".join((label, label, *pcs, str(population), str(overlap))) + "\n"
            )


def _write_genotypes(
    vcf: TextIO,
    annotations: TextIO,
    scan: CohortScan,
    spec: MaskSpec,
    labels: list[str],
) -> tuple[dict[str, tuple[str, int, list[str]]], set[str], int, int]:
    vcf.write(
        "##fileformat=VCFv4.2\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Diploid target ALT dosage">\n'
    )
    chromosomes = sorted(
        (int(number), number, chrom, scan.lengths[chrom])
        for chrom in scan.scope
        if (number := strip_chr_prefix(chrom)) in spec.variants
    )
    for _, number, _, length in chromosomes:
        vcf.write(f"##contig=<ID={number},length={length}>\n")
    vcf.write(
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(labels)
        + "\n"
    )
    genes: dict[str, tuple[str, int, list[str]]] = {}
    categories = set()
    seen = written = 0
    for _, number, chrom, length in chromosomes:
        checkpoint()
        for site in chromosome_sites(
            scan.prepared,
            chrom,
            length,
            scan.scope[chrom],
            scan.thresholds,
            selected=spec.variants[number],
        ):
            for ref, alt in sorted(site.keys):
                seen += 1
                dosages = site.diploid_dosages(alt)
                if dosages is None or not 0 < sum(dosages) < 2 * len(labels):
                    continue
                vid = f"{number}:{site.pos}:{ref}:{alt}"
                vcf.write(
                    f"{number}\t{site.pos}\t{vid}\t{ref}\t{alt}\t.\tPASS\t.\tGT\t"
                    + "\t".join(_GT[dose] for dose in dosages)
                    + "\n"
                )
                for gene, category in sorted(
                    spec.annotations[number, site.pos, ref, alt].items()
                ):
                    categories.add(category)
                    annotations.write(f"{vid}\t{gene}\t{category}\n")
                    genes.setdefault(gene, (number, site.pos, []))[2].append(vid)
                written += 1
    return genes, categories, seen, written


def run_export_burden(params: CohortExportBurdenParams) -> None:
    if not params.private_handoff:
        raise UsageError(
            "Use --private-handoff to confirm writing individual-level burden inputs."
        )
    analysis = CohortAnalysis.load(params)
    labels = [p.label for p in analysis.cohort.participants]
    if any(not _TOKEN.fullmatch(label) or label in {"0", "."} for label in labels):
        raise UsageError(
            "Cohort IDs must be PLINK-compatible tokens other than 0 or '.'."
        )
    if any(person.ancestry is None for person in analysis.cohort.participants):
        raise UsageError(
            "Every participant needs a matched ancestry admixture PCA result."
        )
    masks = local_path(Path.cwd(), str(params.masks))
    spec = _read_masks(masks, analysis.cohort.build)
    stem = analysis.outdir / "cohort.burden"
    outputs = {
        role: analysis.outdir / f"{stem.name}.{suffix}"
        for role, suffix in (
            ("covariates", "covariates.tsv"),
            ("annotations", "annotations.tsv"),
            ("set_list", "sets.tsv"),
            ("mask_definitions", "masks.tsv"),
            ("genotypes", "vcf"),
        )
    }
    vcf_output = outputs["genotypes"]
    indexes = [
        path
        for ext in (".csi", ".tbi")
        for path in (vcf_output.with_suffix(".vcf" + ext), vcf_output.with_suffix(ext))
    ]
    analysis.check_targets(stem, [*outputs.values(), *indexes], extra_inputs=[masks])
    verify_dependencies(["bcftools"])
    analysis.outdir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=analysis.outdir, prefix=".wgse_burden_") as work:
        staged = {role: Path(work) / path.name for role, path in outputs.items()}
        with analysis.prepare() as scan:
            _write_covariates(
                staged["covariates"], scan, labels, params.min_pca_overlap
            )
            with (
                _output(staged["genotypes"]) as vcf,
                _output(staged["annotations"]) as annotations,
            ):
                genes, categories, seen, written = _write_genotypes(
                    vcf, annotations, scan, spec, labels
                )
            if not written:
                raise UsageError(
                    "No mask variants have complete, polymorphic diploid calls."
                )
            with _output(staged["set_list"]) as stream:
                for gene, (chrom, pos, ids) in sorted(
                    genes.items(),
                    key=lambda item: (int(item[1][0]), item[1][1], item[0]),
                ):
                    stream.write(f"{gene}\t{chrom}\t{pos}\t{','.join(ids)}\n")
            with _output(staged["mask_definitions"]) as stream:
                retained_masks = 0
                removed_categories = set()
                for name, requested in spec.masks.items():
                    retained = [
                        category for category in requested if category in categories
                    ]
                    removed_categories.update(set(requested) - categories)
                    if retained:
                        stream.write(f"{name}\t{','.join(retained)}\n")
                        retained_masks += 1
        publish_output_set(
            {staged[role]: path for role, path in outputs.items()},
            retire=indexes,
            checkpoint=checkpoint,
            finalize=checkpoint,
            preserve_permissions=False,
        )

    result = current_result()
    result.set_manifest_stem(stem)
    for role, path in outputs.items():
        result.add_output(
            path,
            f"cohort_burden_{role}",
            kind="vcf" if role == "genotypes" else "tsv",
            omit_sample_names=role == "genotypes",
        )
    result.add_metrics(
        samples=len(labels),
        requested_variants=len(spec.annotations),
        absent_or_out_of_scope=len(spec.annotations) - seen,
        nonpolymorphic_or_incomplete=seen - written,
        variants=written,
        genes=len(genes),
        masks=retained_masks,
        reference_build=analysis.cohort.build,
        min_depth=params.min_depth,
        min_gq=params.min_gq,
        min_pca_overlap=params.min_pca_overlap,
    )
    if removed_categories:
        warn(
            "cohort_burden_masks_pruned",
            "An annotation category had no retained variants and was removed from the mask definitions.",
            omitted_categories=len(removed_categories),
            omitted_masks=len(spec.masks) - retained_masks,
        )
    warn(
        "cohort_private_burden_handoff",
        "Burden files contain individual-level genetic data; keep them private and use them locally.",
    )
    human_output(
        f"{written:,} variants across {len(genes):,} sets for local REGENIE: {analysis.outdir}"
    )
