"""Offline plans for scoped public reference-resource installers."""

import re
from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import RefTestGenomeParams, mygenomes_library_for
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
from wgsextract_cli.api._specs._examples_catalog import _select_examples
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.ref import (
    RefAadrParams,
    RefAncestryParams,
    RefBootstrapParams,
    RefCytobandsParams,
    RefGeneMapParams,
    RefHaplogrepParams,
    RefMicroarrayTargetsParams,
    RefRegulatoryParams,
    RefYleafParams,
)
from wgsextract_cli.api._specs.vep import VepDownloadParams
from wgsextract_cli.core.ref_library.layout import download_path, downloads_dir
from wgsextract_cli.core.resource_mirrors import resources

from .catalog_sizes import transfer_bytes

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
    "test-genome": ("ref/test-genome", {"install": True}, set()),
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
    if isinstance(params, RefTestGenomeParams) and params.install:
        from wgsextract_cli.core import mini_genome

        root = mygenomes_library_for(params.mygenomes_library)
        return [
            (mini_genome.URL, mini_genome.archive(root)),
            (mini_genome.URL, mini_genome.folder(root) / "genome-config.toml"),
        ]
    if isinstance(params, RefGeneMapParams) and not params.delete:
        from wgsextract_cli.core.gene_map import GENE_MAP_URLS

        return [
            (url, download_path(params.library(), f"genes_{build}.tsv"))
            for build, url in GENE_MAP_URLS.items()
        ]
    if isinstance(params, RefDbsnpParams) and not params.delete:
        from wgsextract_cli.core.dbsnp import DBSNP_SOURCES, dbsnp_vcf_path

        files = []
        for build in (params.build,) if params.build else DBSNP_SOURCES:
            source, _ = DBSNP_SOURCES[build]
            destination = dbsnp_vcf_path(params.library(), build)
            files.extend(
                [(source, destination), (f"{source}.tbi", Path(f"{destination}.tbi"))]
            )
        return files
    if isinstance(params, RefCytobandsParams) and params.download:
        from wgsextract_cli.core.cytobands import CYTOBAND_SOURCES, cytoband_path

        return [
            (
                CYTOBAND_SOURCES[params.build][0],
                cytoband_path(params.library(), params.build),
            )
        ]
    if isinstance(params, RefAadrParams) and not params.delete:
        from wgsextract_cli.core.aadr_resources import AADR_2M_URL, aadr_2m_path

        # The GRCh37_to_GRCh38 chain ships with the bootstrap.
        return [(AADR_2M_URL, aadr_2m_path(str(params.library())))]
    if isinstance(params, RefBootstrapParams):
        from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME, BOOTSTRAP_URL

        root = params.library()
        return [(BOOTSTRAP_URL, root / BOOTSTRAP_FILENAME)]
    if isinstance(params, RefAncestryParams) and not params.delete:
        from wgsextract_cli.core import ancestry_reference

        library = str(params.library())
        return [
            (ancestry_reference.URL, ancestry_reference.path(library)),
            (ancestry_reference.REGIONS_URL, ancestry_reference.regions_path(library)),
            (
                ancestry_reference.PAINTING_URL,
                ancestry_reference.painting_path(library),
            ),
        ]
    if isinstance(params, RefYbrowseParams) and not (
        params.delete or params.snapshot or params.grch37
    ):
        from wgsextract_cli.core.ybrowse import SOURCE_URL

        return [
            (SOURCE_URL, params.library() / "ybrowse" / "hg38" / Path(SOURCE_URL).name)
        ]
    if isinstance(params, RefYleafParams) and not params.delete:
        return [(asset.url, asset.archive) for asset in _ref_yleaf_assets(params)]
    if isinstance(params, RefHaplogrepParams) and not params.delete:
        from wgsextract_cli.core import haplogrep_trees

        mt_library = params.library()
        return [
            (
                haplogrep_trees.MANIFEST["trees"][tree_id]["url"],
                haplogrep_trees.tree_archive_path(
                    haplogrep_trees.tree_location(tree_id, mt_library)
                ),
            )
            for tree_id in haplogrep_trees.TREE_IDS
        ]
    if isinstance(params, VepDownloadParams):
        return _vep_files(params)
    return _annotation_download_files(params)


def _annotation_download_files(params: Params) -> list[tuple[str, Path]]:
    if getattr(params, "delete", False):
        return []
    if isinstance(params, RefClinvarParams):
        from wgsextract_cli.core.annotation_resources import CLINVAR_URLS

        return [
            (url, download_path(params.library(), f"clinvar_{build}.vcf.gz"))
            for build, url in CLINVAR_URLS.items()
        ]
    if isinstance(params, RefRevelParams):
        from wgsextract_cli.core.annotation_resources import REVEL_URLS

        return [
            (url, download_path(params.library(), f"revel_{build}.tsv.gz"))
            for build, url in REVEL_URLS.items()
        ]
    if isinstance(params, RefGnomadParams) and params.download:
        if params.release == "4.1":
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
    if isinstance(params, RefCaddParams):
        from wgsextract_cli.core.annotation_resources import (
            CADD_BASE_URL,
            CADD_FILES,
            CADD_SNV_FILE,
        )

        remote_dir, indel_name = CADD_FILES[params.build]
        files: list[tuple[str, Path]] = []
        for remote_name, local_name in (
            (indel_name, f"cadd_indel_{params.build}.tsv.gz"),
            (CADD_SNV_FILE, f"cadd_{params.build}.tsv.gz"),
        ):
            url = f"{CADD_BASE_URL}/{remote_dir}/{remote_name}"
            dest = download_path(params.library(), local_name)
            files.extend([(url, dest), (f"{url}.tbi", Path(f"{dest}.tbi"))])
        return files
    if isinstance(params, RefGerpParams):
        from wgsextract_cli.core.bigwig_resources import GERP_URLS

        return [
            (
                GERP_URLS[params.build],
                download_path(params.library(), f"gerp_{params.build}.bw"),
            )
        ]
    if isinstance(params, RefPhylopParams):
        from wgsextract_cli.core.bigwig_resources import PHYLOP_URLS

        return [
            (
                PHYLOP_URLS[params.build],
                download_path(params.library(), f"phylop_{params.build}.bw"),
            )
        ]
    if isinstance(params, RefSpliceaiParams):
        from wgsextract_cli.core.annotation_resources import SPLICEAI_URLS

        spliceai_url = SPLICEAI_URLS["hg38"]
        if spliceai_url is None:
            return []
        dest = download_path(params.library(), "spliceai_hg38.vcf.gz")
        return [(spliceai_url, dest), (f"{spliceai_url}.tbi", Path(f"{dest}.tbi"))]
    if isinstance(params, RefAlphamissenseParams):
        from wgsextract_cli.core.annotation_resources import ALPHAMISSENSE_URLS

        return [
            (url, download_path(params.library(), f"alphamissense_{build}.tsv.gz"))
            for build, url in ALPHAMISSENSE_URLS.items()
        ]
    if isinstance(params, RefPharmgkbParams):
        from wgsextract_cli.core.pharmgkb import (
            CLINICAL_URL,
            VARIANTS_URL,
            source_manifest_keys,
        )

        keys = source_manifest_keys(downloads_dir(params.library()))
        return [(CLINICAL_URL, keys["clinical"]), (VARIANTS_URL, keys["variants"])]
    if isinstance(params, RefGtexParams) and params.download:
        from wgsextract_cli.core import gtex_data
        from wgsextract_cli.core.resource_releases import pinned_resource

        release = pinned_resource(gtex_data.resource(params.pairs), gtex_data.BUILD)
        return [
            (
                release["upstream_url"],
                gtex_data.path(str(params.library()), params.pairs),
            )
        ]
    if isinstance(params, RefRegulatoryParams) and params.download and not params.bed:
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
    if isinstance(params, RefSpliceaiParams):
        from wgsextract_cli.core.annotation_resources import SPLICEAI_TERMS

        found.append(SPLICEAI_TERMS)
    elif isinstance(params, RefPharmgkbParams):
        from wgsextract_cli.core.pharmgkb import LICENSE

        found.append(LICENSE)
    elif isinstance(params, RefRegulatoryParams):
        from wgsextract_cli.core.regulatory_data import TERMS

        found.append(f"ENCODE data use policy ({TERMS})")
    elif isinstance(
        params, (RefAadrParams, RefBootstrapParams, RefMicroarrayTargetsParams)
    ):
        found.append(
            "UCSC Chain Files: free for non-commercial use by independent researchers "
            "and nonprofit organizations; any other use needs a commercial licence from UCSC"
        )
    elif isinstance(params, RefYleafParams):
        found.extend(
            licence for asset in _ref_yleaf_assets(params) for licence in asset.licenses
        )
    elif isinstance(params, RefHaplogrepParams):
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
    from wgsextract_cli.commands._vep_resources import VEP_MIRRORS
    from wgsextract_cli.commands._vep_rs_cache import _sources, staging_dir
    from wgsextract_cli.core.vep_engines import require_assembly

    engine = params.resolved_engine()
    require_assembly(engine, params.assembly)
    mirror = VEP_MIRRORS[params.mirror]
    if engine.name == "vep-rs":
        _, sources = _sources(mirror, params, staging_dir(params))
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
    if (
        isinstance(params, RefGnomadParams)
        and params.download
        and params.release == "4.1"
    ):
        from wgsextract_cli.core.gnomad_af import gnomad_v4_table_path

        return [gnomad_v4_table_path(params.library()).parent]
    return []


def resource_transfer_size(params: Params, files: list[tuple[str, Path]]) -> int | None:
    if isinstance(params, RefTestGenomeParams):
        # Rounded archive size advertised by `ref test-genome --help`.
        return 84_000_000
    if isinstance(params, RefBootstrapParams):
        from wgsextract_cli.core.constants import BOOTSTRAP_URL

        return transfer_bytes({BOOTSTRAP_URL}, {})
    if isinstance(params, RefAncestryParams):
        from wgsextract_cli.core import ancestry_reference

        return (
            sum(
                transfer_bytes({source}, {})
                or ancestry_reference.APPROX_DOWNLOAD_SIZES[source]
                for source, _ in files
            )
            or None
        )
    if isinstance(params, RefRegulatoryParams):
        from wgsextract_cli.core import regulatory_data

        return regulatory_data.SIZE
    if isinstance(params, RefYleafParams):
        assets = _ref_yleaf_assets(params)
        if not assets or any(
            type(asset.size) is not int or asset.size <= 0 for asset in assets
        ):
            return None
        return sum(asset.size for asset in assets if asset.size is not None) or None
    if isinstance(params, RefHaplogrepParams):
        from wgsextract_cli.core import haplogrep_trees

        total_mt = 0
        for tree_id in haplogrep_trees.TREE_IDS:
            size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
            if type(size) is not int or size <= 0:
                return None
            total_mt += size
        return total_mt or None
    if isinstance(params, ExampleGenomeDownloadParams):
        sizes = []
        for example in _select_examples(params.example_ids, params.all, params.tag):
            match = re.search(r"~([\d.]+) GB", example.size)
            if match is None:
                return None
            sizes.append(round(float(match[1]) * 10**9))
        return sum(sizes) or None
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
    return total or None
