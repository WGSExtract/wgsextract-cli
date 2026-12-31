"""Cheap, offline availability checks; each runner still verifies asset content."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, NamedTuple

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
from wgsextract_cli.api._specs.annotate import (
    AnnotateChainParams,
    AnnotateGtexParams,
    AnnotateRegulatoryParams,
)
from wgsextract_cli.api._specs.health import HealthPgsParams
from wgsextract_cli.api._specs.lineage import LineageMtParams, LineageYParams
from wgsextract_cli.api._specs.microarray import (
    MicroarrayLiftoverParams,
    MicroarrayMakeParams,
)
from wgsextract_cli.core import haplogrep_trees, online_only, read_scope
from wgsextract_cli.core.builds import build_from_path, canonical_build
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.annotation_resolver import (
    resolve_annotation_track,
)
from wgsextract_cli.core.ref_library.assets import (
    ReferenceProbe,
    ReferenceProbeLimit,
    configured_reference_library,
    fasta_index_build,
    resolve_reference_library,
)
from wgsextract_cli.core.ref_library.layout import download_path
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.utils import UsageError, WGSExtractError

from .analysis_downloads import analysis_reference_files
from .reference_checksum_paths import INDEXED_ANNOTATIONS
from .transport import Diagnostic, PublicDownloadTarget


class Asset(NamedTuple):
    label: str
    urls: tuple[str, ...] = ()
    cache_root: str | Path | None = None
    download_kind: Literal["analysis", "resource", "reference"] | None = None
    download_id: str | None = None
    download_label: str | None = None
    download_options: tuple[tuple[str, str | bool], ...] = ()
    requires_local_score_to_confirm: bool = False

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
            and online_only.may_read(path)
            and (
                size is None or (not path.is_symlink() and path.stat().st_size == size)
            )
        )
    except OSError:
        return False


def _cached(root: Path, files: dict[str, Any]) -> bool:
    return all(_present(root / name, meta["size"]) for name, meta in files.items())


def _mitoleaf_missing(params: LineageMtParams, library: str) -> list[Asset]:
    """The verified mitoLEAF table ``--closest`` reads, whatever tree is used."""
    if params.closest is None:
        return []
    from wgsextract_cli.core import mitoleaf

    path = mitoleaf.table_path(Path(library))
    if _present(path, mitoleaf.SIZE) and mitoleaf.verified(path):
        return []
    return [
        Asset(
            "mitoLEAF Table S4",
            (mitoleaf.URL,),
            library,
            "analysis",
            "lineage/mt",
            "mitoLEAF Table S4",
        )
    ]


def _yleaf_missing(params: LineageYParams, build: str | None) -> list[Asset]:
    from wgsextract_cli.ydna.yleaf_native import custom_trees, data, trees

    params = with_config_defaults(params)
    roots = library_roots(params.ref)
    library = Path(roots.root or resolve_reference_library())
    build = canonical_build(params.build or build)
    if build not in trees.BUILDS and params.ref is not None:
        ref_path = Path(params.ref)
        if read_scope.may_follow(ref_path) and ref_path.is_file():
            build = canonical_build(
                fasta_index_build(ref_path) or build_from_path(ref_path.name)
            )
    if build not in trees.BUILDS:
        build = "hg38"
    primary_use_panel = params.pos_file is None
    assets = data.manifest()
    archives = assets["archives"]
    root = data.archive_root(assets, library)
    if params.tree_file is not None:
        return []  # Explicit user files are not public download prerequisites.
    tree_ids = list(
        dict.fromkeys(
            part.strip()
            for part in (params.tree or trees.DEFAULT_TREE).split(",")
            if part.strip()
        )
    ) or [trees.DEFAULT_TREE]
    if trees.DEFAULT_TREE in tree_ids and tree_ids[0] != trees.DEFAULT_TREE:
        tree_ids = [
            trees.DEFAULT_TREE,
            *[tid for tid in tree_ids if tid != trees.DEFAULT_TREE],
        ]
    missing: list[Asset] = []
    for idx, tree in enumerate(tree_ids):
        use_panel = idx > 0 or primary_use_panel
        custom_trees.check_tree_id(tree)
        if tree not in trees.MANIFEST["trees"]:
            spec = custom_trees.parse_entry(tree, custom_trees.configured_trees()[tree])
            tables = spec.positions_ancient if params.ancient else spec.positions
            selected = [spec.tree]
            if use_panel and build in tables:
                selected.append(tables[build])
            elif use_panel:
                missing.append(Asset(f"{tree} positions for {build}"))
                continue
            missing.extend(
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
            )
            if spec.qc != "none" and not _cached(
                root, archives["hg_prediction_tables"]["files"]
            ):
                missing.append(
                    Asset(
                        "Yleaf prediction tables",
                        (archives["hg_prediction_tables"]["url"],),
                        library,
                    )
                )
            continue
        missing.extend(
            Asset(
                asset.label,
                (asset.url,),
                library,
                "analysis",
                "lineage/y",
                "Yleaf tree and marker tables",
            )
            for asset in trees.tree_download_assets(
                tree, build, library, use_panel=use_panel
            )
            if not trees.asset_cached(asset)
        )
    return list(dict.fromkeys(missing))


def _pgs_missing(params: HealthPgsParams) -> list[Asset]:
    from wgsextract_cli.commands.health.pgs import (
        needs_calibration_reference,
        selected_pgs_ids,
    )
    from wgsextract_cli.core import ancestry_reference, pgs, pgs_reference

    params = with_config_defaults(params)
    effective_build = params.build
    if effective_build is None:
        from wgsextract_cli.core.pgs_inputs import resolve_pgs_input_build
        from wgsextract_cli.core.raw.reader import is_cfasta_path
        from wgsextract_cli.core.variant_files import is_vcf_path

        try:
            is_cfasta = is_cfasta_path(params.input)
            effective_build = resolve_pgs_input_build(
                params.input,
                params.build,
                is_cfasta=is_cfasta,
                is_microarray=not is_cfasta and not is_vcf_path(params.input),
            )
        except Exception:
            effective_build = "GRCh38"
    from dataclasses import replace as _replace

    params = _replace(params, build=effective_build)
    missing: list[Asset] = []
    if not params.scoring_file:
        ids = selected_pgs_ids(params, strict=False)
        if ids:
            folder = (params.outdir or params.input.parent) / "pgs_catalog"
            reflib = pgs_reference.library_for(str(params.ref) if params.ref else None)
            ref_catalog = pgs_reference.catalog_folder(reflib)
            for pgs_id in ids:
                has_meta = _present(ref_catalog / f"{pgs_id}.json") or _present(
                    folder / f"{pgs_id}.json"
                )
                if not has_meta:
                    missing.append(
                        Asset(
                            f"PGS Catalog metadata {pgs_id}",
                            (f"{pgs.CATALOG_ORIGIN}/rest/score/{pgs_id}/",),
                            folder,
                            "analysis",
                            "health/pgs",
                            "Polygenic score data",
                        )
                    )
                has_weights = _present(
                    ref_catalog / f"{pgs_id}_{effective_build}.txt.gz"
                ) or _present(folder / f"{pgs_id}_{effective_build}.txt.gz")
                if not has_weights:
                    missing.append(
                        Asset(
                            f"PGS Catalog scoring file {pgs_id} ({effective_build})",
                            (f"{pgs.WEIGHTS_ROOT}/{pgs_id}/",),
                            folder,
                            "analysis",
                            "health/pgs",
                            "Polygenic score data",
                        )
                    )
    calibration = needs_calibration_reference(
        params, will_refresh=params.download is True
    )
    if calibration is not False:
        ref = str(params.ref) if params.ref else None
        pgs_lib = pgs_reference.library_for(ref)
        if not _present(pgs_reference.path(pgs_lib)):
            missing.append(
                Asset(
                    "PGS calibration reference",
                    (pgs_reference.URL,),
                    pgs_lib,
                    "analysis",
                    "health/pgs",
                    "Polygenic score data",
                    requires_local_score_to_confirm=calibration is None,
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
                    "health/pgs",
                    "Polygenic score data",
                    requires_local_score_to_confirm=calibration is None,
                )
            )
    return missing


def _liftover_missing(params: MicroarrayLiftoverParams) -> list[Asset]:
    """Chains a RAW liftover needs but the library lacks. They ship with
    reference bootstrap v1, so this blocks and points there (#2609)."""
    params = with_config_defaults(params)
    if params.targets or not params.input or not params.target:
        return []
    from wgsextract_cli.commands.microarray.liftover import (
        liftover_library,
        resolve_source_build,
    )
    from wgsextract_cli.core.microarray import raw_liftover_chains

    try:
        target = raw_liftover_chains.parse_build(params.target, "--target")
        if params.source_build:
            source = raw_liftover_chains.parse_build(
                params.source_build, "--source-build"
            )
        else:
            input_path = Path(params.input).expanduser().absolute()
            # Parsing an online-only kit would download it.
            if not (
                read_scope.may_follow(input_path)
                and input_path.is_file()
                and online_only.may_read(input_path)
            ):
                return []
            source, _, _ = resolve_source_build(params, input_path)
    except WGSExtractError:
        return []
    _reflib, directories = liftover_library(params)
    status = raw_liftover_chains.target_status(source, target, directories)
    if status.state != "missing":
        return []
    return [Asset(raw_liftover_chains.missing_chains_message(status, source))]


def _microarray_bootstrap_missing(
    params: MicroarrayMakeParams,
    root: str,
    resource_roots: list[str],
    build: str | None,
) -> list[Asset]:
    """A vendor-kit run needs reference bootstrap v1's templates, targets and
    chains, and an hg38 AADR run its GRCh37->GRCh38 chain. Nothing is
    downloaded for them: the run is blocked until ``data get bootstrap`` (#2609)."""
    from wgsextract_cli.core.liftover_chains import MISSING_CHAIN_HINT
    from wgsextract_cli.core.microarray.aadr import (
        aadr_panel,
        find_installed_aadr_chain,
    )
    from wgsextract_cli.core.ref_library.processing import require_bootstrap_major

    keys = [key.strip() for key in params.formats.split(",") if key.strip()]
    if not params.ref_vcf_tab and any(aadr_panel(key) is None for key in keys):
        try:
            require_bootstrap_major(root, "Microarray generation")
        except UsageError as error:
            return [_bootstrap_asset(str(error))]
    resolved = canonical_build(build) if build else None
    if (
        resolved == "hg38"
        and any(aadr_panel(key) for key in keys)
        and find_installed_aadr_chain(resolved, resource_roots, exists=_present) is None
    ):
        return [
            _bootstrap_asset(
                "AADR exports on GRCh38 need the reference bootstrap's "
                f"GRCh37->GRCh38 liftOver chain. {MISSING_CHAIN_HINT}",
            )
        ]
    return []


def _bootstrap_asset(label: str) -> Asset:
    """Missing bootstrap data: the label says to run `data get bootstrap`; a
    microarray run never downloads it (#2609)."""
    return Asset(label.rstrip("."))


# track -> (display label, supported builds, whether ref installer takes --build)
_ANNOTATION_TRACKS: dict[str, tuple[str, tuple[str, ...], bool]] = {
    "clinvar": ("NCBI ClinVar", ("hg19", "hg38"), False),
    "revel": ("REVEL", ("hg19", "hg38"), False),
    "alphamissense": ("AlphaMissense", ("hg19", "hg38"), False),
    "spliceai": ("SpliceAI", ("hg38",), False),
    "phylop": ("UCSC phyloP 100-way", ("hg19", "hg38"), True),
    "gerp": ("GERP++", ("hg19", "hg38"), True),
    "cadd": ("CADD", ("hg19", "hg38"), True),
    "gnomad": ("gnomAD", ("hg19", "hg38"), False),
    "pharmgkb": ("PharmGKB (ClinPGx)", ("hg38",), False),
}


def _resource_options(
    root: str, extra: tuple[tuple[str, str | bool], ...] = ()
) -> tuple[tuple[str, str | bool], ...]:
    """Carry the tool's selected library to ``/downloads`` when it differs from config."""
    configured = configured_reference_library(settings)
    if Path(root).resolve() != Path(configured).resolve():
        return (*extra, ("ref", root))
    return extra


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
    resource_roots: list[str],
    build: str | None,
    *,
    pairs: str | None = None,
) -> list[Asset]:
    resolved_build = canonical_build(build) if build else None
    if track == "regulatory":
        if resolved_build not in (None, "hg38"):
            return []
        from wgsextract_cli.core import regulatory_data

        table = regulatory_data.path(root)
        if (
            _present(table)
            and _present(regulatory_data.index(table))
            and _present(regulatory_data.marker(table))
            and regulatory_data.provenance(table) is not None
        ):
            return []
        return [
            Asset(
                regulatory_data.LABEL,
                (regulatory_data.URL,),
                root,
                "resource",
                "regulatory",
                regulatory_data.LABEL,
                _resource_options(root),
            )
        ]
    if track == "gtex":
        if resolved_build not in (None, "hg38"):
            return []
        from wgsextract_cli.core import gtex_data
        from wgsextract_cli.core.resource_releases import pinned_resource

        table = gtex_data.path(root, pairs)
        receipt = gtex_data.receipt_path(table)
        if _present(table) and _present(receipt):
            try:
                if gtex_data.installed(table, pairs=pairs):
                    return []
            except OnlineOnlyError:
                pass  # Offline readiness cannot confirm the track; admission is separate.
        release = pinned_resource(gtex_data.resource(pairs), gtex_data.BUILD)
        label = gtex_data.label(pairs)
        options = _resource_options(root, (("pairs", pairs),) if pairs else ())
        return [
            Asset(
                label,
                (release["upstream_url"],),
                root,
                "resource",
                "gtex",
                label,
                options,
            )
        ]
    spec = _ANNOTATION_TRACKS.get(track)
    if spec is None:
        return []
    label, builds, per_build = spec
    if resolved_build is not None and resolved_build not in builds:
        return []
    target_build = resolved_build or ("hg38" if "hg38" in builds else builds[0])

    def present(path: Path) -> bool:
        # Admission separately discloses the selected track for cloud approval.
        return read_scope.may_follow(path) and path.is_file()

    if resolve_annotation_track(track, resource_roots, resolved_build, exists=present):
        return []
    if track == "cadd":
        # Only the SNV table is required to annotate. If it is absent, estimate
        # the files data get cadd transfers, including its optional companions.
        assets = []
        for component, url in zip(
            ("cadd", "cadd_indel"), _annotation_urls(track, target_build), strict=True
        ):
            if component == "cadd_indel" and resolved_build is not None:
                # The installer does not reuse resolver overrides or aliases.
                installed = download_path(root, f"cadd_indel_{target_build}.tsv.gz")
                component_path = str(installed) if present(installed) else None
            else:
                component_path = resolve_annotation_track(
                    component, resource_roots, resolved_build, exists=present
                )
            for suffix in ("", ".tbi"):
                if component_path and present(Path(f"{component_path}{suffix}")):
                    continue
                assets.append(
                    Asset(
                        f"{label} {component}{suffix}",
                        (f"{url}{suffix}",),
                        root,
                        "resource",
                        track,
                        label,
                        _resource_options(root, (("build", target_build),)),
                    )
                )
        return assets
    options = _resource_options(root, (("build", target_build),) if per_build else ())
    if track == "pharmgkb":
        from wgsextract_cli.core import pharmgkb

        # PharmGKB needs both archives (not alternative mirrors); size them separately.
        return [
            Asset(
                f"{label} clinical annotations",
                (pharmgkb.CLINICAL_URL,),
                root,
                "resource",
                track,
                label,
                options,
            ),
            Asset(
                f"{label} variants",
                (pharmgkb.VARIANTS_URL,),
                root,
                "resource",
                track,
                label,
                options,
            ),
        ]
    return [
        Asset(
            label,
            _annotation_urls(track, target_build),
            root,
            "resource",
            track,
            label,
            options,
        )
    ]


def _annotation_missing(params: Params, build: str | None) -> list[Asset]:
    single = next(
        (
            (track, option)
            for cmd, track, option in INDEXED_ANNOTATIONS
            if params.COMMAND == cmd
        ),
        None,
    )
    if single is None and not isinstance(
        params, (AnnotateRegulatoryParams, AnnotateGtexParams, AnnotateChainParams)
    ):
        return []
    filled_params = with_config_defaults(params)
    ref = getattr(filled_params, "ref", None)
    roots = library_roots(ref if isinstance(ref, Path) else None)
    root = str(resolve_reference_library(roots.root))
    resource_roots = list(dict.fromkeys(d for d in (roots.beside_fasta, root) if d))
    effective_build = build
    if effective_build is None and roots.fasta and _present(Path(roots.fasta)):
        try:
            effective_build = fasta_index_build(roots.fasta, probe=ReferenceProbe())
        except ReferenceProbeLimit:
            pass  # This is only a hint for choosing annotation download assets.
        effective_build = effective_build or build_from_path(roots.fasta)
    if isinstance(filled_params, AnnotateRegulatoryParams):
        return _track_missing("regulatory", root, resource_roots, effective_build)
    if isinstance(filled_params, AnnotateGtexParams):
        return _track_missing(
            "gtex", root, resource_roots, effective_build, pairs=filled_params.pairs
        )
    if isinstance(filled_params, AnnotateChainParams):
        found: list[Asset] = []
        for track in dict.fromkeys(
            raw.strip().lower()
            for raw in filled_params.annotations.split(",")
            if raw.strip()
        ):
            found.extend(
                _track_missing(
                    track,
                    root,
                    resource_roots,
                    effective_build,
                    pairs=filled_params.pairs if track == "gtex" else None,
                )
            )
        return found
    if single is not None:
        track, option = single
        if getattr(filled_params, option) is not None:
            return []
        return _track_missing(track, root, resource_roots, effective_build)
    return []


@online_only.local_reads_only()
def missing_analysis_data(params: Params, build: str | None) -> list[Asset]:
    """Name prerequisites that can be detected without opening sample reads."""
    if isinstance(params, LineageMtParams):
        filled_mt = with_config_defaults(params)
        library = haplogrep_trees.reference_library_for(filled_mt.ref)
        missing_mt = _mitoleaf_missing(filled_mt, library)
        if filled_mt.tree_file is not None:
            try:
                haplogrep_trees.file_tree(filled_mt.tree_file)
            except WGSExtractError as error:
                return [Asset(str(error))]
            return missing_mt
        try:
            for tid in haplogrep_trees.selected_tree_ids(filled_mt.tree):
                if tid not in haplogrep_trees.MANIFEST["trees"]:
                    haplogrep_trees.custom_tree_spec(tid)
                    continue
                tree = haplogrep_trees.tree_location(tid, library)
                meta = haplogrep_trees.MANIFEST["trees"][tree.id]
                if not _cached(tree.path.parent, meta["files"]):
                    missing_mt.append(
                        Asset(
                            f"Haplogrep tree {tree.spec}",
                            (meta["url"],),
                            library,
                            "analysis",
                            "lineage/mt",
                            f"Haplogrep tree {tree.spec}",
                        )
                    )
        except WGSExtractError as error:
            return [Asset(str(error))]
        return missing_mt
    elif isinstance(params, LineageYParams):
        try:
            return _yleaf_missing(params, build)
        except WGSExtractError as error:
            return [Asset(str(error))]
    elif isinstance(params, AncestryAdmixtureParams):
        from wgsextract_cli.core import ancestry_reference

        filled = with_config_defaults(params)
        library = ancestry_reference.library_for(
            str(filled.ref) if filled.ref else None
        )
        labels = {
            ancestry_reference.URL: "HGDP+1KG ancestry reference",
            ancestry_reference.REGIONS_URL: "HGDP+1KG regional ancestry reference",
            ancestry_reference.PAINTING_URL: "Chromosome painting reference",
        }
        return [
            Asset(
                labels.get(url, path.name),
                (url,),
                library,
                "analysis",
                "ancestry/admixture",
            )
            for url, path in analysis_reference_files(filled)
            # The review offers regional data even for runs that don't require it.
            if (filled.paint or url != ancestry_reference.REGIONS_URL)
            and not _present(path)
        ]
    elif isinstance(params, HealthPgsParams):
        return _pgs_missing(params)
    elif isinstance(params, MicroarrayLiftoverParams):
        return _liftover_missing(params)
    elif isinstance(params, MicroarrayMakeParams):
        from wgsextract_cli.core.aadr_resources import AADR_ARCHIVE_URL
        from wgsextract_cli.core.microarray.aadr import (
            aadr_panel,
            find_installed_aadr_2m,
            find_installed_aadr_ho_1240k,
        )

        filled_micro = with_config_defaults(params)
        missing: list[Asset] = []
        roots = library_roots(filled_micro.ref)
        root = str(resolve_reference_library(roots.root))
        resource_roots = list(dict.fromkeys(d for d in (roots.beside_fasta, root) if d))
        # LiftOver chains and all-sites targets ship with reference bootstrap
        # v1 (#2609): they block without a download; AADR panels download together.
        missing.extend(
            _microarray_bootstrap_missing(filled_micro, root, resource_roots, build)
        )
        keys = [key.strip() for key in filled_micro.formats.split(",") if key.strip()]
        aadr_panels = [panel for key in keys if (panel := aadr_panel(key))]
        if aadr_panels:
            aadr_options = _resource_options(root)
            needs_2m = "2m" in aadr_panels and (
                find_installed_aadr_2m(resource_roots, exists=_present) is None
            )
            needs_ho_1240k = any(panel != "2m" for panel in aadr_panels) and (
                find_installed_aadr_ho_1240k(resource_roots, exists=_present) is None
            )
            if needs_2m or needs_ho_1240k:
                missing.append(
                    Asset(
                        "AADR SNP panels (HO, 1240K, 2M)",
                        (AADR_ARCHIVE_URL,),
                        root,
                        "resource",
                        "aadr",
                        "AADR SNP panels (HO, 1240K, 2M)",
                        aadr_options,
                    )
                )
        return missing
    else:
        return _annotation_missing(params, build)
    return []


def check_analysis_data(
    name: str,
    field: str,
    params: Params,
    values: Mapping[str, Any],
    prerequisites: set[Asset],
    build: str | None,
) -> list[Diagnostic]:
    missing = missing_analysis_data(params, build)
    prerequisites.update(missing)
    return analysis_data_diagnostics(name, field, missing, values)


def analysis_data_diagnostics(
    name: str,
    field: str,
    missing: list[Asset],
    values: Mapping[str, Any],
) -> list[Diagnostic]:
    """``analysis_data_missing`` rows for ``missing``, one per download target."""
    groups: dict[
        tuple[str | None, str | None, tuple[tuple[str, str | bool], ...]],
        list[Asset],
    ] = {}
    for asset in missing:
        key = (asset.download_kind, asset.download_id, asset.download_options)
        groups.setdefault(key, []).append(asset)
    rows: list[Diagnostic] = []
    can_download = values.get("download") and (
        values.get("network") == "full"
        or (values.get("network") == "low" and values.get("allow_large_download"))
    )
    skip_missing = name == "annotate/chain" and bool(values.get("continue_on_error"))
    for assets in groups.values():
        target = assets[0].download_target()
        names = ", ".join(asset.describe() for asset in assets)
        if all(asset.requires_local_score_to_confirm for asset in assets):
            hint = "Make the scoring file available on this device to check if these references are needed."
            severity: Literal["error", "warning"] = "warning"
        elif target and target["kind"] == "resource":
            hint = f"Install {target['label']} first with 'wgsextract data get {target['id']}'."
            if name == "annotate/chain":
                from wgsextract_cli.api._specs.annotate import (
                    MANDATORY_CHAIN_TRACKS,
                )

                optional_track = target["id"] not in MANDATORY_CHAIN_TRACKS
                severity = "warning" if (optional_track or skip_missing) else "error"
            else:
                severity = "error"
        elif name == "microarray/make":
            # Only reference bootstrap data is missing; its label names the
            # fix and nothing is downloaded (#2609).
            hint = ""
            severity = "error"
        else:
            if values.get("download") and not can_download:
                hint = "The effective network policy blocks bulk downloads."
            else:
                hint = (
                    "Install it first, or explicitly allow public data downloads with "
                    f"'wgsextract {name.replace('/', ' ')} --download' and the input options."
                )
            severity = "warning" if can_download else "error"
        row: Diagnostic = {
            "code": "analysis_data_missing",
            "field": field,
            "severity": severity,
            "message": f"Missing local analysis data: {names}. {hint}".rstrip(),
        }
        if target is not None:
            row["download"] = target
        rows.append(row)
    return rows
