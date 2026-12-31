"""Offline disclosures for analysis runs and retries with a bounded public-data scope."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.core import online_only

from .catalog_sizes import MAX_SAFE_INT, transfer_bytes

if TYPE_CHECKING:
    from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
    from wgsextract_cli.api._specs.health import HealthPgsParams
    from wgsextract_cli.api._specs.lineage import LineageMtParams, LineageYParams
    from wgsextract_cli.api._specs.microarray import MicroarrayMakeParams
    from wgsextract_cli.ydna.yleaf_native.trees import TreeDownloadAsset

_PGS_SCORE_TERMS = "Individual scores may set their own terms; shown in the result"


REVIEWABLE_ANALYSIS_OPS = frozenset(
    {
        "ancestry/admixture",
        "health/pgs",
        "lineage/mt",
        "lineage/y",
    }
)


def _split_trees(raw: object, default: str) -> list[str]:
    if raw is None:
        return [default]
    if not isinstance(raw, str):
        return []
    ids = list(dict.fromkeys(part.strip() for part in raw.split(",") if part.strip()))
    return ids or [default]


def can_review(op: str, values: dict[str, object]) -> bool:
    if op == "ancestry/admixture":
        return True
    if op == "health/pgs":
        return bool(
            values.get("build") == "GRCh38"
            or (
                not values.get("scoring_file")
                and any(values.get(key) for key in ("pgs_id", "pgs_ids", "trait"))
            )
        )
    if op == "lineage/mt":
        from wgsextract_cli.core import haplogrep_trees

        # ``--closest`` reads the public mitoLEAF table with any tree source.
        if values.get("closest") is not None:
            return True
        tree = values.get("tree")
        if values.get("tree_file") is not None or not (
            tree is None or isinstance(tree, str)
        ):
            return False
        tree_ids = haplogrep_trees.selected_tree_ids(tree)
        known = set(haplogrep_trees.available_tree_ids())
        return (
            bool(tree_ids)
            and all(tid in known for tid in tree_ids)
            and any(tid in haplogrep_trees.TREE_IDS for tid in tree_ids)
        )
    if op == "lineage/y":
        from wgsextract_cli.ydna.yleaf_native import trees

        tree_ids = _split_trees(values.get("tree"), trees.DEFAULT_TREE)
        return (
            values.get("tree_file") is None
            and bool(tree_ids)
            and all(tid in trees.MANIFEST["trees"] for tid in tree_ids)
        )
    return False


def input_header_build(path: Path) -> str | None:
    """The input's build from its header, or None when unknown. An online-only
    input stays unknown: opening it would download it from the user's cloud."""
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.alignment.cram_header import read_cram_header
    from wgsextract_cli.core.artifact_facts import (
        assembly_of,
        header_lengths,
        read_header,
    )
    from wgsextract_cli.core.utils import UsageError
    from wgsextract_cli.core.variant_files import is_vcf_path
    from wgsextract_cli.core.vcf_headers import AssemblyEvidence
    from wgsextract_cli.core.vcf_repair import probe_vcf_header

    if not (
        read_scope.may_follow(path) and path.is_file() and online_only.may_read(path)
    ):
        return None
    suffix = path.suffix.casefold()
    if suffix in {".bam", ".cram", ".bcf"}:
        kind = suffix[1:]
    elif is_vcf_path(path) or path.name.casefold().endswith(
        (".gvcf", ".gvcf.gz", ".gvcf.bgz")
    ):
        kind = "vcf"
    else:
        return None
    if kind in {"bam", "cram"}:
        header = read_cram_header(path) if kind == "cram" else read_header(path, kind)
        return assembly_of(header_lengths(header)) if header else None
    probe = probe_vcf_header(path) if kind == "vcf" else None
    header = probe.text if probe else read_header(path, kind)
    if not header:
        return None
    try:
        return AssemblyEvidence.from_vcf(header, "input").build
    except (UsageError, ValueError):
        return assembly_of(header_lengths(header))


def _yleaf_assets(params: LineageYParams) -> list[TreeDownloadAsset]:
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.builds import build_from_path, canonical_build
    from wgsextract_cli.core.ref_library.assets import (
        fasta_index_build,
        resolve_reference_library,
    )
    from wgsextract_cli.core.ref_library.resolver import library_roots
    from wgsextract_cli.ydna.yleaf_native import trees

    params = with_config_defaults(params)
    if params.tree_file is not None:
        return []
    tree_ids = _split_trees(params.tree, trees.DEFAULT_TREE)
    if not tree_ids or any(tid not in trees.MANIFEST["trees"] for tid in tree_ids):
        return []
    if trees.DEFAULT_TREE in tree_ids and tree_ids[0] != trees.DEFAULT_TREE:
        tree_ids = [
            trees.DEFAULT_TREE,
            *[tid for tid in tree_ids if tid != trees.DEFAULT_TREE],
        ]
    build = canonical_build(params.build)
    if build not in trees.BUILDS and params.input is not None:
        build = canonical_build(input_header_build(Path(params.input)))
    if build not in trees.BUILDS and params.ref is not None:
        ref_path = Path(params.ref)
        if read_scope.may_follow(ref_path) and ref_path.is_file():
            build = canonical_build(
                fasta_index_build(ref_path) or build_from_path(ref_path.name)
            )
    roots = library_roots(params.ref)
    library = Path(roots.root or resolve_reference_library())
    # An unknown build discloses every build's archive, as the runner may
    # fall back to the reference library's build.
    seen: dict[str, TreeDownloadAsset] = {}
    for idx, tid in enumerate(tree_ids):
        for asset in trees.tree_download_assets(
            tid,
            build if build in trees.BUILDS else None,
            library,
            use_panel=(idx > 0 or params.pos_file is None),
        ):
            seen.setdefault(asset.url, asset)
    return list(seen.values())


def _yleaf_files(params: LineageYParams) -> list[tuple[str, Path]]:
    return [(asset.url, asset.archive) for asset in _yleaf_assets(params)]


def _mt_files(params: LineageMtParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core import haplogrep_trees

    params = with_config_defaults(params)
    library = haplogrep_trees.reference_library_for(params.ref)
    files: list[tuple[str, Path]] = []
    if params.closest is not None:
        from wgsextract_cli.core import mitoleaf

        files.append((mitoleaf.URL, mitoleaf.table_path(Path(library))))
    if params.tree_file is not None:
        return files
    for tid in haplogrep_trees.selected_tree_ids(params.tree):
        if tid not in haplogrep_trees.MANIFEST["trees"]:
            continue
        tree = haplogrep_trees.tree_location(tid, library)
        meta = haplogrep_trees.MANIFEST["trees"][tree.id]
        files.append((meta["url"], haplogrep_trees.tree_archive_path(tree)))
    return files


def _ancestry_reference_files(
    params: AncestryAdmixtureParams,
) -> list[tuple[str, Path]]:
    from wgsextract_cli.core import ancestry_reference

    library = ancestry_reference.library_for(str(params.ref) if params.ref else None)
    files = [
        (ancestry_reference.URL, ancestry_reference.path(library)),
        (ancestry_reference.REGIONS_URL, ancestry_reference.regions_path(library)),
    ]
    if params.paint:
        from wgsextract_cli.core.raw.reader import is_cfasta_path
        from wgsextract_cli.core.variant_files import is_vcf_path

        input_str = str(params.input) if params.input else ""
        lower = input_str.lower()
        is_chip_input = not input_str or (
            not lower.endswith((".bam", ".cram", ".sam"))
            and not is_cfasta_path(input_str)
            and not is_vcf_path(input_str)
        )
        if is_chip_input:
            files += [
                (
                    ancestry_reference.PAINTING_URL,
                    ancestry_reference.painting_path(library),
                ),
            ]
    return files


def _pgs_reference_files(params: HealthPgsParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core import ancestry_reference, pgs_reference

    ref = str(params.ref) if params.ref else None
    return [
        (pgs_reference.URL, pgs_reference.path(pgs_reference.library_for(ref))),
        (
            ancestry_reference.URL,
            ancestry_reference.path(ancestry_reference.library_for(ref)),
        ),
    ]


def _pgs_needs_calibration(
    params: HealthPgsParams, *, will_refresh: bool = False
) -> bool | None:
    from wgsextract_cli.core.pgs_reference import needs_calibration_reference_for

    return needs_calibration_reference_for(
        build=params.build or "GRCh38",
        scoring_file=params.scoring_file,
        pgs_id=params.pgs_id,
        pgs_ids=params.pgs_ids,
        trait=params.trait,
        outdir=params.outdir,
        input_path=params.input,
        will_refresh=will_refresh,
    )


def _microarray_reference_files(
    params: MicroarrayMakeParams,
) -> list[tuple[str, Path]]:
    from wgsextract_cli.core import aadr_resources
    from wgsextract_cli.core.microarray.aadr import aadr_panel
    from wgsextract_cli.core.ref_library.resolver import library_roots

    raw_formats = params.formats
    if not raw_formats:
        return []
    keys = [key.strip() for key in raw_formats.split(",") if key.strip()]
    aadr_panels = [panel for key in keys if (panel := aadr_panel(key))]
    if not aadr_panels:
        return []
    roots = library_roots(params.ref)
    files: list[tuple[str, Path]] = []
    if any(panel != "2m" for panel in aadr_panels):
        ho_root = aadr_resources.resolve_aadr_resource_root(roots, "1240k")
        if ho_root:
            files.append(
                (
                    aadr_resources.AADR_ARCHIVE_URL,
                    aadr_resources.aadr_ho_1240k_path(ho_root),
                )
            )
    if "2m" in aadr_panels:
        two_m_root = aadr_resources.resolve_aadr_resource_root(roots, "2m")
        if two_m_root:
            gz = aadr_resources.aadr_2m_path(two_m_root)
            legacy = aadr_resources.aadr_legacy_2m_path(two_m_root)
            target = gz if gz.is_file() or not legacy.is_file() else legacy
            files.append((aadr_resources.AADR_ARCHIVE_URL, target))
    return files


def analysis_reference_files(params: Params) -> list[tuple[str, Path]]:
    """Resolve the ancestry, PGS, and microarray AADR reference files an analysis may read."""
    if params.COMMAND == "ancestry admixture":
        return _ancestry_reference_files(cast("AncestryAdmixtureParams", params))
    if params.COMMAND == "health pgs":
        pgs_params = cast("HealthPgsParams", params)
        if (
            _pgs_needs_calibration(pgs_params, will_refresh=pgs_params.download is True)
            is not False
        ):
            return _pgs_reference_files(pgs_params)
    if params.COMMAND == "microarray make":
        return _microarray_reference_files(cast("MicroarrayMakeParams", params))
    return []


def analysis_files(params: Params) -> list[tuple[str, Path]]:
    if params.COMMAND == "ancestry admixture":
        return _ancestry_reference_files(
            with_config_defaults(cast("AncestryAdmixtureParams", params))
        )
    if params.COMMAND == "lineage mt":
        return _mt_files(cast("LineageMtParams", params))
    if params.COMMAND == "lineage y":
        return _yleaf_files(cast("LineageYParams", params))
    if params.COMMAND != "health pgs":
        return []
    from wgsextract_cli.core import pgs
    from wgsextract_cli.core.pgs_reference import select_pgs_ids

    pgs_params = with_config_defaults(cast("HealthPgsParams", params))
    files = []
    if not pgs_params.scoring_file:
        ids = select_pgs_ids(
            pgs_id=pgs_params.pgs_id,
            pgs_ids=pgs_params.pgs_ids,
            trait=pgs_params.trait,
            strict=False,
        )
        if not ids:
            return []
        folder = (pgs_params.outdir or pgs_params.input.parent) / "pgs_catalog"
        effective_build = pgs_params.build
        if effective_build is None:
            from wgsextract_cli.core.pgs_inputs import resolve_pgs_input_build
            from wgsextract_cli.core.raw.reader import is_cfasta_path
            from wgsextract_cli.core.variant_files import is_vcf_path

            try:
                is_cfasta = is_cfasta_path(pgs_params.input)
                effective_build = resolve_pgs_input_build(
                    pgs_params.input,
                    pgs_params.build,
                    is_cfasta=is_cfasta,
                    is_microarray=not is_cfasta and not is_vcf_path(pgs_params.input),
                )
            except Exception:
                effective_build = "GRCh38"
        for id in ids:
            files.extend(
                [
                    (f"{pgs.CATALOG_ORIGIN}/rest/score/{id}/", folder / f"{id}.json"),
                    # The Catalog supplies the actual weights filename at run time.
                    (
                        f"{pgs.WEIGHTS_ROOT}/{id}/",
                        folder / f"{id}_{effective_build}.txt.gz",
                    ),
                ]
            )
    if _pgs_needs_calibration(pgs_params, will_refresh=True) is not False:
        files.extend(_pgs_reference_files(pgs_params))
    return files


def analysis_transfer_size(
    params: Params, files: list[tuple[str, Path]], sizes: dict[str, int]
) -> int | None:
    if params.COMMAND == "lineage mt":
        from wgsextract_cli.core import haplogrep_trees

        mt_params = with_config_defaults(cast("LineageMtParams", params))
        total = 0
        if mt_params.closest is not None:
            from wgsextract_cli.core import mitoleaf

            total += mitoleaf.SIZE
        if mt_params.tree_file is not None:
            return total or None
        tree_ids = haplogrep_trees.selected_tree_ids(mt_params.tree)
        for tree_id in tree_ids:
            if tree_id not in haplogrep_trees.MANIFEST["trees"]:
                continue
            size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
            if type(size) is not int or size <= 0:
                return None
            total += size
        return total if 0 < total <= MAX_SAFE_INT else None
    if params.COMMAND == "lineage y":
        known: dict[str, int] = {
            asset.url: asset.size
            for asset in _yleaf_assets(cast("LineageYParams", params))
            if asset.size is not None
        }
        total = 0
        for url in dict.fromkeys(source for source, _ in files):
            value = known.get(url) or sizes.get(url)
            if type(value) is not int or value <= 0:
                return None
            total += value
        return total if 0 < total <= MAX_SAFE_INT else None
    candidates: dict[Path, set[str]] = {}
    for source, target in files:
        candidates.setdefault(target, set()).add(source)
    pinned = _pinned_sizes()
    total = 0
    for urls in candidates.values():
        size = transfer_bytes(urls, sizes) or transfer_bytes(urls, pinned)
        if size is None:
            return None
        total += size
    return total if 0 < total <= MAX_SAFE_INT else None


def _pinned_sizes() -> dict[str, int]:
    """Sizes the code pins for analysis downloads the mirror manifest lacks."""
    from wgsextract_cli.core import ancestry_reference, pgs_reference

    return {
        **ancestry_reference.APPROX_DOWNLOAD_SIZES,
        pgs_reference.URL: pgs_reference.SIZE,
    }


def analysis_licences(params: Params) -> list[str]:
    if params.COMMAND == "ancestry admixture":
        from wgsextract_cli.core import ancestry_reference

        return [ancestry_reference.SOURCE]
    if params.COMMAND == "health pgs":
        from wgsextract_cli.core import ancestry_reference, pgs

        pgs_params = with_config_defaults(cast("HealthPgsParams", params))
        terms = (
            []
            if pgs_params.scoring_file
            else [pgs.CATALOG_DEFAULT_LICENSE, _PGS_SCORE_TERMS]
        )
        if _pgs_needs_calibration(pgs_params, will_refresh=True) is not False:
            terms.append(ancestry_reference.SOURCE)
        return terms
    if params.COMMAND == "lineage mt":
        from wgsextract_cli.core import haplogrep_trees

        mt_params = with_config_defaults(cast("LineageMtParams", params))
        licences: list[str] = []
        if mt_params.closest is not None:
            from wgsextract_cli.core import mitoleaf

            licences.append(mitoleaf.CREDIT)
        if mt_params.tree_file is not None:
            return licences
        for tree_id in haplogrep_trees.selected_tree_ids(mt_params.tree):
            if tree_id not in haplogrep_trees.MANIFEST["trees"]:
                continue
            entry = haplogrep_trees.MANIFEST["trees"].get(tree_id, {})
            licence = entry.get("license")
            licences.append(str(licence) if licence else "licence: see source")
        return list(dict.fromkeys(licences))
    if params.COMMAND == "lineage y":
        y_params: Any = params
        return list(
            dict.fromkeys(
                licence
                for asset in _yleaf_assets(y_params)
                for licence in asset.licenses
            )
        )
    return []
