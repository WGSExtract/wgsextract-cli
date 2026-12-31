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
    from wgsextract_cli.api._specs.data import DataGetParams
    from wgsextract_cli.api._specs.library import LibraryExamplesGetParams


def _mygenomes_library_for(library: Path | None) -> Path:
    return Path(absolute_path(str(library or mygenomes_library())))


RESOURCE_INSTALLS: dict[str, tuple[str, dict[str, Any], set[str]]] = {
    "bootstrap": ("data/get", {"dataset": "bootstrap"}, set()),
    "gene-map": ("data/get", {"dataset": "gene-map"}, {"ref"}),
    "dbsnp": ("data/get", {"dataset": "dbsnp"}, {"build", "ref"}),
    "cytobands": ("data/get", {"dataset": "cytobands"}, {"build", "ref"}),
    # Reference bootstrap v1 ships the targets; installing them updates it (#2609).
    "microarray-targets": ("data/get", {"dataset": "bootstrap"}, {"ref"}),
    "aadr": ("data/get", {"dataset": "aadr"}, {"ref"}),
    "ancestry": ("data/get", {"dataset": "ancestry"}, set()),
    "pgs": ("data/get", {"dataset": "pgs"}, {"ref"}),
    "ybrowse": ("data/get", {"dataset": "ybrowse"}, {"ref"}),
    "test-genome": ("library/examples/get", {"test_genome": True}, set()),
    "clinvar": ("data/get", {"dataset": "clinvar"}, {"ref"}),
    "revel": ("data/get", {"dataset": "revel"}, {"ref"}),
    "gnomad": ("data/get", {"dataset": "gnomad"}, {"release", "ref"}),
    "cadd": ("data/get", {"dataset": "cadd"}, {"build", "ref"}),
    "gerp": ("data/get", {"dataset": "gerp"}, {"build", "ref"}),
    "phylop": ("data/get", {"dataset": "phylop"}, {"build", "ref"}),
    "spliceai": ("data/get", {"dataset": "spliceai"}, {"ref"}),
    "alphamissense": ("data/get", {"dataset": "alphamissense"}, {"ref"}),
    "pharmgkb": ("data/get", {"dataset": "pharmgkb"}, {"ref"}),
    "gtex": ("data/get", {"dataset": "gtex"}, {"pairs", "ref"}),
    "regulatory": ("data/get", {"dataset": "regulatory"}, {"ref"}),
    "vep": (
        "data/get",
        {"dataset": "vep"},
        {"species", "assembly", "vep_version", "mirror", "engine", "variations"},
    ),
}


def resource_download_files(params: Params) -> list[tuple[str, Path]]:
    cmd = params.COMMAND
    if cmd == "library examples get":
        ex_params = cast("LibraryExamplesGetParams", params)
        if ex_params.test_genome:
            from wgsextract_cli.core import mini_genome

            root = _mygenomes_library_for(ex_params.mygenomes_library)
            return [
                (mini_genome.URL, mini_genome.archive(root)),
                (mini_genome.URL, mini_genome.folder(root) / "genome-config.toml"),
            ]
        return []
    if cmd != "data get":
        return []
    get_params = cast("DataGetParams", params)
    ds = get_params.dataset
    if ds == "gene-map":
        from wgsextract_cli.core.gene_map import GENE_MAP_URLS

        return [
            (url, download_path(get_params.library(), f"genes_{build}.tsv"))
            for build, url in GENE_MAP_URLS.items()
        ]
    if ds == "dbsnp":
        from wgsextract_cli.core.dbsnp import (
            DBSNP_BUILDS,
            DBSNP_SOURCES,
            dbsnp_sqlite_path,
            dbsnp_sqlite_pin,
            dbsnp_vcf_path,
        )

        dbsnp_library = get_params.library()
        files = []
        for build in (get_params.build,) if get_params.build else DBSNP_BUILDS:
            source, _ = DBSNP_SOURCES[build]
            destination = dbsnp_vcf_path(dbsnp_library, build)
            files.extend(
                [
                    (source, destination),
                    (f"{source}.tbi", Path(f"{destination}.tbi")),
                ]
            )
            sqlite_pin = dbsnp_sqlite_pin(build, reflib=dbsnp_library)
            if sqlite_pin is not None:
                files.append((sqlite_pin.url, dbsnp_sqlite_path(dbsnp_library, build)))
        return files
    if ds == "cytobands":
        from wgsextract_cli.core.cytobands import CYTOBAND_SOURCES, cytoband_path

        build = get_params.effective_build("hg38")
        return [
            (
                CYTOBAND_SOURCES[build][0],
                cytoband_path(get_params.library(), build),
            )
        ]
    if ds == "aadr":
        from wgsextract_cli.core.aadr_resources import (
            AADR_ARCHIVE_URL,
            aadr_archive_path,
        )

        # The GRCh37_to_GRCh38 chain ships with the bootstrap.
        return [(AADR_ARCHIVE_URL, aadr_archive_path(str(get_params.library())))]
    if ds == "bootstrap":
        from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
        from wgsextract_cli.core.ref_library.processing import (
            effective_bootstrap_release,
        )

        root = get_params.library()
        _, bootstrap_url, _, _ = effective_bootstrap_release(root)
        return [(bootstrap_url, root / BOOTSTRAP_FILENAME)]
    if ds == "ancestry":
        from wgsextract_cli.core import ancestry_reference

        library = str(get_params.library())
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
    if ds == "pgs":
        from wgsextract_cli.core import pgs, pgs_reference

        library = str(get_params.library())
        catalog = pgs_reference.catalog_folder(library)
        pgs_files: list[tuple[str, Path]] = [
            (pgs_reference.URL, pgs_reference.path(library)),
        ]
        for pgs_id in dict.fromkeys(pgs.CURATED.values()):
            pgs_files.append(
                (
                    f"{pgs.CATALOG_ORIGIN}/rest/score/{pgs_id}/",
                    catalog / f"{pgs_id}.json",
                )
            )
            pgs_files.append(
                (
                    f"{pgs.WEIGHTS_ROOT}/{pgs_id}/",
                    catalog / f"{pgs_id}_{pgs_reference.BUILD}.txt.gz",
                )
            )
        return pgs_files
    if ds == "ybrowse":
        if not (get_params.snapshot or get_params.grch37):
            from wgsextract_cli.core.ybrowse import SOURCE_URL

            return [
                (
                    SOURCE_URL,
                    get_params.library() / "ybrowse" / "hg38" / Path(SOURCE_URL).name,
                )
            ]
        return []
    if ds == "yleaf":
        return [(asset.url, asset.archive) for asset in _yleaf_assets(get_params)]
    if ds == "haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        mt_library = get_params.library()
        return [
            (
                haplogrep_trees.MANIFEST["trees"][tree_id]["url"],
                haplogrep_trees.tree_archive_path(
                    haplogrep_trees.tree_location(tree_id, mt_library)
                ),
            )
            for tree_id in haplogrep_trees.TREE_IDS
        ]
    if ds == "vep":
        return _vep_files(get_params)
    return _annotation_download_files(get_params)


def _annotation_download_files(params: DataGetParams) -> list[tuple[str, Path]]:
    ds = params.dataset
    if ds == "clinvar":
        from wgsextract_cli.core.annotation_resources import CLINVAR_URLS

        return [
            (url, download_path(params.library(), f"clinvar_{build}.vcf.gz"))
            for build, url in CLINVAR_URLS.items()
        ]
    if ds == "revel":
        from wgsextract_cli.core.annotation_resources import REVEL_URLS

        return [
            (url, download_path(params.library(), f"revel_{build}.tsv.gz"))
            for build, url in REVEL_URLS.items()
        ]
    if ds == "gnomad":
        if params.effective_release() == "4.1":
            from wgsextract_cli.core.gnomad_af import (
                GNOMAD_V4_CONTIGS,
                GNOMAD_V4_URL,
                gnomad_v4_parts_dir,
            )

            parts = gnomad_v4_parts_dir(params.library())
            return [
                (GNOMAD_V4_URL.format(contig=contig), parts / f"{contig}.tsv.gz")
                for contig in GNOMAD_V4_CONTIGS
            ]
        from wgsextract_cli.core.annotation_resources import GNOMAD_URLS

        return [
            (url, download_path(params.library(), f"gnomad_{build}.vcf.bgz"))
            for build, url in GNOMAD_URLS.items()
        ]
    if ds == "cadd":
        from wgsextract_cli.core.annotation_resources import (
            CADD_BASE_URL,
            CADD_FILES,
            CADD_SNV_FILE,
        )

        build = params.effective_build("hg38")
        remote_dir, indel_name = CADD_FILES[build]
        files: list[tuple[str, Path]] = []
        for remote_name, local_name in (
            (indel_name, f"cadd_indel_{build}.tsv.gz"),
            (CADD_SNV_FILE, f"cadd_{build}.tsv.gz"),
        ):
            url = f"{CADD_BASE_URL}/{remote_dir}/{remote_name}"
            dest = download_path(params.library(), local_name)
            files.extend([(url, dest), (f"{url}.tbi", Path(f"{dest}.tbi"))])
        return files
    if ds == "gerp":
        from wgsextract_cli.core.bigwig_resources import GERP_URLS

        build = params.effective_build("hg38")
        return [
            (
                GERP_URLS[build],
                download_path(params.library(), f"gerp_{build}.bw"),
            )
        ]
    if ds == "phylop":
        from wgsextract_cli.core.bigwig_resources import PHYLOP_URLS

        build = params.effective_build("hg38")
        return [
            (
                PHYLOP_URLS[build],
                download_path(params.library(), f"phylop_{build}.bw"),
            )
        ]
    if ds == "spliceai":
        from wgsextract_cli.core.annotation_resources import SPLICEAI_URLS

        spliceai_url = SPLICEAI_URLS["hg38"]
        if spliceai_url is None:
            return []
        dest = download_path(params.library(), "spliceai_hg38.vcf.gz")
        return [(spliceai_url, dest), (f"{spliceai_url}.tbi", Path(f"{dest}.tbi"))]
    if ds == "alphamissense":
        from wgsextract_cli.core.annotation_resources import ALPHAMISSENSE_URLS

        return [
            (url, download_path(params.library(), f"alphamissense_{build}.tsv.gz"))
            for build, url in ALPHAMISSENSE_URLS.items()
        ]
    if ds == "pharmgkb":
        from wgsextract_cli.core.pharmgkb import (
            CLINICAL_URL,
            VARIANTS_URL,
            source_manifest_keys,
        )

        keys = source_manifest_keys(downloads_dir(params.library()))
        return [(CLINICAL_URL, keys["clinical"]), (VARIANTS_URL, keys["variants"])]
    if ds == "gtex":
        from wgsextract_cli.core import gtex_data
        from wgsextract_cli.core.resource_releases import pinned_resource

        release = pinned_resource(gtex_data.resource(params.pairs), gtex_data.BUILD)
        return [
            (
                release["upstream_url"],
                gtex_data.path(str(params.library()), params.pairs),
            )
        ]
    if ds == "regulatory":
        if not params.bed:
            from wgsextract_cli.core import regulatory_data

            return [(regulatory_data.URL, regulatory_data.path(str(params.library())))]
    return []


def resource_licences(params: Params, files: list[tuple[str, Path]]) -> list[str]:
    """Offline licence/terms notices for a public resource transfer."""
    found: list[str] = []
    catalog = resources()
    for source, _ in files:
        entry = catalog.get(source)
        if entry and isinstance(licence := entry.get("licence"), str) and licence:
            found.append(licence)
    if params.COMMAND != "data get":
        return list(dict.fromkeys(found))
    get_params = cast("DataGetParams", params)
    ds = get_params.dataset
    if ds == "spliceai":
        from wgsextract_cli.core.annotation_resources import SPLICEAI_TERMS

        found.append(SPLICEAI_TERMS)
    elif ds == "pharmgkb":
        from wgsextract_cli.core.pharmgkb import LICENSE

        found.append(LICENSE)
    elif ds == "regulatory":
        from wgsextract_cli.core.regulatory_data import TERMS

        found.append(f"ENCODE data use policy ({TERMS})")
    elif ds == "yleaf":
        found.extend(
            licence for asset in _yleaf_assets(get_params) for licence in asset.licenses
        )
    elif ds == "haplogrep":
        from wgsextract_cli.core import haplogrep_trees

        for tree_id in haplogrep_trees.TREE_IDS:
            licence = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("license")
            found.append(str(licence) if licence else "licence: see source")
    return list(dict.fromkeys(found))


def _yleaf_assets(params: DataGetParams) -> list[Any]:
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


def _vep_files(params: DataGetParams) -> list[tuple[str, Path]]:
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
    if params.COMMAND == "data get":
        get_params = cast("DataGetParams", params)
        if get_params.dataset == "gnomad" and get_params.effective_release() == "4.1":
            from wgsextract_cli.core.gnomad_af import gnomad_v4_table_path

            return [gnomad_v4_table_path(get_params.library()).parent]
    return []


def resource_transfer_size(params: Params, files: list[tuple[str, Path]]) -> int | None:
    cmd = params.COMMAND
    if cmd == "library examples get":
        ex_params = cast("LibraryExamplesGetParams", params)
        if ex_params.test_genome:
            from wgsextract_cli.core import mini_genome

            return mini_genome.SIZE
        by_example: dict[str, dict[Path, set[str]]] = {}
        for source, target in files:
            by_example.setdefault(target.parent.name, {}).setdefault(target, set()).add(
                source
            )
        selected = _select_examples(ex_params.example_ids, ex_params.all, ex_params.tag)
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
    if cmd == "data get":
        get_params = cast("DataGetParams", params)
        ds = get_params.dataset
        if ds == "bootstrap":
            from wgsextract_cli.core.ref_library.processing import (
                effective_bootstrap_release,
            )

            _, bootstrap_url, _, remote_size = effective_bootstrap_release(
                get_params.library()
            )
            return transfer_bytes({bootstrap_url}, {}) or remote_size
        if ds == "ancestry":
            from wgsextract_cli.core import ancestry_reference

            return (
                sum(
                    transfer_bytes({source}, {})
                    or ancestry_reference.APPROX_DOWNLOAD_SIZES[source]
                    for source, _ in files
                )
                or None
            )
        if ds == "regulatory":
            from wgsextract_cli.core import regulatory_data

            return regulatory_data.SIZE
        if ds == "yleaf":
            assets = _yleaf_assets(get_params)
            if not assets or any(
                type(asset.size) is not int or asset.size <= 0 for asset in assets
            ):
                return None
            return sum(asset.size for asset in assets if asset.size is not None) or None
        if ds == "haplogrep":
            from wgsextract_cli.core import haplogrep_trees

            total_mt = 0
            for tree_id in haplogrep_trees.TREE_IDS:
                size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
                if type(size) is not int or size <= 0:
                    return None
                total_mt += size
            return total_mt or None
        if ds == "dbsnp":
            from wgsextract_cli.core.dbsnp_paths import DBSNP_BUILDS, dbsnp_sqlite_pin

            library = get_params.library()
            extra_sizes: dict[str, int] = {}
            for build in (get_params.build,) if get_params.build else DBSNP_BUILDS:
                pin = dbsnp_sqlite_pin(build, reflib=library)
                if pin is not None and pin.size is not None:
                    extra_sizes[pin.url] = pin.size
            candidates_dbsnp: dict[Path, set[str]] = {}
            for source, target in files:
                candidates_dbsnp.setdefault(target, set()).add(source)
            total_dbsnp = 0
            for urls in candidates_dbsnp.values():
                size = transfer_bytes(urls, extra_sizes)
                if size is None:
                    return None
                total_dbsnp += size
            return total_dbsnp if 0 < total_dbsnp <= MAX_SAFE_INT else None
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
