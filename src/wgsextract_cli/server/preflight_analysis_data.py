"""Cheap, offline availability checks; each runner still verifies asset content."""

from pathlib import Path
from typing import Any, Literal, NamedTuple

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.lineage import MtHaplogroupParams, YHaplogroupParams
from wgsextract_cli.api._specs.microarray import (
    MicroarrayLiftoverParams,
    MicroarrayParams,
)
from wgsextract_cli.api._specs.qc import QcAncestryParams
from wgsextract_cli.api._specs.score import ScorePgsParams
from wgsextract_cli.api.vcf_specs.annotations import (
    VcfAlphamissenseParams,
    VcfCaddParams,
    VcfChainAnnotateParams,
    VcfClinvarParams,
    VcfGerpParams,
    VcfGnomadParams,
    VcfGtexParams,
    VcfPharmgkbParams,
    VcfPhylopParams,
    VcfRegulatoryParams,
    VcfRevelParams,
    VcfSpliceaiParams,
)
from wgsextract_cli.core import haplogrep_trees, read_scope
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.microarray.targets import HG38_TO_HG19_CHAIN
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import (
    find_annotation_resource,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.utils import WGSExtractError

from .transport import PublicDownloadTarget


class Asset(NamedTuple):
    label: str
    urls: tuple[str, ...] = ()
    cache_root: str | Path | None = None
    download_kind: Literal["analysis", "resource", "reference"] | None = None
    download_id: str | None = None
    download_label: str | None = None
    download_options: tuple[tuple[str, str | bool], ...] = ()

    def describe(self) -> str:
        return f"{self.label} ({self.urls[0]})" if self.urls else self.label

    def download_target(self) -> PublicDownloadTarget | None:
        if self.download_kind is None or self.download_id is None:
            return None
        target: PublicDownloadTarget = {
            "kind": self.download_kind,
            "id": self.download_id,
            "label": self.download_label or self.label,
        }
        if self.download_options:
            target["options"] = dict(self.download_options)
        return target


def _present(path: Path, size: int | None = None) -> bool:
    try:
        return (
            read_scope.may_follow(path)
            and path.is_file()
            and (
                size is None or (not path.is_symlink() and path.stat().st_size == size)
            )
        )
    except OSError:
        return False


def _cached(root: Path, files: dict[str, Any]) -> bool:
    return all(_present(root / name, meta["size"]) for name, meta in files.items())


def _yleaf_missing(params: YHaplogroupParams, build: str | None) -> list[Asset]:
    from wgsextract_cli.ydna.yleaf_native import custom_trees, data, trees

    library = Path(resolve_reference_library())
    tree = params.tree or trees.DEFAULT_TREE
    build = canonical_build(params.build or build) or "hg38"
    use_panel = params.pos_file is None
    assets = data.manifest()
    archives = assets["archives"]
    root = data.archive_root(assets, library)
    if params.tree_file is not None:
        return []  # Explicit user files are not public download prerequisites.
    custom_trees.check_tree_id(tree)
    if tree not in trees.MANIFEST["trees"]:
        spec = custom_trees.parse_entry(tree, custom_trees.configured_trees()[tree])
        tables = spec.positions_ancient if params.ancient else spec.positions
        selected = [spec.tree]
        if use_panel and build in tables:
            selected.append(tables[build])
        elif use_panel:
            return [Asset(f"{tree} positions for {build}")]
        names = [
            Asset("custom Y tree file")
            for entry in selected
            if not _present(
                library
                / "yleaf"
                / "trees"
                / "custom"
                / str(entry.sha256)
                / custom_trees.cache_name(entry.location, str(entry.sha256))
                if entry.remote
                else Path(expand_path(entry.location))
            )
        ]
        if spec.qc != "none" and not _cached(
            root, archives["hg_prediction_tables"]["files"]
        ):
            names.append(
                Asset(
                    "Yleaf prediction tables",
                    (archives["hg_prediction_tables"]["url"],),
                    library,
                )
            )
        return list(dict.fromkeys(names))
    meta = trees.tree_metadata(tree)
    missing = []
    if not _cached(root, archives["hg_prediction_tables"]["files"]):
        missing.append(
            Asset(
                "Yleaf prediction tables",
                (archives["hg_prediction_tables"]["url"],),
                library,
                "analysis",
                "lineage/y-haplogroup",
                "Yleaf tree and marker tables",
            )
        )
    if meta["data"] == "modules":
        for module, asset in meta["modules"].items():
            if (module == "tree" or use_panel) and not _cached(
                trees.module_root(tree, module, library), asset["files"]
            ):
                missing.append(
                    Asset(
                        f"{tree} {module}",
                        (asset["url"],),
                        library,
                        "analysis",
                        "lineage/y-haplogroup",
                        "Yleaf tree and marker tables",
                    )
                )
    elif build in ("hg19", "hg38", "t2t") and not _cached(
        root, archives[build]["files"]
    ):
        missing.append(
            Asset(
                f"Yleaf {build} tables",
                (archives[build]["url"],),
                library,
                "analysis",
                "lineage/y-haplogroup",
                "Yleaf tree and marker tables",
            )
        )
    return missing


def _pgs_missing(params: ScorePgsParams) -> list[Asset]:
    from wgsextract_cli.core import ancestry_reference, pgs, pgs_reference

    params = with_config_defaults(params)
    missing: list[Asset] = []
    if not params.scoring_file:
        selected = params.pgs_id or pgs.CURATED.get(params.trait or "")
        ids = params.pgs_ids or ((selected,) if selected else ())
        if ids:
            folder = (params.outdir or params.input.parent) / "pgs_catalog"
            for pgs_id in ids:
                if not _present(folder / f"{pgs_id}.json"):
                    missing.append(
                        Asset(
                            f"PGS Catalog metadata {pgs_id}",
                            (f"{pgs.CATALOG_ORIGIN}/rest/score/{pgs_id}/",),
                            folder,
                            "analysis",
                            "score/pgs",
                            "Polygenic score data",
                        )
                    )
                if not _present(folder / f"{pgs_id}_{params.build}.txt.gz"):
                    missing.append(
                        Asset(
                            f"PGS Catalog scoring file {pgs_id} ({params.build})",
                            (f"{pgs.WEIGHTS_ROOT}/{pgs_id}/",),
                            folder,
                            "analysis",
                            "score/pgs",
                            "Polygenic score data",
                        )
                    )
    if params.build == pgs_reference.BUILD:
        ref = str(params.ref) if params.ref else None
        pgs_lib = pgs_reference.library_for(ref)
        if not _present(pgs_reference.path(pgs_lib)):
            missing.append(
                Asset(
                    "PGS calibration reference",
                    (pgs_reference.URL,),
                    pgs_lib,
                    "analysis",
                    "score/pgs",
                    "Polygenic score data",
                )
            )
        anc_lib = ancestry_reference.library_for(ref)
        if not _present(ancestry_reference.path(anc_lib)):
            missing.append(
                Asset(
                    "HGDP+1KG ancestry reference",
                    (ancestry_reference.URL,),
                    anc_lib,
                    "analysis",
                    "score/pgs",
                    "Polygenic score data",
                )
            )
    return missing


def _liftover_missing(params: MicroarrayLiftoverParams) -> list[Asset]:
    if params.targets or not params.input or not params.target:
        return []
    from wgsextract_cli.core.microarray import raw_liftover_chains

    try:
        target = raw_liftover_chains.parse_build(params.target, "--target")
        source = (
            raw_liftover_chains.parse_build(params.source_build, "--source-build")
            if params.source_build
            else None
        )
    except WGSExtractError:
        return []
    roots = library_roots(params.ref)
    dirs = [folder for folder in (roots.beside_fasta, roots.root) if folder]
    status = raw_liftover_chains.target_status(source, target, dirs)
    if status.state != "download":
        return []
    return [
        Asset(
            chain.name,
            tuple(chain.urls),
            roots.root,
            "analysis",
            "microarray/liftover",
            "LiftOver chains",
        )
        for chain in status.missing
    ]


_ANNOTATION_TRACKS: dict[str, tuple[str, tuple[str, ...], tuple[str, ...], bool]] = {
    "clinvar": ("NCBI ClinVar", (".vcf.gz", ".vcf.bgz"), ("hg19", "hg38"), False),
    "revel": ("REVEL", (".tsv.gz", ".vcf.gz", ".vcf.bgz"), ("hg19", "hg38"), False),
    "alphamissense": (
        "AlphaMissense",
        (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
        ("hg19", "hg38"),
        False,
    ),
    "spliceai": ("SpliceAI", (".vcf.gz", ".vcf.bgz"), ("hg38",), False),
    "phylop": (
        "UCSC phyloP 100-way",
        (".bw", ".tsv.gz", ".vcf.gz"),
        ("hg19", "hg38"),
        True,
    ),
    "gerp": ("GERP++", (".bw",), ("hg19", "hg38"), True),
    "cadd": ("CADD", (".tsv.gz", ".vcf.gz"), ("hg19", "hg38"), True),
    "gnomad": ("gnomAD", (".tsv.gz", ".vcf.bgz", ".vcf.gz"), ("hg19", "hg38"), False),
    "pharmgkb": (
        "PharmGKB (ClinPGx)",
        (".tsv.gz", ".vcf.gz", ".vcf.bgz"),
        ("hg38",),
        False,
    ),
}

_SINGLE_ANNOTATION: tuple[tuple[type[Params], str, str | None], ...] = (
    (VcfClinvarParams, "clinvar", "clinvar_file"),
    (VcfRevelParams, "revel", "revel_file"),
    (VcfAlphamissenseParams, "alphamissense", "am_file"),
    (VcfSpliceaiParams, "spliceai", "spliceai_file"),
    (VcfPhylopParams, "phylop", "phylop_file"),
    (VcfGerpParams, "gerp", "gerp_file"),
    (VcfCaddParams, "cadd", "cadd_file"),
    (VcfGnomadParams, "gnomad", "gnomad_file"),
    (VcfPharmgkbParams, "pharmgkb", "pharmgkb_file"),
)


def _annotation_urls(track: str, build: str) -> tuple[str, ...]:
    from wgsextract_cli.core import annotation_resources, bigwig_resources, pharmgkb

    if track == "clinvar":
        return tuple(annotation_resources.CLINVAR_URLS.values())
    if track == "revel":
        return tuple(annotation_resources.REVEL_URLS.values())
    if track == "alphamissense":
        return tuple(annotation_resources.ALPHAMISSENSE_URLS.values())
    if track == "spliceai":
        url = annotation_resources.SPLICEAI_URLS.get("hg38")
        return (url,) if url else ()
    if track == "phylop":
        return (bigwig_resources.PHYLOP_URLS[build],)
    if track == "gerp":
        return (bigwig_resources.GERP_URLS[build],)
    if track == "cadd":
        remote_dir, indel = annotation_resources.CADD_FILES[build]
        base = f"{annotation_resources.CADD_BASE_URL}/{remote_dir}"
        return (f"{base}/{annotation_resources.CADD_SNV_FILE}", f"{base}/{indel}")
    if track == "gnomad":
        return tuple(annotation_resources.GNOMAD_URLS.values())
    if track == "pharmgkb":
        return (pharmgkb.CLINICAL_URL, pharmgkb.VARIANTS_URL)
    return ()


def _track_missing(
    track: str,
    root: str,
    build: str | None,
    *,
    pairs: str | None = None,
) -> Asset | None:
    resolved_build = canonical_build(build) if build else None
    if track == "regulatory":
        if resolved_build not in (None, "hg38"):
            return None
        from wgsextract_cli.core import regulatory_data

        table = regulatory_data.path(root)
        if _present(table) and regulatory_data.provenance(table) is not None:
            return None
        return Asset(
            regulatory_data.LABEL,
            (regulatory_data.URL,),
            root,
            "resource",
            "regulatory",
            regulatory_data.LABEL,
        )
    if track == "gtex":
        if resolved_build not in (None, "hg38"):
            return None
        from wgsextract_cli.core import gtex_data
        from wgsextract_cli.core.resource_releases import pinned_resource

        table = gtex_data.path(root, pairs)
        if _present(table) and gtex_data.installed(table, pairs=pairs):
            return None
        release = pinned_resource(gtex_data.resource(pairs), gtex_data.BUILD)
        label = gtex_data.label(pairs)
        options: tuple[tuple[str, str | bool], ...] = (
            (("pairs", pairs),) if pairs else ()
        )
        return Asset(
            label,
            (release["upstream_url"],),
            root,
            "resource",
            "gtex",
            label,
            options,
        )
    spec = _ANNOTATION_TRACKS.get(track)
    if spec is None:
        return None
    label, extensions, builds, per_build = spec
    if resolved_build is not None and resolved_build not in builds:
        return None
    target_build = resolved_build or ("hg38" if "hg38" in builds else builds[0])
    found = find_annotation_resource(
        root, track, resolved_build or "", list(extensions)
    )
    if found and _present(Path(found)):
        return None
    options = (("build", target_build),) if per_build else ()
    return Asset(
        label,
        _annotation_urls(track, target_build),
        root,
        "resource",
        track,
        label,
        options,
    )


def _annotation_missing(params: Params, build: str | None) -> list[Asset]:
    ref = getattr(params, "ref", None)
    root = str(
        resolve_reference_library(
            library_roots(ref if isinstance(ref, Path) else None).root
        )
    )
    if isinstance(params, VcfRegulatoryParams):
        asset = _track_missing("regulatory", root, build)
        return [asset] if asset else []
    if isinstance(params, VcfGtexParams):
        asset = _track_missing("gtex", root, build, pairs=params.pairs)
        return [asset] if asset else []
    if isinstance(params, VcfChainAnnotateParams):
        found: list[Asset] = []
        for raw in params.annotations.split(","):
            track = raw.strip().lower()
            asset = _track_missing(
                track, root, build, pairs=params.pairs if track == "gtex" else None
            )
            if asset:
                found.append(asset)
        return found
    for param_type, track, option in _SINGLE_ANNOTATION:
        if isinstance(params, param_type):
            filled = with_config_defaults(params)
            if option and getattr(filled, option, None) is not None:
                return []
            asset = _track_missing(track, root, build)
            return [asset] if asset else []
    return []


def missing_analysis_data(params: Params, build: str | None) -> list[Asset]:
    """Name prerequisites that can be detected without opening sample reads."""
    if isinstance(params, MtHaplogroupParams):
        ref = params.ref
        library = resolve_reference_library(
            ref if ref and read_scope.may_follow(ref) and ref.is_dir() else None
        )
        tree = haplogrep_trees.tree_location(
            params.tree or haplogrep_trees.DEFAULT_TREE,
            library,
        )
        meta = haplogrep_trees.MANIFEST["trees"][tree.id]
        if not _cached(tree.path.parent, meta["files"]):
            return [
                Asset(
                    f"Haplogrep tree {tree.spec}",
                    (meta["url"],),
                    library,
                    "analysis",
                    "lineage/mt-haplogroup",
                    f"Haplogrep tree {tree.spec}",
                )
            ]
    elif isinstance(params, YHaplogroupParams):
        try:
            return _yleaf_missing(params, build)
        except WGSExtractError as error:
            return [Asset(str(error))]
    elif isinstance(params, QcAncestryParams):
        from wgsextract_cli.core import ancestry_reference

        filled = with_config_defaults(params)
        library = ancestry_reference.library_for(
            str(filled.ref) if filled.ref else None
        )
        if not _present(ancestry_reference.path(library)):
            return [
                Asset(
                    "HGDP+1KG ancestry reference",
                    (ancestry_reference.URL,),
                    library,
                    "analysis",
                    "qc/ancestry",
                    "HGDP+1KG ancestry reference",
                )
            ]
    elif isinstance(params, ScorePgsParams):
        return _pgs_missing(params)
    elif isinstance(params, MicroarrayLiftoverParams):
        return _liftover_missing(params)
    elif isinstance(params, MicroarrayParams):
        from wgsextract_cli.core.aadr_resources import AADR_2M_URL, aadr_2m_path
        from wgsextract_cli.core.microarray.aadr import aadr_panel

        missing: list[Asset] = []
        roots = library_roots(params.ref)
        keys = [key.strip() for key in params.formats.split(",") if key.strip()]
        if build == "hg38" and any(aadr_panel(key) is None for key in keys):
            resource = HG38_TO_HG19_CHAIN
            if not any(
                _present(Path(folder, sub, resource.name))
                for folder in (roots.beside_fasta, roots.root)
                if folder
                for sub in ("", *DOWNLOAD_DIRS, "microarray")
            ):
                missing.append(
                    Asset(
                        resource.name,
                        tuple(resource.urls),
                        roots.root,
                        "analysis",
                        "microarray",
                        "Microarray liftOver chains",
                    )
                )
        if any(aadr_panel(key) is not None for key in keys):
            aadr_file = aadr_2m_path(roots.root)
            if not _present(aadr_file):
                missing.append(
                    Asset(
                        "AADR 2M SNP metadata",
                        (AADR_2M_URL,),
                        roots.root,
                        "resource",
                        "aadr",
                        "AADR 2M SNP metadata",
                    )
                )
        return missing
    else:
        return _annotation_missing(params, build)
    return []
