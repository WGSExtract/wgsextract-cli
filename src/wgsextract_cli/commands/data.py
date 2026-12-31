"""``data``: list, status, get, check, remove and recheck managed datasets."""

from __future__ import annotations

import argparse
import json
from typing import Any

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.data import (
    DATASETS,
    DataCheckParams,
    DataGetParams,
    DataListParams,
    DataRecheckParams,
    DataRemoveParams,
    DataStatusParams,
)
from wgsextract_cli.commands.data_resources import (
    acmg_data as ref_acmg_data,
)
from wgsextract_cli.commands.data_resources import (
    cytobands as ref_cytobands,
)
from wgsextract_cli.commands.data_resources import datasets
from wgsextract_cli.commands.data_resources import (
    gtex as ref_gtex,
)
from wgsextract_cli.commands.data_resources import (
    recheck as ref_recheck,
)
from wgsextract_cli.commands.data_resources import (
    regulatory as ref_regulatory,
)
from wgsextract_cli.commands.data_resources import status as data_status
from wgsextract_cli.commands.data_resources.vep import (
    run_vep_delete,
    run_vep_download,
    run_vep_verify,
)
from wgsextract_cli.commands.ref import (
    library_status as ref_status,
)
from wgsextract_cli.commands.ref import (
    managed_resources,
)
from wgsextract_cli.core.download_progress import format_bytes
from wgsextract_cli.core.ref_library.assets import resolve_status_library
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.utils import UsageError

_DATASET_DESCRIPTIONS: dict[str, str] = {
    "aadr": "AADR v66.p1 2M SNP panel (CC0)",
    "acmg-data": "fastVEP research ACMG databases and Ensembl GFF3",
    "alphamissense": "AlphaMissense pathogenicity scores (hg19/hg38)",
    "ancestry": "HGDP+1KG ancestry reference, regions and painting",
    "bootstrap": "Reference library bootstrap (chains, templates, support)",
    "cadd": "CADD v1.7 deleteriousness scores (hg19/hg38)",
    "clinvar": "NCBI ClinVar clinical significance VCFs (hg19/hg38)",
    "cytobands": "UCSC primary-chromosome cytoband tables (hg19/hg38)",
    "dbsnp": "dbSNP 157 common rsIDs and SQLite lookup (hg19/hg38/t2t)",
    "gene-map": "RefSeq gene maps and exon/transcript models (hg19/hg38)",
    "gerp": "GERP++ conservation bigWigs (hg19/hg38)",
    "gnomad": "gnomAD population allele frequencies (v2.1.1 / v4.1)",
    "gnomad-sv": "gnomAD structural-variant frequency tables (SR / LR)",
    "gtex": "GTEx v10 GRCh38 eQTL track (SuSiE / tissue pairs)",
    "haplogrep": "Haplogrep 3 mtDNA phylogeny trees",
    "mitoleaf": "mitoLEAF published mitogenomes (CC BY 4.0)",
    "imputation": "1000 Genomes 30x GRCh38 GLIMPSE2 imputation panel",
    "microarray-targets": "Genome-wide microarray target sites (from bootstrap)",
    "pgs": "PGS Catalog curated weights and HGDP+1KG percentile reference (hg38)",
    "pharmgkb": "PharmGKB drug-response annotations (hg38)",
    "phylop": "UCSC PhyloP 100-way conservation bigWigs (hg19/hg38)",
    "regulatory": "ENCODE SCREEN v4 GRCh38 cCRE regulatory track",
    "revel": "REVEL missense pathogenicity scores (hg19/hg38)",
    "somalier": "Somalier sites and 1000 Genomes kinship sketches",
    "spliceai": "SpliceAI splicing scores (hg38 Ensembl MANE)",
    "vep": "VEP transcript cache (vep-rs or Ensembl VEP)",
    "ybrowse": "yBrowse sites-only Y-DNA SNP snapshots (hg38/hg19)",
    "yleaf": "Yleaf Y-DNA trees and marker tables (hg19/hg38/t2t)",
}


def _dataset_status_entry(
    dataset: str, status: dict[str, Any], sizes: dict[str, int]
) -> dict[str, Any]:
    installed = False
    state = "missing"
    size_bytes = sizes.get(dataset, 0)

    if dataset == "bootstrap":
        boot = status.get("bootstrap") or {}
        installed = bool(boot.get("installed"))
        state = (
            "update"
            if boot.get("updateAvailable")
            else "installed"
            if installed
            else "missing"
        )
    elif dataset == "vep":
        vep = status.get("vepCache") or {}
        states = list((vep.get("states") or {}).values())
        installed = bool(vep.get("versions")) and any(s == "installed" for s in states)
        state = (
            "unindexed"
            if any(s == "unindexed" for s in states)
            else "installed"
            if installed
            else "missing"
        )
    elif dataset in (
        "clinvar",
        "gnomad",
        "revel",
        "phylop",
        "cadd",
        "gerp",
        "spliceai",
        "alphamissense",
        "pharmgkb",
    ):
        builds = (status.get("annotations") or {}).get(dataset) or {}
        installed = any(bool(v.get("installed")) for v in builds.values())
        present = any(bool(v.get("file")) for v in builds.values())
        state = "installed" if installed else "unindexed" if present else "missing"
    elif dataset == "dbsnp":
        dbsnp_map = status.get("dbsnp") or {}
        installed = any(bool(v.get("installed")) for v in dbsnp_map.values())
        state = "installed" if installed else "missing"
        size_bytes = sum(sizes.get(f"dbsnp-{b}", 0) for b in dbsnp_map)
    elif dataset == "cytobands":
        managed = status.get("managedResources") or {}
        states = [
            managed.get(b, {}).get("cytobands", "missing") for b in ("hg38", "hg19")
        ]
        installed = any(s == "installed" for s in states)
        state = (
            "installed"
            if installed
            else "unindexed"
            if any(s == "unindexed" for s in states)
            else "missing"
        )
        size_bytes = sizes.get("cytobands-hg38", 0) + sizes.get("cytobands-hg19", 0)
    elif dataset == "microarray-targets":
        managed = status.get("managedResources") or {}
        states = [
            managed.get(b, {}).get("microarray-targets", "missing")
            for b in ("hg38", "hg19")
        ]
        installed = any(s == "installed" for s in states)
        state = (
            "installed"
            if installed
            else "unindexed"
            if any(s == "unindexed" for s in states)
            else "missing"
        )
    elif dataset == "gene-map":
        installed = bool((status.get("geneMap") or {}).get("installed"))
        state = "installed" if installed else "missing"
    elif dataset == "gnomad-sv":
        sv = status.get("gnomadSv") or {}
        installed = any(bool(v) for v in sv.values())
        state = "installed" if installed else "missing"
    elif dataset == "acmg-data":
        acmg = status.get("acmgData") or {}
        installed = bool(acmg.get("installed"))
        state = "installed" if installed else "missing"
    elif dataset == "imputation":
        from wgsextract_cli.core import imputation_panel

        ref_info = status.get("referenceLibrary") or {}
        reflib = ref_info.get("path", "") if ref_info.get("exists") else ""
        installed = bool(reflib and imputation_panel.installed_chromosomes(reflib))
        state = "installed" if installed else "missing"
    elif dataset == "ybrowse":
        installed = bool(
            (status.get("ybrowse") or {}).get("installed")
            or (status.get("ybrowseGrch37") or {}).get("installed")
        )
        state = "installed" if installed else "missing"
    else:
        entry = status.get(dataset) or {}
        installed = bool(entry.get("installed"))
        state = "installed" if installed else "missing"

    return {
        "id": dataset,
        "status": state,
        "installed": installed,
        "size_bytes": size_bytes,
        "size": format_bytes(size_bytes) if size_bytes else "-",
        "description": _DATASET_DESCRIPTIONS[dataset],
    }


def run_data_list(params: DataListParams) -> None:
    status_params = DataStatusParams(
        ref=params.ref,
        vep_cache=params.vep_cache,
        inventory_only=False,
    )
    full = data_status.build_data_status(status_params)
    reflib = full["referenceLibrary"]["path"]
    full["managedResources"] = (
        managed_resources.managed_inventory(reflib)
        if full["referenceLibrary"]["exists"]
        else {}
    )
    sizes = (
        managed_resources.resource_disk_sizes(reflib)
        if full["referenceLibrary"]["exists"]
        else {}
    )
    rows = [_dataset_status_entry(ds, full, sizes) for ds in DATASETS]
    current_result().set_details({"library": reflib, "datasets": rows})
    human_output(f"Managed datasets in {reflib}:")
    human_output(f"  {'Dataset':<20} {'Status':<11} {'Size':<10} Description")
    for row in rows:
        human_output(
            f"  {row['id']:<20} {row['status']:<11} {row['size']:<10} {row['description']}"
        )


def run_data_status(params: DataStatusParams, values: bool = False) -> None:
    status = data_status.build_data_status(params)
    current_result().set_details(status)
    if params.inventory_only:
        return
    if values:
        human_output(
            json.dumps({"values": ref_status.ref_status_values(status)}, sort_keys=True)
        )
        return
    ref_status.print_ref_status(status)


def run_data_get(params: DataGetParams) -> None:
    ds = params.dataset
    if ds == "vep":
        run_vep_download(params)
    elif ds == "bootstrap":
        datasets.run_bootstrap(params)
    elif ds == "aadr":
        datasets.run_aadr(params)
    elif ds == "acmg-data":
        ref_acmg_data.run_acmg_data(params)
    elif ds == "alphamissense":
        datasets.run_alphamissense(params)
    elif ds == "ancestry":
        datasets.run_ancestry_reference(params)
    elif ds == "pgs":
        datasets.run_pgs_reference(params)
    elif ds == "cadd":
        datasets.run_cadd(params)
    elif ds == "clinvar":
        datasets.run_clinvar(params)
    elif ds == "cytobands":
        ref_cytobands.run_cytobands(params, download=True)
    elif ds == "dbsnp":
        datasets.run_dbsnp(params)
    elif ds == "gene-map":
        datasets.run_gene_map(params)
    elif ds == "gerp":
        datasets.run_gerp(params)
    elif ds == "gnomad":
        datasets.run_gnomad(params, download=True)
    elif ds == "gnomad-sv":
        datasets.run_gnomad_sv(params)
    elif ds == "gtex":
        ref_gtex.run_gtex(params, download=True)
    elif ds == "haplogrep":
        datasets.run_haplogrep_reference(params)
    elif ds == "mitoleaf":
        from wgsextract_cli.core.mitoleaf import CREDIT, ensure_table

        path = ensure_table(params.library())
        current_result().add_output(str(path), "reference_resource")
        human_output(CREDIT)
    elif ds == "imputation":
        datasets.run_imputation(params)
    elif ds == "microarray-targets":
        datasets.run_microarray_targets(params)
    elif ds == "pharmgkb":
        datasets.run_pharmgkb(params)
    elif ds == "phylop":
        datasets.run_phylop(params)
    elif ds == "regulatory":
        ref_regulatory.run_regulatory(params)
    elif ds == "revel":
        datasets.run_revel(params)
    elif ds == "somalier":
        datasets.run_somalier(params)
    elif ds == "spliceai":
        datasets.run_spliceai(params)
    elif ds == "ybrowse":
        datasets.run_ybrowse(params)
    elif ds == "yleaf":
        datasets.run_yleaf_reference(params)
    else:
        raise UsageError(f"Unknown dataset: {ds!r}.")


def run_data_check(params: DataCheckParams) -> None:
    ds = params.dataset
    if ds == "vep":
        run_vep_verify(params)
        return
    if ds == "cytobands":
        ref_cytobands.run_cytobands(params, download=False)
        return
    if ds == "gtex":
        ref_gtex.run_gtex(params, download=False)
        return
    if ds == "regulatory":
        ref_regulatory.check_regulatory(params)
        return
    if ds == "acmg-data":
        ref_acmg_data.check_acmg_data(params)
        return
    if ds == "gnomad" and params.build is None and params.release is not None:
        # Preserve offline build/verification check of gnomAD when --build is omitted.
        datasets.check_gnomad(params)
        return
    library = resolve_status_library(params.ref)
    build = params.build if params.build is not None else "hg38"
    details = managed_resources.verify_resource(
        library,
        ds,
        build,
        release=params.release,
        source=params.source,
        chromosomes=params.chromosomes,
    )
    current_result().set_details(details)
    human_output(f"Verified {ds}.")


def run_data_remove(params: DataRemoveParams) -> None:
    ds = params.dataset
    if ds == "vep":
        run_vep_delete(params)
    elif ds == "acmg-data":
        ref_acmg_data.remove_acmg_data(params)
    elif ds == "cytobands":
        ref_cytobands.run_cytobands(params, delete=True)
    elif ds == "gtex":
        ref_gtex.run_gtex(params, delete=True)
    elif ds == "regulatory":
        ref_regulatory.remove_regulatory(params)
    else:
        datasets.remove_library_dataset(params)


_cli_data_list = cli_handler(DataListParams, run_data_list)
_cli_data_status = cli_handler(DataStatusParams, run_data_status, values="values")
cmd_data_get = cli_handler(DataGetParams, run_data_get)
cmd_data_check = cli_handler(DataCheckParams, run_data_check)
cmd_data_remove = cli_handler(DataRemoveParams, run_data_remove)
cmd_data_recheck = cli_handler(DataRecheckParams, ref_recheck.run_recheck)


def cmd_data_list(args: argparse.Namespace) -> None:
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_data_list(args)


def cmd_data_status(args: argparse.Namespace) -> None:
    if "ref" not in getattr(args, "_explicit_dests", set()):
        args.ref = None
    _cli_data_status(args)
