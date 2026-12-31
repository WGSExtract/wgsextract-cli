"""Shared reference-library inventory and status reporting."""

import contextlib
import os
import re
from os import fspath
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import with_config_defaults
from wgsextract_cli.api._specs.data import DataCheckParams
from wgsextract_cli.api._specs.ref import RefStatusParams, resolve_mygenomes_library
from wgsextract_cli.core import (
    acmg_data,
    ancestry_reference,
    bwa_mem2,
    dbsnp,
    gnomad_sv,
    gtex_data,
    read_scope,
    regulatory_data,
    sample_workspace,
    somalier_resources,
)
from wgsextract_cli.core.aadr_resources import (
    aadr_2m_path,
    aadr_dir,
    aadr_ho_1240k_path,
    aadr_installed,
    aadr_legacy_2m_path,
)
from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import (
    BOOTSTRAP_MAJOR,
    BOOTSTRAP_URL,
    BOOTSTRAP_VERSION,
    MINIMAP2_INDEX_PRESETS,
)
from wgsextract_cli.core.data_catalog import (
    compatible_data_packs,
    data_pack_update,
    is_newer_version,
    load_cached_catalog,
    mirror_pack_version,
    parse_version,
)
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.file_lock import held
from wgsextract_cli.core.gene_map import are_gene_maps_installed, gene_map_exists
from wgsextract_cli.core.mini_genome import status as test_genome_status
from wgsextract_cli.core.online_only import local_reads_only
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import (
    build_hint,
    find_annotation_resource,
    find_annotation_vcf,
    first_existing_file,
    first_installed_ploidy_file,
    genome_asset_bytes,
    genome_index_locks,
    is_configured_reference,
    is_fasta_path,
    reference_dict_path,
    reference_genomes_dir,
)
from wgsextract_cli.core.ref_library.assets import (
    resolve_status_library as resolve_status_library,
)
from wgsextract_cli.core.ref_library.layout import download_dirs
from wgsextract_cli.core.ref_library.processing import bootstrap_installed_version
from wgsextract_cli.core.reference_processing import bootstrap_has_support_assets
from wgsextract_cli.core.reference_resolver import ReferenceLibrary
from wgsextract_cli.core.resource_mirrors import resources as mirror_catalog
from wgsextract_cli.core.results import human_output
from wgsextract_cli.core.utils import WGSExtractError

from .managed_resources import (
    GNOMAD_RELEASE_EXTENSIONS,
    dbsnp_releases,
    managed_inventory,
    resource_disk_sizes,
    test_genome_inventory,
)

# Annotation data the ref commands download into <library>/ref, as
# (key, label, file extensions, builds): <key>_<build><ext>, tabix-indexed
# (bigWig files are self-indexed).
ANNOTATION_DATA = [
    ("clinvar", "ClinVar", (".vcf.gz",), ("hg19", "hg38")),
    ("gnomad", "gnomAD", (".tsv.gz", ".vcf.bgz", ".vcf.gz"), ("hg19", "hg38")),
    ("revel", "REVEL", (".tsv.gz",), ("hg19", "hg38")),
    ("phylop", "PhyloP", (".bw", ".tsv.gz"), ("hg19", "hg38")),
    ("cadd", "CADD", (".tsv.gz",), ("hg19", "hg38")),
    ("gerp", "GERP", (".bw",), ("hg19", "hg38")),
    ("spliceai", "SpliceAI", (".vcf.gz", ".vcf.bgz"), ("hg19", "hg38")),
    ("alphamissense", "AlphaMissense", (".tsv.gz",), ("hg19", "hg38")),
    ("pharmgkb", "PharmGKB", (".tsv.gz", ".vcf.gz"), ("hg38",)),
]


def build_ref_status(params: RefStatusParams) -> dict[str, Any]:
    with sample_workspace.recording_paused():
        return _build_ref_status(params)


def _bundled_mirror_version(catalog_id: str) -> str | None:
    entry = next(
        (item for item in mirror_catalog().values() if item.get("id") == catalog_id),
        None,
    )
    if not entry:
        return None
    return mirror_pack_version(entry)


def _overlay_remote_update(
    entry: dict[str, Any],
    pack_id: str,
    packs: dict[str, dict[str, Any]],
    *,
    installed: bool,
    installed_version: str | None = None,
    bundled_version: str | None = None,
    updates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if pack_id not in packs:
        return entry
    info = data_pack_update(
        pack_id,
        installed_version if installed else None,
        bundled_version=bundled_version,
        packs=packs,
    )
    entry["availableVersion"] = info["availableVersion"]
    entry["updateAvailable"] = info["updateAvailable"]
    if installed and installed_version:
        entry["installedVersion"] = installed_version
    if info.get("downloadBytes") is not None:
        entry["downloadBytes"] = info["downloadBytes"]
    if updates is not None:
        updates[pack_id] = info
    return entry


def _overlay_annotation_updates(
    annotations: dict[str, dict[str, dict[str, Any]]],
    packs: dict[str, dict[str, Any]],
    updates: dict[str, dict[str, Any]],
) -> None:
    for key, builds in annotations.items():
        for build, build_entry in builds.items():
            pack_id = f"{key}-{build}"
            if pack_id not in packs:
                continue
            baseline = _bundled_mirror_version(pack_id)
            _overlay_remote_update(
                build_entry,
                pack_id,
                packs,
                installed=bool(build_entry.get("installed")),
                installed_version=baseline,
                bundled_version=baseline,
                updates=updates,
            )


def _overlay_dbsnp_updates(
    dbsnp_state: dict[str, dict[str, object]],
    managed: dict[str, dict[str, str]] | None,
    packs: dict[str, dict[str, Any]],
    updates: dict[str, dict[str, Any]],
) -> None:
    for build, build_entry in dbsnp_state.items():
        pack_id = f"dbsnp-{build}"
        if pack_id not in packs:
            continue
        installed = bool(build_entry.get("installed"))
        installed_release = str(build_entry.get("installedRelease") or "") or None
        info = data_pack_update(
            pack_id,
            installed_release if installed else None,
            bundled_version=dbsnp.DBSNP_RELEASE,
            packs=packs,
        )
        build_entry["availableRelease"] = info["availableVersion"]
        if info["updateAvailable"]:
            build_entry["updateAvailable"] = True
            if managed is not None and build in managed and installed:
                managed[build]["dbsnp"] = "update"
        updates[pack_id] = info


def _data_catalog_summary(
    catalog: dict[str, Any] | None, updates: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    return {
        "cached": catalog is not None,
        "catalogVersion": catalog.get("catalog_version") if catalog else None,
        "generatedAt": catalog.get("generated_at") if catalog else None,
        "updates": updates,
    }


_CYTOBAND_BASELINE_VERSION = "2026-11-20"


def _overlay_gene_map_updates(
    reflib: str,
    packs: dict[str, dict[str, Any]],
    updates: dict[str, dict[str, Any]],
    *,
    managed: dict[str, dict[str, str]] | None = None,
    gene_map: dict[str, Any] | None = None,
) -> None:
    per_build: list[tuple[str, str, dict[str, Any], str | None, bool]] = []
    for build in ("hg19", "hg38"):
        pack_id = (
            f"gene-map-{build}"
            if f"gene-map-{build}" in packs
            else "gene-map"
            if "gene-map" in packs
            else None
        )
        if pack_id is None:
            continue
        baseline = _bundled_mirror_version(f"gene-map-{build}")
        installed = (
            managed.get(build, {}).get("gene-map") == "installed"
            if managed is not None
            else gene_map_exists(reflib, build)
        )
        info = data_pack_update(
            pack_id,
            baseline if installed else None,
            bundled_version=baseline,
            packs=packs,
        )
        per_build.append((build, pack_id, info, baseline, installed))
        if pack_id != "gene-map":
            updates[pack_id] = info
        elif pack_id not in updates or info["updateAvailable"]:
            updates[pack_id] = info
        if (
            managed is not None
            and info["updateAvailable"]
            and managed.get(build, {}).get("gene-map") == "installed"
        ):
            managed[build]["gene-map"] = "update"
    if gene_map is None or not per_build:
        return
    updating = [item for item in per_build if item[2]["updateAvailable"]]
    chosen = updating[0] if updating else per_build[0]
    gene_map["availableVersion"] = chosen[2]["availableVersion"]
    gene_map["updateAvailable"] = bool(updating)
    installed_items = [item for item in per_build if item[4] and item[3]]
    if installed_items:
        gene_map["installedVersion"] = (
            updating[0][3] if updating and updating[0][3] else installed_items[0][3]
        )
    byte_items = updating or per_build
    seen_packs: set[str] = set()
    total_bytes = 0
    has_bytes = False
    for _, pack_id, info, _, _ in byte_items:
        if pack_id in seen_packs:
            continue
        seen_packs.add(pack_id)
        size = info.get("downloadBytes")
        if isinstance(size, int):
            total_bytes += size
            has_bytes = True
    if has_bytes:
        gene_map["downloadBytes"] = total_bytes


def _ybrowse_snapshot_date(snapshot_dir: str | Path) -> str | None:
    """Read a comparable ISO date from a yBrowse snapshot's ``manifest.json``."""
    from wgsextract_cli.core import ybrowse as ybrowse_core

    folder = Path(snapshot_dir)
    manifest_file = folder / "manifest.json"
    if read_scope.may_follow(manifest_file) and manifest_file.is_file():
        try:
            with local_reads_only():
                data = ybrowse_core.read_snapshot_manifest(folder, guard_reads=True)
        except (OSError, ValueError, OnlineOnlyError):
            data = None
        if isinstance(data, dict):
            for key in ("source_date", "retrieved_at", "created_at", "built_at"):
                raw = data.get(key)
                if isinstance(raw, str) and len(raw) >= 10:
                    return raw[:10]
    return folder.name or None


def _regulatory_installed_version(provenance: dict[str, Any] | None) -> str | None:
    if not isinstance(provenance, dict):
        return None
    for key in ("retrieved_at", "created_at", "version"):
        raw = provenance.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw[:10] if len(raw) >= 10 and raw[4:5] == "-" else raw.strip()
    return "4"


def _pack_installed_version_defaults() -> dict[str, str | None]:
    from wgsextract_cli.core import aadr_resources, haplogrep_trees, mitoleaf
    from wgsextract_cli.ydna.yleaf_native import trees as yleaf_trees

    yleaf_default = yleaf_trees.MANIFEST.get("trees", {}).get(
        yleaf_trees.DEFAULT_TREE, {}
    )
    haplogrep_default = haplogrep_trees.MANIFEST.get("trees", {}).get(
        haplogrep_trees.DEFAULT_TREE, {}
    )
    return {
        "aadr": aadr_resources.AADR_VERSION,
        "ancestry": "1",
        "mitoleaf": mitoleaf.VERSION,
        "yleaf": str(yleaf_default.get("version") or "") or None,
        "haplogrep": str(haplogrep_default.get("version") or "") or None,
    }


def _build_ref_status(params: RefStatusParams) -> dict[str, Any]:
    reflib = resolve_status_library(params.ref)
    remote_catalog = load_cached_catalog(reflib)
    packs = compatible_data_packs(remote_catalog)
    catalog_updates: dict[str, dict[str, Any]] = {}
    if params.inventory_only:
        genomes_dir = Path(reference_genomes_dir(reflib))
        annotations_allowed = read_scope.may_follow(reflib)
        genomes_allowed = read_scope.may_follow(genomes_dir)
        available = annotations_allowed and Path(reflib).is_dir()
        genomes_exists = genomes_allowed and genomes_dir.is_dir()
        genomes_available = genomes_allowed and (
            genomes_exists
            or (
                available
                and genomes_dir == Path(reflib, "genomes")
                and not genomes_dir.exists()
            )
        )
        annotations = _annotation_status(reflib) if available else {}
        managed = managed_inventory(reflib) if available else {}
        if available and packs:
            defaults = _pack_installed_version_defaults()
            _overlay_annotation_updates(annotations, packs, catalog_updates)
            for build in ("hg19", "hg38", "t2t"):
                pack_id = f"dbsnp-{build}"
                if (
                    pack_id in packs
                    and managed.get(build, {}).get("dbsnp") == "installed"
                ):
                    local_rel = dbsnp_releases(reflib).get(build)
                    info = data_pack_update(
                        pack_id,
                        local_rel,
                        bundled_version=dbsnp.DBSNP_RELEASE,
                        packs=packs,
                    )
                    if info["updateAvailable"]:
                        managed[build]["dbsnp"] = "update"
                    catalog_updates[pack_id] = info
            _overlay_gene_map_updates(reflib, packs, catalog_updates, managed=managed)
            if "microarray-targets" in packs:
                local_bootstrap = (
                    bootstrap_installed_version(reflib)
                    if bootstrap_has_support_assets(reflib)
                    else None
                )
                info = data_pack_update(
                    "microarray-targets",
                    local_bootstrap,
                    bundled_version=BOOTSTRAP_VERSION,
                    packs=packs,
                )
                catalog_updates["microarray-targets"] = info
                if info["updateAvailable"]:
                    for build in ("hg19", "hg38"):
                        if (
                            managed.get(build, {}).get("microarray-targets")
                            == "installed"
                        ):
                            managed[build]["microarray-targets"] = "update"
            if "aadr" in packs:
                info = data_pack_update(
                    "aadr",
                    defaults["aadr"]
                    if managed.get("shared", {}).get("aadr") == "installed"
                    else None,
                    bundled_version=defaults["aadr"],
                    packs=packs,
                )
                catalog_updates["aadr"] = info
                if (
                    info["updateAvailable"]
                    and managed.get("shared", {}).get("aadr") == "installed"
                ):
                    managed["shared"]["aadr"] = "update"
            for build in ("hg19", "hg38"):
                cyto_pack = f"cytobands-{build}"
                if (
                    cyto_pack in packs
                    and managed.get(build, {}).get("cytobands") == "installed"
                ):
                    info = data_pack_update(
                        cyto_pack,
                        _CYTOBAND_BASELINE_VERSION,
                        bundled_version=_CYTOBAND_BASELINE_VERSION,
                        packs=packs,
                    )
                    catalog_updates[cyto_pack] = info
                    if info["updateAvailable"]:
                        managed[build]["cytobands"] = "update"
            for build in ("hg19", "hg38"):
                ybrowse_pack = f"ybrowse-{build}"
                if (
                    ybrowse_pack in packs
                    and managed.get(build, {}).get("ybrowse") == "installed"
                ):
                    ybrowse_local = _ybrowse_status(reflib, build)
                    local_ver = (
                        _ybrowse_snapshot_date(ybrowse_local["file"])
                        if ybrowse_local["file"]
                        else None
                    )
                    info = data_pack_update(ybrowse_pack, local_ver, packs=packs)
                    catalog_updates[ybrowse_pack] = info
                    if info["updateAvailable"]:
                        managed[build]["ybrowse"] = "update"
        payload: dict[str, Any] = {
            "referenceLibrary": {
                "path": reflib,
                "exists": available,
                "allowed": annotations_allowed,
            },
            "referenceGenomeLibrary": {
                "path": str(genomes_dir),
                "exists": genomes_exists,
                "allowed": genomes_allowed,
                "available": genomes_available,
            },
            "annotations": annotations,
            "gnomadReleases": _gnomad_release_status(reflib) if available else {},
            "managedResources": managed,
            "dbsnpReleases": dbsnp_releases(reflib) if available else {},
            "resourceSizes": resource_disk_sizes(reflib) if available else {},
            "bootstrap": _bootstrap_status(reflib, packs=packs, updates=catalog_updates)
            if available
            else {},
            "testGenome": test_genome_inventory(
                Path(resolve_mygenomes_library(params.mygenomes_library))
            ),
            "genomes": _genome_status(reflib) if genomes_available else [],
            "vepCache": _vep_cache_status(settings.get("vep_cache_directory"), reflib)
            if available
            else {"versions": []},
            "dataCatalog": _data_catalog_summary(remote_catalog, catalog_updates),
        }
        if available:
            ancestry = _ancestry_status(reflib)
            if "ancestry" in packs:
                _overlay_remote_update(
                    ancestry,
                    "ancestry",
                    packs,
                    installed=bool(ancestry.get("installed")),
                    installed_version="1",
                    bundled_version="1",
                    updates=catalog_updates,
                )
            payload["ancestry"] = ancestry
        return payload
    datasets = resolve_mygenomes_library(params.mygenomes_library)
    input_path = fspath(params.input) if params.input else None
    annotation_vcf = fspath(params.annotation_vcf) if params.annotation_vcf else ""
    lib = ReferenceLibrary(reflib, input_path=input_path)
    build = build_hint(lib.build, input_path, reflib)
    annotation_file = lib.ref_vcf_tab or find_annotation_vcf(reflib, build)
    spliceai_file = lib.spliceai_vcf or find_annotation_resource(
        reflib, "spliceai", build, [".vcf.gz", ".vcf.bgz"]
    )
    alphamissense_file = lib.alphamissense_vcf or find_annotation_resource(
        reflib, "alphamissense", build, [".tsv.gz", ".vcf.gz", ".vcf.bgz"]
    )
    pharmgkb_file = lib.pharmgkb_vcf or find_annotation_resource(
        reflib, "pharmgkb", build, [".vcf.gz", ".vcf.bgz", ".tsv.gz"]
    )
    annotation_argument = annotation_vcf or annotation_file
    test_genome = test_genome_status(Path(datasets))
    aadr_ho_file = aadr_ho_1240k_path(reflib)
    aadr_2m_file = (
        aadr_2m_path(reflib)
        if aadr_2m_path(reflib).is_file() or not aadr_legacy_2m_path(reflib).is_file()
        else aadr_legacy_2m_path(reflib)
    )
    aadr = {
        "installed": aadr_installed(reflib),
        "file": str(aadr_dir(reflib)),
        "files": [str(aadr_ho_file), str(aadr_2m_file)],
    }
    screen = regulatory_data.path(reflib)
    gtex_params = with_config_defaults(
        DataCheckParams(dataset="gtex", ref=params.ref), only={"ref"}
    )
    gtex = gtex_data.path(
        str(gtex_params.library())
        if gtex_params.ref is None or read_scope.may_follow(gtex_params.ref)
        else reflib
    )

    defaults = _pack_installed_version_defaults()
    ancestry = _ancestry_status(reflib)
    yleaf = _yleaf_status(reflib)
    haplogrep = _haplogrep_status(reflib)
    mitoleaf_state = _mitoleaf_status(reflib)
    regulatory_prov = regulatory_data.provenance(screen)
    regulatory = {
        "installed": regulatory_prov is not None,
        "file": str(screen),
    }
    gtex_state = {"installed": gtex_data.installed(gtex), "file": str(gtex)}
    ybrowse = _ybrowse_status(reflib)
    ybrowse_grch37 = _ybrowse_status(reflib, "hg19")
    gene_map = {"installed": are_gene_maps_installed(reflib)}
    dbsnp_state = dbsnp.dbsnp_status(reflib)
    from wgsextract_cli.core.ref_library.processing import microarray_pack_installed

    annotation_vcf_state = {
        "installed": bool(annotation_file) or microarray_pack_installed(reflib),
        "file": annotation_file or str(Path(reflib, "microarray")),
        "argument": annotation_argument,
        "ready": bool(annotation_argument),
    }
    spliceai_state = {"installed": bool(spliceai_file), "file": spliceai_file}
    alphamissense_state = {
        "installed": bool(alphamissense_file),
        "file": alphamissense_file,
    }
    pharmgkb_state = {"installed": bool(pharmgkb_file), "file": pharmgkb_file}
    annotations = _annotation_status(reflib)

    if packs:
        _overlay_remote_update(
            aadr,
            "aadr",
            packs,
            installed=bool(aadr["installed"]),
            installed_version=defaults["aadr"],
            bundled_version=defaults["aadr"],
            updates=catalog_updates,
        )
        _overlay_remote_update(
            ancestry,
            "ancestry",
            packs,
            installed=bool(ancestry["installed"]),
            installed_version=defaults["ancestry"],
            bundled_version=defaults["ancestry"],
            updates=catalog_updates,
        )
        _overlay_remote_update(
            yleaf,
            "yleaf",
            packs,
            installed=bool(yleaf["installed"]),
            installed_version=defaults["yleaf"],
            bundled_version=defaults["yleaf"],
            updates=catalog_updates,
        )
        _overlay_remote_update(
            haplogrep,
            "haplogrep",
            packs,
            installed=bool(haplogrep["installed"]),
            installed_version=defaults["haplogrep"],
            bundled_version=defaults["haplogrep"],
            updates=catalog_updates,
        )
        _overlay_remote_update(
            mitoleaf_state,
            "mitoleaf",
            packs,
            installed=bool(mitoleaf_state["installed"]),
            installed_version=defaults["mitoleaf"],
            bundled_version=defaults["mitoleaf"],
            updates=catalog_updates,
        )
        _overlay_remote_update(
            regulatory,
            "regulatory",
            packs,
            installed=bool(regulatory["installed"]),
            installed_version=_regulatory_installed_version(regulatory_prov),
            bundled_version="4",
            updates=catalog_updates,
        )
        gtex_baseline = _bundled_mirror_version("gtex-hg38")
        _overlay_remote_update(
            gtex_state,
            "gtex-hg38",
            packs,
            installed=bool(gtex_state["installed"]),
            installed_version=gtex_baseline,
            bundled_version=gtex_baseline,
            updates=catalog_updates,
        )
        _overlay_remote_update(
            ybrowse,
            "ybrowse-hg38",
            packs,
            installed=bool(ybrowse["installed"]),
            installed_version=_ybrowse_snapshot_date(ybrowse["file"])
            if ybrowse["file"]
            else None,
            updates=catalog_updates,
        )
        _overlay_remote_update(
            ybrowse_grch37,
            "ybrowse-hg19",
            packs,
            installed=bool(ybrowse_grch37["installed"]),
            installed_version=_ybrowse_snapshot_date(ybrowse_grch37["file"])
            if ybrowse_grch37["file"]
            else None,
            updates=catalog_updates,
        )
        _overlay_gene_map_updates(reflib, packs, catalog_updates, gene_map=gene_map)
        _overlay_remote_update(
            annotation_vcf_state,
            "microarray-targets",
            packs,
            installed=bool(annotation_vcf_state["installed"]),
            installed_version=bootstrap_installed_version(reflib)
            if annotation_vcf_state["installed"]
            else None,
            bundled_version=BOOTSTRAP_VERSION,
            updates=catalog_updates,
        )
        _overlay_remote_update(
            spliceai_state,
            f"spliceai-{build or 'hg38'}",
            packs,
            installed=bool(spliceai_state["installed"]),
            installed_version=_bundled_mirror_version(f"spliceai-{build or 'hg38'}"),
            bundled_version=_bundled_mirror_version(f"spliceai-{build or 'hg38'}"),
            updates=catalog_updates,
        )
        _overlay_remote_update(
            alphamissense_state,
            f"alphamissense-{build or 'hg38'}",
            packs,
            installed=bool(alphamissense_state["installed"]),
            installed_version=_bundled_mirror_version(
                f"alphamissense-{build or 'hg38'}"
            ),
            bundled_version=_bundled_mirror_version(f"alphamissense-{build or 'hg38'}"),
            updates=catalog_updates,
        )
        _overlay_remote_update(
            pharmgkb_state,
            "pharmgkb-hg38",
            packs,
            installed=bool(pharmgkb_state["installed"]),
            installed_version=_bundled_mirror_version("pharmgkb-hg38"),
            bundled_version=_bundled_mirror_version("pharmgkb-hg38"),
            updates=catalog_updates,
        )
        _overlay_dbsnp_updates(dbsnp_state, None, packs, catalog_updates)
        _overlay_annotation_updates(annotations, packs, catalog_updates)
        for cyto_build in ("hg19", "hg38"):
            cyto_pack = f"cytobands-{cyto_build}"
            if cyto_pack in packs:
                from wgsextract_cli.core.cytobands import cytoband_path

                cyto_installed = (
                    read_scope.may_follow(cytoband_path(reflib, cyto_build))
                    and cytoband_path(reflib, cyto_build).is_file()
                )
                catalog_updates[cyto_pack] = data_pack_update(
                    cyto_pack,
                    _CYTOBAND_BASELINE_VERSION if cyto_installed else None,
                    bundled_version=_CYTOBAND_BASELINE_VERSION,
                    packs=packs,
                )

    return {
        "referenceLibrary": {
            "path": reflib,
            "exists": Path(reflib).is_dir(),
        },
        "referenceGenomeLibrary": {
            "path": reference_genomes_dir(reflib),
            "exists": Path(reference_genomes_dir(reflib)).is_dir(),
        },
        "mygenomesLibrary": {
            "path": datasets,
            "exists": Path(datasets).is_dir(),
        },
        "build": build,
        # The AADR 2M panel is an optional download, not part of the bootstrap.
        "bootstrap": _bootstrap_status(reflib, packs=packs, updates=catalog_updates),
        "aadr": aadr,
        "somalier": {
            "installed": somalier_resources.installed(reflib),
            "file": str(somalier_resources.folder(reflib)),
        },
        "ancestry": ancestry,
        "yleaf": yleaf,
        "haplogrep": haplogrep,
        "mitoleaf": mitoleaf_state,
        "gnomadSv": {
            f"{source}_{build}": gnomad_sv.installed(reflib, source, build)
            for source, build in gnomad_sv.CATALOGUES
        },
        "regulatory": regulatory,
        "gtex": gtex_state,
        "ybrowse": ybrowse,
        "ybrowseGrch37": ybrowse_grch37,
        "geneMap": gene_map,
        "dbsnp": dbsnp_state,
        "annotationVcf": annotation_vcf_state,
        "spliceai": spliceai_state,
        "alphamissense": alphamissense_state,
        "pharmgkb": pharmgkb_state,
        "annotations": annotations,
        "acmgData": _acmg_status(reflib),
        "vepCache": _vep_cache_status(lib.vep_cache, reflib),
        "pgs": _pgs_status(reflib),
        "pharmcat": _pharmcat_status(reflib),
        "genomes": _genome_status(reflib),
        "ploidy": _ploidy_status(reflib),
        "mappabilityMaps": _mappability_map_status(reflib),
        "testGenome": test_genome,
        "dataCatalog": _data_catalog_summary(remote_catalog, catalog_updates),
    }


def _ancestry_status(reflib: str) -> dict[str, Any]:
    path = ancestry_reference.path(reflib)
    regions = ancestry_reference.regions_path(reflib)
    painting = ancestry_reference.painting_path(reflib)
    return {
        "installed": read_scope.may_follow(path)
        and ancestry_reference.installed(reflib),
        "file": str(path),
        # The optional regional view (#2349), installed beside the base file.
        "regions": {
            "installed": read_scope.may_follow(regions)
            and ancestry_reference.regions_installed(reflib),
            "file": str(regions),
        },
        # The chromosome painting reference (#2353), which --paint needs.
        "painting": {
            "installed": read_scope.may_follow(painting)
            and ancestry_reference.painting_installed(reflib),
            "file": str(painting),
        },
    }


def _pgs_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core import pgs_reference

    folder = pgs_reference.folder(reflib)
    cal = pgs_reference.path(reflib)
    cal_ok = read_scope.may_follow(cal) and pgs_reference.installed(reflib)
    curated_ok = pgs_reference.curated_catalog_installed(reflib)
    return {
        "installed": cal_ok and curated_ok,
        "calibrationInstalled": cal_ok,
        "curatedInstalled": curated_ok,
        "file": str(folder),
    }


def _cached_files(root: Path, files: dict[str, Any]) -> bool:
    for name, meta in files.items():
        path = root / name
        try:
            if (
                not read_scope.may_follow(path)
                or not path.is_file()
                or path.is_symlink()
                or path.stat().st_size != meta["size"]
            ):
                return False
        except OSError:
            return False
    return True


def _yleaf_status(reflib: str) -> dict[str, Any]:
    """``installed`` once every built-in tree is ready for every build, as
    ``data get yleaf`` leaves it; ``installedTrees`` lists the trees
    ready for at least one build."""
    from wgsextract_cli.ydna.yleaf_native import trees

    base = Path(reflib)
    installed_trees: list[str] = []
    complete = True
    for tree_id in trees.TREE_IDS:
        ready = [
            build
            for build in trees.BUILDS
            if all(
                trees.asset_cached(asset)
                for asset in trees.tree_download_assets(tree_id, build, base)
            )
        ]
        if ready:
            installed_trees.append(tree_id)
        complete = complete and len(ready) == len(trees.BUILDS)
    return {
        "installed": complete,
        "installedTrees": installed_trees,
        "file": str(base / "yleaf"),
    }


def _mitoleaf_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core import mitoleaf

    path = mitoleaf.table_path(Path(reflib))
    return {
        "installed": _cached_files(path.parent, {path.name: {"size": mitoleaf.SIZE}}),
        "file": str(path),
        "version": mitoleaf.VERSION,
    }


def _haplogrep_status(reflib: str) -> dict[str, Any]:
    """``installed`` once every pinned tree is, as ``data get haplogrep``
    leaves it; ``installedTrees`` lists those present."""
    from wgsextract_cli.core import haplogrep_trees

    base = Path(reflib)
    installed_trees = [
        tree_id
        for tree_id in haplogrep_trees.TREE_IDS
        if _cached_files(
            haplogrep_trees.tree_location(tree_id, base).path.parent,
            haplogrep_trees.MANIFEST["trees"][tree_id]["files"],
        )
    ]
    return {
        "installed": len(installed_trees) == len(haplogrep_trees.TREE_IDS),
        "installedTrees": installed_trees,
        "file": str(base / "haplogrep3"),
    }


def _bootstrap_download_bytes() -> int | None:
    from wgsextract_cli.core.cytobands import CYTOBAND_SIZES
    from wgsextract_cli.core.gene_map import GENE_MAP_URLS

    catalog = mirror_catalog()
    base = catalog.get(BOOTSTRAP_URL, {}).get("upstream_size_at_audit")
    if not isinstance(base, int) or base <= 0:
        return base
    cytobands = sum(CYTOBAND_SIZES.values())
    gene_maps = sum(
        int(catalog.get(url, {}).get("upstream_size_at_audit") or 0)
        for url in GENE_MAP_URLS.values()
    )
    return base + cytobands + gene_maps


def _bootstrap_status(
    reflib: str,
    *,
    packs: dict[str, dict[str, Any]] | None = None,
    updates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    installed = bootstrap_has_support_assets(reflib)
    version = bootstrap_installed_version(reflib) if installed else None
    bundled_bytes = _bootstrap_download_bytes()
    eligible_packs: dict[str, dict[str, Any]] = {}
    if packs and "bootstrap" in packs:
        remote_ver = packs["bootstrap"].get("version")
        parsed = parse_version(remote_ver) if isinstance(remote_ver, str) else None
        if parsed is not None and parsed[0] == BOOTSTRAP_MAJOR:
            eligible_packs = {"bootstrap": packs["bootstrap"]}
    info = data_pack_update(
        "bootstrap",
        version,
        bundled_version=BOOTSTRAP_VERSION,
        bundled_bytes=bundled_bytes,
        packs=eligible_packs,
    )
    if updates is not None and "bootstrap" in eligible_packs:
        updates["bootstrap"] = info
    available_version = str(info["availableVersion"] or BOOTSTRAP_VERSION)
    return {
        "installed": installed,
        "installedVersion": version,
        "availableVersion": available_version,
        "downloadBytes": info["downloadBytes"],
        "updateAvailable": version is not None
        and is_newer_version(version, available_version),
    }


def ref_status_values(status: dict[str, Any]) -> dict[str, str]:
    return {
        "library.geneMapInstalled": _json_bool(status["geneMap"]["installed"]),
        "library.dbsnpInstalled": _json_bool(
            any(entry["installed"] for entry in status["dbsnp"].values())
        ),
        "library.dbsnpHg19Installed": _json_bool(status["dbsnp"]["hg19"]["installed"]),
        "library.dbsnpHg38Installed": _json_bool(status["dbsnp"]["hg38"]["installed"]),
        "library.dbsnpT2tInstalled": _json_bool(status["dbsnp"]["t2t"]["installed"]),
        "library.isBootstrapped": _json_bool(status["bootstrap"]["installed"]),
        "library.annotationVcfInstalled": _json_bool(
            status["annotationVcf"]["installed"]
        ),
        "library.annotationVcfFile": status["annotationVcf"]["file"],
        "library.annotationVcfArgument": status["annotationVcf"]["argument"],
        "library.annotationVcfReady": _json_bool(status["annotationVcf"]["ready"]),
        "library.spliceaiInstalled": _json_bool(status["spliceai"]["installed"]),
        "library.spliceaiFile": status["spliceai"]["file"],
        "library.alphamissenseInstalled": _json_bool(
            status["alphamissense"]["installed"]
        ),
        "library.alphamissenseFile": status["alphamissense"]["file"],
        "library.pharmgkbInstalled": _json_bool(status["pharmgkb"]["installed"]),
        "library.pharmgkbFile": status["pharmgkb"]["file"],
        "library.aadrInstalled": _json_bool(status["aadr"]["installed"]),
        "library.somalierInstalled": _json_bool(status["somalier"]["installed"]),
        "library.ancestryInstalled": _json_bool(status["ancestry"]["installed"]),
        "library.ancestryRegionsInstalled": _json_bool(
            status["ancestry"]["regions"]["installed"]
        ),
        "library.yleafInstalled": _json_bool(status["yleaf"]["installed"]),
        "library.haplogrepInstalled": _json_bool(status["haplogrep"]["installed"]),
        "library.regulatoryInstalled": _json_bool(status["regulatory"]["installed"]),
        "library.gtexInstalled": _json_bool(status["gtex"]["installed"]),
        **{
            f"library.gnomadSv_{key}Installed": _json_bool(value)
            for key, value in status["gnomadSv"].items()
        },
        "library.ybrowseInstalled": _json_bool(status["ybrowse"]["installed"]),
        "library.ybrowseGrch37Installed": _json_bool(
            status["ybrowseGrch37"]["installed"]
        ),
        **{
            f"library.{key}Installed": _json_bool(
                any(entry["installed"] for entry in builds.values())
            )
            for key, builds in status["annotations"].items()
            if key not in ("spliceai", "alphamissense", "pharmgkb")
        },
        "library.acmgDataInstalled": _json_bool(status["acmgData"]["installed"]),
        "library.vepCacheInstalled": _json_bool(bool(status["vepCache"]["versions"])),
        "library.pharmcatInstalled": _json_bool(status["pharmcat"]["installed"]),
        "library.testGenomeInstalled": _json_bool(status["testGenome"]["installed"]),
        "library.testGenomeStatus": status["testGenome"]["status"],
        "library.testGenomePath": status["testGenome"]["path"],
    }


def print_ref_status(status: dict[str, Any]) -> None:
    library = status["referenceLibrary"]
    human_output(f"Reference library: {library['path']}")
    if not library["exists"]:
        human_output(
            "  (this folder does not exist; set reference_library or pass --ref)"
        )
    bootstrap_suffix = (
        f" (update available: v{status['bootstrap']['availableVersion']})"
        if status["bootstrap"].get("updateAvailable")
        else ""
    )
    human_output(
        f"Bootstrap assets: {_status_label(status['bootstrap']['installed'])}{bootstrap_suffix}"
    )
    gene_map_suffix = (
        " (update available)" if status["geneMap"].get("updateAvailable") else ""
    )
    human_output(
        f"Gene maps: {_status_label(status['geneMap']['installed'])}{gene_map_suffix}"
    )
    dbsnp_builds = [
        (display_build(b) or b)
        + (" (update available)" if entry["updateAvailable"] else "")
        for b, entry in status["dbsnp"].items()
        if entry["installed"]
    ]
    human_output(f"dbSNP common rsIDs: {', '.join(dbsnp_builds) or 'not installed'}")
    human_output(f"AADR panels (HO/1240K/2M): {_path_status(status['aadr'])}")
    human_output(f"somalier sites/1KG: {_path_status(status['somalier'])}")
    human_output(f"Ancestry reference: {_path_status(status['ancestry'])}")
    human_output(f"Ancestry regions: {_path_status(status['ancestry']['regions'])}")
    yleaf_suffix = (
        " (update available)" if status["yleaf"].get("updateAvailable") else ""
    )
    human_output(
        f"Yleaf Y-DNA tables: {', '.join(status['yleaf']['installedTrees']) or 'not installed'}{yleaf_suffix}"
    )
    haplogrep_suffix = (
        " (update available)" if status["haplogrep"].get("updateAvailable") else ""
    )
    human_output(
        f"Haplogrep mito trees: {', '.join(status['haplogrep']['installedTrees']) or 'not installed'}{haplogrep_suffix}"
    )
    human_output(f"mitoLEAF Table S4: {_path_status(status['mitoleaf'])}")
    sv_tables = [
        f"{k.rsplit('_', 1)[0]} ({display_build(k.rsplit('_', 1)[1]) or k.rsplit('_', 1)[1]})"
        if "_" in k
        else k
        for k, v in status["gnomadSv"].items()
        if v
    ]
    human_output(f"gnomAD SV tables: {', '.join(sv_tables) or 'not installed'}")
    human_output(f"SCREEN cCRE Registry v4: {_path_status(status['regulatory'])}")
    human_output(f"{gtex_data.LABEL}: {_path_status(status['gtex'])}")
    human_output(f"yBrowse GRCh38: {_path_status(status['ybrowse'])}")
    human_output(f"yBrowse GRCh37 (lifted): {_path_status(status['ybrowseGrch37'])}")
    human_output(f"Microarray targets: {_path_status(status['annotationVcf'])}")
    human_output(f"Test genome: {status['testGenome']['status']}")
    human_output()
    human_output(f"{'Annotation data':<16}{'GRCh37':<14}GRCh38")
    labels = {key: label for key, label, _exts, _builds in ANNOTATION_DATA}
    for key, builds in status["annotations"].items():
        cells = [
            _annotation_label(builds[build]) if build in builds else "-"
            for build in ("hg19", "hg38")
        ]
        human_output(f"  {labels[key]:<14}{cells[0]:<14}{cells[1]}")
    acmg = status["acmgData"]
    human_output(
        "ACMG data (health acmg): "
        + (
            f"installed for {_chromosome_span(acmg['chromosomes'])}"
            + (
                ", gnomAD and SpliceAI read per run"
                if acmg["siteData"] == "per-run"
                else ""
            )
            + f" ({acmg['folder']})"
            if acmg["installed"]
            else f"unusable: {acmg['problem']}"
            if acmg.get("problem")
            else "not installed ('wgsextract data get acmg-data')"
        )
    )
    if "repeatMasker" in acmg:
        human_output(
            "  RepeatMasker (BP3): "
            + ("built" if acmg["repeatMasker"] else "not built")
        )
        tracks = ", ".join(acmg["gnomadRegionTracks"]) or "none"
        flagged = _chromosome_span(acmg["gnomadRegionFlagChromosomes"])
        human_output(
            f"  gnomAD region tracks: {tracks}; flagged library coverage: {flagged}"
        )
    vep = status["vepCache"]
    versions = ", ".join(vep["versions"]) or "missing"
    human_output(
        f"\nVEP cache: {versions}" + (f" ({vep['path']})" if vep["versions"] else "")
    )
    pharmcat = status["pharmcat"]
    human_output(
        f"PharmCAT: {pharmcat['version']} ({pharmcat['path']})"
        if pharmcat["installed"]
        else "PharmCAT: missing"
    )
    human_output("\nGenomes:" if status["genomes"] else "\nGenomes: none")
    width = max((len(genome["name"]) for genome in status["genomes"]), default=0) + 2
    for genome in status["genomes"]:
        aligners = [
            name
            for name, key in (("bwa", "bwaIndex"), ("bwa-mem2", "bwaMem2Index"))
            if genome[key]
        ]
        if genome["bwaMem3Index"] and not genome["bwaMem2Index"]:
            aligners.append("bwa-mem3 and wgse-bwa-mem2 0.5.0+; bwa-mem2 needs .0123")
        aligners.extend(f"minimap2 {preset}" for preset in genome["minimap2Indexes"])
        ready = (
            f"aligner index ({', '.join(aligners)})"
            if aligners
            else "FASTA index"
            if genome["faiIndex"]
            else "not indexed"
        )
        human_output(f"  {genome['name']:<{width}}{ready}")


def _annotation_label(entry: dict[str, Any]) -> str:
    if entry["installed"]:
        return "update available" if entry.get("updateAvailable") else "installed"
    return "not indexed" if entry["file"] else "missing"


def _annotation_status(reflib: str) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        key: {
            build: _annotation_build_status(reflib, key, build, extensions)
            for build in builds
        }
        for key, _label, extensions, builds in ANNOTATION_DATA
    }


def _gnomad_release_status(reflib: str) -> dict[str, dict[str, dict[str, Any]]]:
    """gnomAD state per release: 2.1.1 VCFs, or the v4.1 table (hg38 only)."""
    return {
        release: {
            build: _annotation_build_status(reflib, "gnomad", build, extensions)
            for build in (("hg38",) if release == "4.1" else ("hg19", "hg38"))
        }
        for release, extensions in GNOMAD_RELEASE_EXTENSIONS.items()
    }


def _annotation_build_status(
    reflib: str, key: str, build: str, extensions: tuple[str, ...]
) -> dict[str, Any]:
    # downloads/ and ref/ as one place, ranked by extension, then the root.
    candidates = [
        *(
            str(Path(directory, f"{key}_{build}{extension}"))
            for extension in extensions
            for directory in download_dirs(reflib)
        ),
        *(str(Path(reflib, f"{key}_{build}{e}")) for e in extensions),
    ]
    path = first_existing_file(p for p in candidates if read_scope.may_follow(p))
    # bigWig files carry their own index; the rest need a tabix sidecar.
    indexed = bool(path) and (
        path.endswith(".bw")
        or any(
            read_scope.may_follow(path + index) and Path(path + index).is_file()
            for index in (".tbi", ".csi")
        )
    )
    return {"file": path, "installed": indexed}


def _acmg_status(reflib: str) -> dict[str, Any]:
    configured = settings.get("acmg_sa_dir")
    sa_dir = (
        expand_path(configured)
        if isinstance(configured, str) and configured
        else str(acmg_data.default_sa_dir(reflib))
    )
    try:
        return acmg_data.installed(sa_dir)
    except OnlineOnlyError:
        raise
    except (
        WGSExtractError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ) as e:
        # An unreadable or damaged acmg_data.json is a finding, not a crash.
        return {
            "installed": False,
            "folder": sa_dir,
            "gff3": "",
            "chromosomes": [],
            "releases": {},
            "problem": str(e),
        }


def _chromosome_span(chromosomes: list[str]) -> str:
    if chromosomes == list(acmg_data.CHROMOSOMES):
        return "all chromosomes"
    return ", ".join(chromosomes) or "no chromosome"


def _ybrowse_status(reflib: str, build: str = "hg38") -> dict[str, Any]:
    """The snapshot ``current.json`` points at, unverified (``data get ybrowse``
    and the commands that read it check its hashes)."""
    from wgsextract_cli.core.ybrowse import current_version

    root = Path(reflib, "ybrowse", build)
    version = current_version(root, guard_reads=True)
    if version and (root / version / "manifest.json").is_file():
        return {"installed": True, "file": str(root / version)}
    return {"installed": False, "file": ""}


def _vep_cache_status(cache: str | None, reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.vep_engines import configured_engine

    path = cache or str(Path(reflib, "vep"))
    # The cache of the engine `annotate vep`, `verify` and `delete` would use.
    engine = configured_engine([Path(path)], to_run=False)
    species = str(Path(engine.cache_root(Path(path)), "homo_sapiens"))
    states = {}
    if read_scope.may_follow(species) and Path(species).is_dir():
        for version in sorted(Path(species).iterdir()):
            if not read_scope.may_follow(version) or not version.is_dir():
                continue
            metadata = version / (
                "info.json" if engine.name == "vep-rs" else "info.txt"
            )
            ready = read_scope.may_follow(metadata) and metadata.is_file()
            states[version.name] = "installed" if ready else "unindexed"
    return {
        "path": path,
        "engine": engine.name,
        "versions": list(states),
        "states": states,
    }


def _pharmcat_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.pharmcat_resources import PIPELINE_FILES

    path = str(settings.get("pharmcat_directory") or str(Path(reflib, "pharmcat")))
    installed = all(Path(path, n).is_file() for n in PIPELINE_FILES)
    version = ""
    if installed:
        common = str(Path(path, "pcat", "common.py"))
        with contextlib.suppress(OSError):
            with open(common, encoding="utf-8") as f:
                match = re.search(r"PHARMCAT_VERSION = '([^']+)'", f.read())
            version = match.group(1) if match else ""
    return {"installed": installed, "path": path, "version": version or "installed"}


def _genome_status(reflib: str) -> list[dict[str, Any]]:
    genomes_dir = reference_genomes_dir(reflib)
    if not read_scope.may_follow(genomes_dir) or not Path(genomes_dir).is_dir():
        return []
    genomes = []
    for name in sorted(os.listdir(genomes_dir)):
        path = str(Path(genomes_dir, name))
        if (
            not is_fasta_path(name)
            or not read_scope.may_follow(path)
            or not Path(path).is_file()
        ):
            continue
        genomes.append(
            {
                "name": name,
                "path": path,
                "sizeBytes": genome_asset_bytes(Path(path)),
                "configured": is_configured_reference(
                    Path(path), settings.get("reference_fasta"), include_dictionary=True
                ),
                "indexing": any(
                    _index_build_active(lock) for lock in genome_index_locks(Path(path))
                ),
                "faiIndex": _local_index_file(path + ".fai"),
                "gziIndex": _local_index_file(path + ".gzi"),
                "dictionary": _local_index_file(reference_dict_path(path)),
                "bwaIndex": all(
                    _local_index_file(path + ext)
                    for ext in (".amb", ".ann", ".bwt", ".pac", ".sa")
                ),
                "bwaMem2Index": bwa_mem2.has_index(path),
                "minimap2Indexes": [
                    preset
                    for preset in MINIMAP2_INDEX_PRESETS
                    if all(
                        _local_index_file(f"{path}.{preset}.mmi{ext}")
                        for ext in ("", ".json")
                    )
                ],
                # bwa-mem2's index without its .0123 file, which bwa-mem3 and
                # wgse-bwa-mem2 0.5.0 and later map with.
                "bwaMem3Index": bwa_mem2.has_bwa_mem3_index(path),
            }
        )
    return genomes


def _local_index_file(path: str) -> bool:
    return read_scope.may_follow(path) and Path(path).is_file()


def _index_build_active(lock: Path) -> bool:
    # A status snapshot can race with the builder releasing its lock.
    try:
        return read_scope.may_follow(lock) and held(str(lock))
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _ploidy_status(reflib: str) -> dict[str, Any]:
    files = {
        "hg19": first_installed_ploidy_file(
            [
                str(Path(reflib, "ploidy_hg19.txt")),
                *(str(Path(d, "ploidy_hg19.txt")) for d in download_dirs(reflib)),
                str(Path(reflib, "microarray", "ploidy_hg19.txt")),
            ]
        ),
        "hg38": first_installed_ploidy_file(
            [
                str(Path(reflib, "ploidy_hg38.txt")),
                *(str(Path(d, "ploidy_hg38.txt")) for d in download_dirs(reflib)),
                str(Path(reflib, "microarray", "ploidy_hg38.txt")),
            ]
        ),
    }
    return {
        "installed": all(files.values()),
        "files": files,
    }


def _mappability_map_status(reflib: str) -> dict[str, Any]:
    from wgsextract_cli.core.constants import MAPPABILITY_MAP_FILES

    maps_dir = str(Path(reflib, "maps"))
    files = {
        file_name: str(Path(maps_dir, file_name)) for file_name in MAPPABILITY_MAP_FILES
    }
    return {
        "installed": all(Path(path).is_file() for path in files.values()),
        "files": files,
    }


def _path_status(status: dict[str, Any]) -> str:
    if status["installed"]:
        suffix = " (update available)" if status.get("updateAvailable") else ""
        return f"installed ({status['file']}){suffix}"
    return "missing"


def _status_label(installed: bool) -> str:
    return "installed" if installed else "missing"


def _json_bool(value: bool) -> str:
    return "true" if value else "false"
