"""Offline plans for scoped public reference-resource installers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs._examples_catalog import _select_examples
from wgsextract_cli.core.config import mygenomes_library
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.ref_library.layout import download_path, downloads_dir
from wgsextract_cli.core.resource_mirrors import resources

from .catalog_sizes import MAX_SAFE_INT, transfer_bytes

if TYPE_CHECKING:
    from wgsextract_cli.api._ref_resources import (
        RefAlphamissenseParams,
        RefCaddParams,
        RefClinvarParams,
        RefDbsnpParams,
        RefGerpParams,
        RefGnomadParams,
        RefGtexParams,
        RefPharmgkbParams,
        RefPhylopParams,
        RefRevelParams,
        RefSpliceaiParams,
    )
    from wgsextract_cli.api._ref_ybrowse import RefYbrowseParams
    from wgsextract_cli.api._specs.library import LibraryExamplesParams
    from wgsextract_cli.api._specs.ref import (
        RefAadrParams,
        RefAncestryParams,
        RefBootstrapParams,
        RefCytobandsParams,
        RefGeneMapParams,
        RefHaplogrepParams,
        RefRegulatoryParams,
        RefYleafParams,
    )
    from wgsextract_cli.api._specs.vep import VepDownloadParams


def _mygenomes_library_for(library: Path | None) -> Path:
    return Path(absolute_path(str(library or mygenomes_library())))


RESOURCE_INSTALLS = {
    "bootstrap": ("ref/bootstrap", {}, set()),
    "gene-map": ("ref/gene-map", {}, {"ref"}),
    "dbsnp": ("ref/dbsnp", {}, {"build", "ref"}),
    "cytobands": ("ref/cytobands", {"download": True}, {"build", "ref"}),
    # Reference bootstrap v1 ships the targets; installing them updates it (#2609).
    "microarray-targets": ("ref/bootstrap", {}, {"ref"}),
    "aadr": ("ref/aadr", {}, {"ref"}),
    "ancestry": ("ref/ancestry", {}, set()),
    "ybrowse": ("ref/ybrowse", {}, {"ref"}),
    "test-genome": (
        "library/examples",
        {"test_genome": True, "install": True},
        set(),
    ),
    "clinvar": ("ref/clinvar", {}, {"ref"}),
    "revel": ("ref/revel", {}, {"ref"}),
    "gnomad": ("ref/gnomad", {"download": True}, {"release", "ref"}),
    "cadd": ("ref/cadd", {}, {"build", "ref"}),
    "gerp": ("ref/gerp", {}, {"build", "ref"}),
    "phylop": ("ref/phylop", {}, {"build", "ref"}),
    "spliceai": ("ref/spliceai", {}, {"ref"}),
    "alphamissense": ("ref/alphamissense", {}, {"ref"}),
    "pharmgkb": ("ref/pharmgkb", {}, {"ref"}),
    "gtex": ("ref/gtex", {"download": True}, {"pairs", "ref"}),
    "regulatory": ("ref/regulatory", {"download": True}, {"ref"}),
    "vep": (
        "vep/download",
        {},
        {"species", "assembly", "vep_version", "mirror", "engine", "variations"},
    ),
}


def resource_download_files(params: Params) -> list[tuple[str, Path]]:
    cmd = params.COMMAND
    if cmd == "library examples":
        ex_params = cast("LibraryExamplesParams", params)
        if ex_params.test_genome and ex_params.install:
            from wgsextract_cli.core import mini_genome

            root = _mygenomes_library_for(ex_params.mygenomes_library)
            return [
                (mini_genome.URL, mini_genome.archive(root)),
                (mini_genome.URL, mini_genome.folder(root) / "genome-config.toml"),
            ]
    if cmd == "ref gene-map":
        gm_params = cast("RefGeneMapParams", params)
        if not gm_params.delete:
            from wgsextract_cli.core.gene_map import GENE_MAP_URLS

            return [
                (url, download_path(gm_params.library(), f"genes_{build}.tsv"))
                for build, url in GENE_MAP_URLS.items()
            ]
    if cmd == "ref dbsnp":
        dbsnp_params = cast("RefDbsnpParams", params)
        if not dbsnp_params.delete:
            from wgsextract_cli.core.dbsnp import DBSNP_SOURCES, dbsnp_vcf_path

            files = []
            for build in (dbsnp_params.build,) if dbsnp_params.build else DBSNP_SOURCES:
                source, _ = DBSNP_SOURCES[build]
                destination = dbsnp_vcf_path(dbsnp_params.library(), build)
                files.extend(
                    [
                        (source, destination),
                        (f"{source}.tbi", Path(f"{destination}.tbi")),
                    ]
                )
            return files
    if cmd == "ref cytobands":
        cyto_params = cast("RefCytobandsParams", params)
        if cyto_params.download:
            from wgsextract_cli.core.cytobands import CYTOBAND_SOURCES, cytoband_path

            return [
                (
                    CYTOBAND_SOURCES[cyto_params.build][0],
                    cytoband_path(cyto_params.library(), cyto_params.build),
                )
            ]
    if cmd == "ref aadr":
        aadr_params = cast("RefAadrParams", params)
        if not aadr_params.delete:
            from wgsextract_cli.core.aadr_resources import (
                AADR_ARCHIVE_URL,
                aadr_archive_path,
            )

            # The GRCh37_to_GRCh38 chain ships with the bootstrap.
            return [(AADR_ARCHIVE_URL, aadr_archive_path(str(aadr_params.library())))]
    if cmd == "ref bootstrap":
        boot_params = cast("RefBootstrapParams", params)
        from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME, BOOTSTRAP_URL

        root = boot_params.library()
        return [(BOOTSTRAP_URL, root / BOOTSTRAP_FILENAME)]
    if cmd == "ref ancestry":
        anc_params = cast("RefAncestryParams", params)
        if not anc_params.delete:
            from wgsextract_cli.core import ancestry_reference

            library = str(anc_params.library())
            return [
                (ancestry_reference.URL, ancestry_reference.path(library)),
                (
                    ancestry_reference.REGIONS_URL,
                    ancestry_reference.regions_path(library),
                ),
                (
                    ancestry_reference.PAINTING_URL,
                    ancestry_reference.painting_path(library),
                ),
            ]
    if cmd == "ref ybrowse":
        yb_params = cast("RefYbrowseParams", params)
        if not (yb_params.delete or yb_params.snapshot or yb_params.grch37):
            from wgsextract_cli.core.ybrowse import SOURCE_URL

            return [
                (
                    SOURCE_URL,
                    yb_params.library() / "ybrowse" / "hg38" / Path(SOURCE_URL).name,
                )
            ]
    if cmd == "ref yleaf":
        yl_params = cast("RefYleafParams", params)
        if not yl_params.delete:
            return [
                (asset.url, asset.archive) for asset in _ref_yleaf_assets(yl_params)
            ]
    if cmd == "ref haplogrep":
        hg_params = cast("RefHaplogrepParams", params)
        if not hg_params.delete:
            from wgsextract_cli.core import haplogrep_trees

            mt_library = hg_params.library()
            return [
                (
                    haplogrep_trees.MANIFEST["trees"][tree_id]["url"],
                    haplogrep_trees.tree_archive_path(
                        haplogrep_trees.tree_location(tree_id, mt_library)
                    ),
                )
                for tree_id in haplogrep_trees.TREE_IDS
            ]
    if cmd == "vep download":
        return _vep_files(cast("VepDownloadParams", params))
    return _annotation_download_files(params)


def _annotation_download_files(params: Params) -> list[tuple[str, Path]]:
    if getattr(params, "delete", False):
        return []
    cmd = params.COMMAND
    if cmd == "ref clinvar":
        clin_params = cast("RefClinvarParams", params)
        from wgsextract_cli.core.annotation_resources import CLINVAR_URLS

        return [
            (url, download_path(clin_params.library(), f"clinvar_{build}.vcf.gz"))
            for build, url in CLINVAR_URLS.items()
        ]
    if cmd == "ref revel":
        rev_params = cast("RefRevelParams", params)
        from wgsextract_cli.core.annotation_resources import REVEL_URLS

        return [
            (url, download_path(rev_params.library(), f"revel_{build}.tsv.gz"))
            for build, url in REVEL_URLS.items()
        ]
    if cmd == "ref gnomad":
        gn_params = cast("RefGnomadParams", params)
        if gn_params.download:
            if gn_params.release == "4.1":
                from wgsextract_cli.core.gnomad_af import (
                    GNOMAD_V4_CONTIGS,
                    GNOMAD_V4_URL,
                    gnomad_v4_parts_dir,
                )

                parts = gnomad_v4_parts_dir(gn_params.library())
                return [
                    (GNOMAD_V4_URL.format(contig=contig), parts / f"{contig}.tsv.gz")
                    for contig in GNOMAD_V4_CONTIGS
                ]
            from wgsextract_cli.core.annotation_resources import GNOMAD_URLS

            return [
                (url, download_path(gn_params.library(), f"gnomad_{build}.vcf.bgz"))
                for build, url in GNOMAD_URLS.items()
            ]
    if cmd == "ref cadd":
        cadd_params = cast("RefCaddParams", params)
        from wgsextract_cli.core.annotation_resources import (
            CADD_BASE_URL,
            CADD_FILES,
            CADD_SNV_FILE,
        )

        remote_dir, indel_name = CADD_FILES[cadd_params.build]
        files: list[tuple[str, Path]] = []
        for remote_name, local_name in (
            (indel_name, f"cadd_indel_{cadd_params.build}.tsv.gz"),
            (CADD_SNV_FILE, f"cadd_{cadd_params.build}.tsv.gz"),
        ):
            url = f"{CADD_BASE_URL}/{remote_dir}/{remote_name}"
            dest = download_path(cadd_params.library(), local_name)
            files.extend([(url, dest), (f"{url}.tbi", Path(f"{dest}.tbi"))])
        return files
    if cmd == "ref gerp":
        gerp_params = cast("RefGerpParams", params)
        from wgsextract_cli.core.bigwig_resources import GERP_URLS

        return [
            (
                GERP_URLS[gerp_params.build],
                download_path(gerp_params.library(), f"gerp_{gerp_params.build}.bw"),
            )
        ]
    if cmd == "ref phylop":
        phy_params = cast("RefPhylopParams", params)
        from wgsextract_cli.core.bigwig_resources import PHYLOP_URLS

        return [
            (
                PHYLOP_URLS[phy_params.build],
                download_path(phy_params.library(), f"phylop_{phy_params.build}.bw"),
            )
        ]
    if cmd == "ref spliceai":
        sp_params = cast("RefSpliceaiParams", params)
        from wgsextract_cli.core.annotation_resources import SPLICEAI_URLS

        spliceai_url = SPLICEAI_URLS["hg38"]
        if spliceai_url is None:
            return []
        dest = download_path(sp_params.library(), "spliceai_hg38.vcf.gz")
        return [(spliceai_url, dest), (f"{spliceai_url}.tbi", Path(f"{dest}.tbi"))]
    if cmd == "ref alphamissense":
        am_params = cast("RefAlphamissenseParams", params)
        from wgsextract_cli.core.annotation_resources import ALPHAMISSENSE_URLS

        return [
            (url, download_path(am_params.library(), f"alphamissense_{build}.tsv.gz"))
            for build, url in ALPHAMISSENSE_URLS.items()
        ]
    if cmd == "ref pharmgkb":
        pgkb_params = cast("RefPharmgkbParams", params)
        from wgsextract_cli.core.pharmgkb import (
            CLINICAL_URL,
            VARIANTS_URL,
            source_manifest_keys,
        )

        keys = source_manifest_keys(downloads_dir(pgkb_params.library()))
        return [(CLINICAL_URL, keys["clinical"]), (VARIANTS_URL, keys["variants"])]
    if cmd == "ref gtex":
        gtex_params = cast("RefGtexParams", params)
        if gtex_params.download:
            from wgsextract_cli.core import gtex_data
            from wgsextract_cli.core.resource_releases import pinned_resource

            release = pinned_resource(
                gtex_data.resource(gtex_params.pairs), gtex_data.BUILD
            )
            return [
                (
                    release["upstream_url"],
                    gtex_data.path(str(gtex_params.library()), gtex_params.pairs),
                )
            ]
    if cmd == "ref regulatory":
        reg_params = cast("RefRegulatoryParams", params)
        if reg_params.download and not reg_params.bed:
            from wgsextract_cli.core import regulatory_data

            return [
                (regulatory_data.URL, regulatory_data.path(str(reg_params.library())))
            ]
    return []


def resource_licences(params: Params, files: list[tuple[str, Path]]) -> list[str]:
    """Offline licence/terms notices for a public resource transfer."""
    found: list[str] = []
    catalog = resources()
    for source, _ in files:
        entry = catalog.get(source)
        if entry and isinstance(licence := entry.get("licence"), str) and licence:
            found.append(licence)
    cmd = params.COMMAND
    if cmd == "ref spliceai":
        from wgsextract_cli.core.annotation_resources import SPLICEAI_TERMS

        found.append(SPLICEAI_TERMS)
    elif cmd == "ref pharmgkb":
        from wgsextract_cli.core.pharmgkb import LICENSE

        found.append(LICENSE)
    elif cmd == "ref regulatory":
        from wgsextract_cli.core.regulatory_data import TERMS

        found.append(f"ENCODE data use policy ({TERMS})")
    elif cmd == "ref yleaf":
        found.extend(
            licence
            for asset in _ref_yleaf_assets(cast("RefYleafParams", params))
            for licence in asset.licenses
        )
    elif cmd == "ref haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        for tree_id in haplogrep_trees.TREE_IDS:
            licence = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("license")
            found.append(str(licence) if licence else "licence: see source")
    return list(dict.fromkeys(found))


def _ref_yleaf_assets(params: RefYleafParams) -> list[Any]:
    from wgsextract_cli.ydna.yleaf_native import trees

    library = params.library()
    builds = (params.build,) if params.build else trees.BUILDS
    seen: dict[str, trees.TreeDownloadAsset] = {}
    for tree_id in trees.TREE_IDS:
        for build in builds:
            for asset in trees.tree_download_assets(
                tree_id, build, library, use_panel=True
            ):
                seen.setdefault(asset.url, asset)
    return list(seen.values())


def _vep_files(params: VepDownloadParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core.vep_engines import VEP_MIRRORS, require_assembly
    from wgsextract_cli.core.vep_rs_sources import staging_dir_for, vep_rs_sources

    engine = params.resolved_engine()
    require_assembly(engine, params.assembly)
    mirror = VEP_MIRRORS[params.mirror]
    if engine.name == "vep-rs":
        _, sources = vep_rs_sources(
            mirror,
            species=params.species,
            vep_version=params.vep_version,
            assembly=params.assembly,
            variations=params.variations,
            work=staging_dir_for(params.species, params.version_dir()),
        )
        return [(source.url, source.dest) for source in sources]
    filename = f"{params.species}_vep_{params.vep_version}_{params.assembly}.tar.gz"
    return [
        (
            f"{mirror}/release-{params.vep_version}/variation/indexed_vep_cache/{filename}",
            params.cache_root() / filename,
        )
    ]


def resource_extra_folders(params: Params) -> list[Path]:
    """Output folders written by an installer outside direct download targets."""
    if params.COMMAND == "ref gnomad":
        gn_params = cast("RefGnomadParams", params)
        if gn_params.download and gn_params.release == "4.1":
            from wgsextract_cli.core.gnomad_af import gnomad_v4_table_path

            return [gnomad_v4_table_path(gn_params.library()).parent]
    return []


def resource_transfer_size(params: Params, files: list[tuple[str, Path]]) -> int | None:
    cmd = params.COMMAND
    if cmd == "library examples":
        ex_params = cast("LibraryExamplesParams", params)
        if ex_params.test_genome:
            from wgsextract_cli.core import mini_genome

            return mini_genome.SIZE
        if ex_params.download:
            by_example: dict[str, dict[Path, set[str]]] = {}
            for source, target in files:
                by_example.setdefault(target.parent.name, {}).setdefault(
                    target, set()
                ).add(source)
            selected = _select_examples(
                ex_params.example_ids, ex_params.all, ex_params.tag
            )
            if not selected:
                return None
            total = 0
            for example in selected:
                targets = by_example.get(example.example_id, {})
                pending = [
                    urls
                    for target, urls in targets.items()
                    if ex_params.force or not target.is_file()
                ]
                if not pending:
                    continue
                per_file = [transfer_bytes(urls, {}) for urls in pending]
                if all(size is not None for size in per_file):
                    total += sum(size for size in per_file if size is not None)
                    continue
                match = re.search(r"~([\d.]+) GB", example.size)
                if match is None:
                    return None
                total += round(float(match[1]) * 10**9)
            return total if total <= MAX_SAFE_INT else None
        return None
    if cmd == "ref bootstrap":
        from wgsextract_cli.core.constants import BOOTSTRAP_URL

        return transfer_bytes({BOOTSTRAP_URL}, {})
    if cmd == "ref ancestry":
        from wgsextract_cli.core import ancestry_reference

        return (
            sum(
                transfer_bytes({source}, {})
                or ancestry_reference.APPROX_DOWNLOAD_SIZES[source]
                for source, _ in files
            )
            or None
        )
    if cmd == "ref regulatory":
        from wgsextract_cli.core import regulatory_data

        return regulatory_data.SIZE
    if cmd == "ref yleaf":
        assets = _ref_yleaf_assets(cast("RefYleafParams", params))
        if not assets or any(
            type(asset.size) is not int or asset.size <= 0 for asset in assets
        ):
            return None
        return sum(asset.size for asset in assets if asset.size is not None) or None
    if cmd == "ref haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        total_mt = 0
        for tree_id in haplogrep_trees.TREE_IDS:
            size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
            if type(size) is not int or size <= 0:
                return None
            total_mt += size
        return total_mt or None
    # Count candidate mirrors for the same local download only once.
    candidates: dict[Path, set[str]] = {}
    for source, target in files:
        candidates.setdefault(target, set()).add(source)
    total = 0
    for urls in candidates.values():
        size = transfer_bytes(urls, {})
        if size is None:
            return None
        total += size
    return total if 0 < total <= MAX_SAFE_INT else None
