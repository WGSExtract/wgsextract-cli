"""Offline plans for scoped public reference-resource installers."""

import re
from pathlib import Path

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._ref_genomes import RefTestGenomeParams, mygenomes_library_for
from wgsextract_cli.api._ref_resources import RefDbsnpParams
from wgsextract_cli.api._ref_ybrowse import RefYbrowseParams
from wgsextract_cli.api._specs._examples_catalog import _select_examples
from wgsextract_cli.api._specs.examples import ExampleGenomeDownloadParams
from wgsextract_cli.api._specs.ref import (
    RefAadrParams,
    RefCytobandsParams,
    RefGeneMapParams,
    RefMicroarrayTargetsParams,
)
from wgsextract_cli.api._specs.vep import VepDownloadParams
from wgsextract_cli.core.ref_library.layout import download_path

from .catalog_sizes import transfer_bytes

RESOURCE_INSTALLS = {
    "gene-map": ("ref/gene-map", {}, set()),
    "dbsnp": ("ref/dbsnp", {}, {"build"}),
    "cytobands": ("ref/cytobands", {"download": True}, {"build"}),
    "microarray-targets": ("ref/microarray-targets", {"download": True}, set()),
    "aadr": ("ref/aadr", {}, set()),
    "ybrowse": ("ref/ybrowse", {}, set()),
    "test-genome": ("ref/test-genome", {"install": True}, set()),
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
    if (isinstance(params, RefAadrParams) and not params.delete) or (
        isinstance(params, RefMicroarrayTargetsParams)
        and params.download
        and not params.delete
    ):
        from wgsextract_cli.core.aadr_resources import AADR_2M_URL, aadr_2m_path
        from wgsextract_cli.core.microarray.targets import HG19_TO_HG38_CHAIN

        root = params.library()
        chain = HG19_TO_HG38_CHAIN
        files = [(url, root / chain.name) for url in chain.urls]
        if isinstance(params, RefAadrParams):
            files.append((AADR_2M_URL, aadr_2m_path(str(root))))
        return files
    if isinstance(params, RefYbrowseParams) and not (
        params.delete or params.snapshot or params.grch37
    ):
        from wgsextract_cli.core.ybrowse import SOURCE_URL

        return [
            (SOURCE_URL, params.library() / "ybrowse" / "hg38" / Path(SOURCE_URL).name)
        ]
    if isinstance(params, VepDownloadParams):
        return _vep_files(params)
    return []


def _vep_files(params: VepDownloadParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.commands._vep_resources import VEP_MIRRORS
    from wgsextract_cli.commands._vep_rs_cache import _sources
    from wgsextract_cli.core.vep_engines import require_assembly

    engine = params.resolved_engine()
    require_assembly(engine, params.assembly)
    mirror = VEP_MIRRORS[params.mirror]
    if engine.name == "vep-rs":
        version = params.version_dir()
        work = version.parent.parent / f".download-{params.species}-{version.name}"
        _, sources = _sources(mirror, params, work)
        return [(source.url, source.dest) for source in sources]
    filename = f"{params.species}_vep_{params.vep_version}_{params.assembly}.tar.gz"
    return [
        (
            f"{mirror}/release-{params.vep_version}/variation/indexed_vep_cache/{filename}",
            params.cache_root() / filename,
        )
    ]


def resource_transfer_size(params: Params, files: list[tuple[str, Path]]) -> int | None:
    if isinstance(params, RefTestGenomeParams):
        # Rounded archive size advertised by `ref test-genome --help`.
        return 84_000_000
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
