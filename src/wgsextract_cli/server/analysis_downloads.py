"""Offline disclosures for analysis runs and retries with a bounded public-data scope."""

from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.ancestry import AncestryAdmixtureParams
from wgsextract_cli.api._specs.health import HealthPgsParams
from wgsextract_cli.api._specs.lineage import LineageMtParams, LineageYParams
from wgsextract_cli.core import online_only

from .catalog_sizes import transfer_bytes

if TYPE_CHECKING:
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

        tree_ids = _split_trees(values.get("tree"), haplogrep_trees.DEFAULT_TREE)
        known = set(haplogrep_trees.available_tree_ids())
        return (
            values.get("tree_file") is None
            and bool(tree_ids)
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


def _yleaf_assets(params: LineageYParams) -> list["TreeDownloadAsset"]:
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
    if params.tree_file is not None:
        return []
    library = haplogrep_trees.reference_library_for(params.ref)
    files: list[tuple[str, Path]] = []
    for tid in _split_trees(params.tree, haplogrep_trees.DEFAULT_TREE):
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


def analysis_reference_files(params: Params) -> list[tuple[str, Path]]:
    """Resolve the ancestry and PGS reference files an analysis may read."""
    if isinstance(params, AncestryAdmixtureParams):
        return _ancestry_reference_files(params)
    if isinstance(params, HealthPgsParams):
        from wgsextract_cli.commands.health.pgs import needs_calibration_reference

        if (
            needs_calibration_reference(params, will_refresh=params.download is True)
            is not False
        ):
            return _pgs_reference_files(params)
    return []


def analysis_files(params: Params) -> list[tuple[str, Path]]:
    if isinstance(params, AncestryAdmixtureParams):
        return _ancestry_reference_files(with_config_defaults(params))
    if isinstance(params, LineageMtParams):
        return _mt_files(params)
    if isinstance(params, LineageYParams):
        return _yleaf_files(params)
    if not isinstance(params, HealthPgsParams):
        return []
    from wgsextract_cli.commands.health.pgs import (
        needs_calibration_reference,
        selected_pgs_ids,
    )
    from wgsextract_cli.core import pgs

    params = with_config_defaults(params)
    files = []
    if not params.scoring_file:
        ids = selected_pgs_ids(params, strict=False)
        if not ids:
            return []
        folder = (params.outdir or params.input.parent) / "pgs_catalog"
        for id in ids:
            files.extend(
                [
                    (f"{pgs.CATALOG_ORIGIN}/rest/score/{id}/", folder / f"{id}.json"),
                    # The Catalog supplies the actual weights filename at run time.
                    (
                        f"{pgs.WEIGHTS_ROOT}/{id}/",
                        folder / f"{id}_{params.build}.txt.gz",
                    ),
                ]
            )
    if needs_calibration_reference(params, will_refresh=True) is not False:
        files.extend(_pgs_reference_files(params))
    return files


def analysis_transfer_size(
    params: Params, files: list[tuple[str, Path]], sizes: dict[str, int]
) -> int | None:
    if isinstance(params, LineageMtParams):
        from wgsextract_cli.core import haplogrep_trees

        params = with_config_defaults(params)
        if params.tree_file is not None:
            return None
        tree_ids = _split_trees(params.tree, haplogrep_trees.DEFAULT_TREE)
        total = 0
        for tree_id in tree_ids:
            if tree_id not in haplogrep_trees.MANIFEST["trees"]:
                continue
            size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
            if type(size) is not int or size <= 0:
                return None
            total += size
        return total or None
    if isinstance(params, LineageYParams):
        known: dict[str, int] = {
            asset.url: asset.size
            for asset in _yleaf_assets(params)
            if asset.size is not None
        }
        total = 0
        for url in dict.fromkeys(source for source, _ in files):
            value = known.get(url) or sizes.get(url)
            if type(value) is not int or value <= 0:
                return None
            total += value
        return total or None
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
    return total or None


def _pinned_sizes() -> dict[str, int]:
    """Sizes the code pins for analysis downloads the mirror manifest lacks."""
    from wgsextract_cli.core import ancestry_reference

    return dict(ancestry_reference.APPROX_DOWNLOAD_SIZES)


def analysis_licences(params: Params) -> list[str]:
    if isinstance(params, AncestryAdmixtureParams):
        from wgsextract_cli.core import ancestry_reference

        return [ancestry_reference.SOURCE]
    if isinstance(params, HealthPgsParams):
        from wgsextract_cli.commands.health.pgs import needs_calibration_reference
        from wgsextract_cli.core import ancestry_reference, pgs

        params = with_config_defaults(params)
        terms = (
            []
            if params.scoring_file
            else [pgs.CATALOG_DEFAULT_LICENSE, _PGS_SCORE_TERMS]
        )
        if needs_calibration_reference(params, will_refresh=True) is not False:
            terms.append(ancestry_reference.SOURCE)
        return terms
    if isinstance(params, LineageMtParams):
        from wgsextract_cli.core import haplogrep_trees

        params = with_config_defaults(params)
        if params.tree_file is not None:
            return []
        licences: list[str] = []
        for tree_id in _split_trees(params.tree, haplogrep_trees.DEFAULT_TREE):
            if tree_id not in haplogrep_trees.MANIFEST["trees"]:
                continue
            entry = haplogrep_trees.MANIFEST["trees"].get(tree_id, {})
            licence = entry.get("license")
            licences.append(str(licence) if licence else "licence: see source")
        return list(dict.fromkeys(licences))
    if isinstance(params, LineageYParams):
        return list(
            dict.fromkeys(
                licence for asset in _yleaf_assets(params) for licence in asset.licenses
            )
        )
    return []
