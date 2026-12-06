"""Offline disclosures for analysis runs and retries with a bounded public-data scope."""

from pathlib import Path

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.lineage import MtHaplogroupParams, YHaplogroupParams
from wgsextract_cli.api._specs.microarray import (
    MicroarrayLiftoverParams,
    MicroarrayParams,
)
from wgsextract_cli.api._specs.qc import QcAncestryParams
from wgsextract_cli.api._specs.score import ScorePgsParams

from .catalog_sizes import transfer_bytes

_UCSC_CHAIN_LICENCE = (
    "UCSC Chain Files: free for non-commercial use by independent researchers "
    "and nonprofit organizations; any other use needs a commercial licence from UCSC"
)
_T2T_CHAIN_LICENCE = (
    "T2T CHM13 v2.0 public assembly liftOver chains (human-pangenomics)"
)


def can_review(op: str, values: dict[str, object]) -> bool:
    if op == "qc/ancestry":
        return True
    if op == "score/pgs":
        return bool(
            values.get("build") == "GRCh38"
            or (
                not values.get("scoring_file")
                and any(values.get(key) for key in ("pgs_id", "pgs_ids", "trait"))
            )
        )
    if op == "lineage/mt-haplogroup":
        from wgsextract_cli.core import haplogrep_trees

        tree = values.get("tree")
        return tree is None or tree in haplogrep_trees.TREE_IDS
    if op == "lineage/y-haplogroup":
        from wgsextract_cli.ydna.yleaf_native import trees

        tree = values.get("tree")
        return values.get("tree_file") is None and (
            tree is None or tree in trees.MANIFEST["trees"]
        )
    if op == "microarray":
        from wgsextract_cli.core.microarray.aadr import aadr_panel

        raw_formats = values.get("formats")
        formats = raw_formats if isinstance(raw_formats, str) and raw_formats else "all"
        return any(aadr_panel(key.strip()) is None for key in formats.split(","))
    if op == "microarray/liftover":
        return bool(
            values.get("input") and values.get("target") and not values.get("targets")
        )
    return False


def _yleaf_files(params: YHaplogroupParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core.builds import canonical_build
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library
    from wgsextract_cli.ydna.yleaf_native import data, trees

    params = with_config_defaults(params)
    if params.tree_file is not None:
        return []
    tree = params.tree or trees.DEFAULT_TREE
    if tree not in trees.MANIFEST["trees"]:
        return []
    library = Path(resolve_reference_library())
    assets = data.manifest()
    archives = assets["archives"]
    root = data.archive_root(assets, library)
    meta = trees.tree_metadata(tree)
    files: list[tuple[str, Path]] = [
        (
            archives["hg_prediction_tables"]["url"],
            root / Path(archives["hg_prediction_tables"]["url"]).name,
        )
    ]
    if meta["data"] == "modules":
        for module, asset in meta["modules"].items():
            if module == "tree" or params.pos_file is None:
                folder = trees.module_root(tree, module, library).parent
                files.append((asset["url"], folder / Path(asset["url"]).name))
    else:
        build = canonical_build(params.build)
        builds = (
            (build,) if build in ("hg19", "hg38", "t2t") else ("hg19", "hg38", "t2t")
        )
        for key in builds:
            url = archives[key]["url"]
            files.append((url, root / Path(url).name))
    return files


def _mt_files(params: MtHaplogroupParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core import haplogrep_trees, read_scope
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library

    params = with_config_defaults(params)
    ref = params.ref
    library = resolve_reference_library(
        ref if ref and read_scope.may_follow(ref) and ref.is_dir() else None
    )
    tree = haplogrep_trees.tree_location(
        params.tree or haplogrep_trees.DEFAULT_TREE, library
    )
    meta = haplogrep_trees.MANIFEST["trees"][tree.id]
    archive = tree.path.parent.parent / f"{tree.id}-{tree.version}.zip"
    return [(meta["url"], archive)]


def _microarray_files(params: MicroarrayParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core.microarray.aadr import aadr_panel
    from wgsextract_cli.core.microarray.targets import (
        HG18_TO_HG19_CHAIN,
        HG19_TO_HG38_CHAIN,
        HG38_TO_HG19_CHAIN,
    )
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library
    from wgsextract_cli.core.ref_library.resolver import library_roots

    params = with_config_defaults(params)
    if not any(aadr_panel(key.strip()) is None for key in params.formats.split(",")):
        return []
    root = Path(resolve_reference_library(library_roots(params.ref).root))
    chains = (HG38_TO_HG19_CHAIN, HG19_TO_HG38_CHAIN, HG18_TO_HG19_CHAIN)
    return [(url, root / chain.name) for chain in chains for url in chain.urls]


def _liftover_files(params: MicroarrayLiftoverParams) -> list[tuple[str, Path]]:
    from wgsextract_cli.core.microarray import raw_liftover_chains
    from wgsextract_cli.core.microarray.targets import ChainSource
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library
    from wgsextract_cli.core.ref_library.resolver import library_roots

    params = with_config_defaults(params)
    if params.targets or not params.input or not params.target:
        return []
    target = raw_liftover_chains.parse_build(params.target, "--target")
    source = (
        raw_liftover_chains.parse_build(params.source_build, "--source-build")
        if params.source_build
        else None
    )
    root = Path(resolve_reference_library(library_roots(params.ref).root))
    seen: list[ChainSource] = []
    sources = (
        (source,)
        if source
        else tuple(b for b in raw_liftover_chains.BUILDS if b != target)
    )
    for start in sources:
        for pairs in raw_liftover_chains.routes(start, target):
            for pair in pairs:
                chain = raw_liftover_chains.CHAINS[pair]
                if chain not in seen:
                    seen.append(chain)
            break
    return [(url, root / chain.name) for chain in seen for url in chain.urls]


def analysis_files(params: Params) -> list[tuple[str, Path]]:
    if isinstance(params, QcAncestryParams):
        from wgsextract_cli.core import ancestry_reference

        params = with_config_defaults(params)
        library = ancestry_reference.library_for(
            str(params.ref) if params.ref else None
        )
        return [(ancestry_reference.URL, ancestry_reference.path(library))]
    if isinstance(params, MtHaplogroupParams):
        return _mt_files(params)
    if isinstance(params, YHaplogroupParams):
        return _yleaf_files(params)
    if isinstance(params, MicroarrayParams):
        return _microarray_files(params)
    if isinstance(params, MicroarrayLiftoverParams):
        return _liftover_files(params)
    if not isinstance(params, ScorePgsParams):
        return []
    from wgsextract_cli.commands.score import (
        needs_calibration_reference,
        selected_pgs_ids,
    )
    from wgsextract_cli.core import ancestry_reference, pgs, pgs_reference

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
    if needs_calibration_reference(params):
        ref = str(params.ref) if params.ref else None
        files.extend(
            [
                (pgs_reference.URL, pgs_reference.path(pgs_reference.library_for(ref))),
                (
                    ancestry_reference.URL,
                    ancestry_reference.path(ancestry_reference.library_for(ref)),
                ),
            ]
        )
    return files


def analysis_transfer_size(
    params: Params, files: list[tuple[str, Path]], sizes: dict[str, int]
) -> int | None:
    if isinstance(params, MtHaplogroupParams):
        from wgsextract_cli.core import haplogrep_trees

        params = with_config_defaults(params)
        tree_id = params.tree or haplogrep_trees.DEFAULT_TREE
        size = haplogrep_trees.MANIFEST["trees"].get(tree_id, {}).get("size")
        return size if type(size) is int and size > 0 else None
    if isinstance(params, YHaplogroupParams):
        from wgsextract_cli.ydna.yleaf_native import data, trees

        params = with_config_defaults(params)
        known: dict[str, int] = {
            asset["url"]: asset["size"]
            for asset in data.manifest()["archives"].values()
            if isinstance(asset.get("size"), int)
        }
        tree = params.tree or trees.DEFAULT_TREE
        if tree in trees.MANIFEST["trees"]:
            for asset in trees.MANIFEST["trees"][tree].get("modules", {}).values():
                if isinstance(asset.get("size"), int):
                    known[asset["url"]] = asset["size"]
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
    total = 0
    for urls in candidates.values():
        size = transfer_bytes(urls, sizes)
        if size is None:
            return None
        total += size
    return total or None


def analysis_licences(params: Params) -> list[str]:
    if isinstance(params, QcAncestryParams):
        from wgsextract_cli.core import ancestry_reference

        return [ancestry_reference.SOURCE]
    if isinstance(params, ScorePgsParams):
        from wgsextract_cli.commands.score import needs_calibration_reference
        from wgsextract_cli.core import ancestry_reference, pgs

        params = with_config_defaults(params)
        terms = [] if params.scoring_file else [pgs.CATALOG_DEFAULT_LICENSE]
        if needs_calibration_reference(params):
            terms.append(ancestry_reference.SOURCE)
        return terms
    if isinstance(params, MtHaplogroupParams):
        from wgsextract_cli.core import haplogrep_trees

        params = with_config_defaults(params)
        tree_id = params.tree or haplogrep_trees.DEFAULT_TREE
        entry = haplogrep_trees.MANIFEST["trees"].get(tree_id, {})
        licence = entry.get("license")
        return [str(licence)] if licence else ["licence: see source"]
    if isinstance(params, YHaplogroupParams):
        from wgsextract_cli.ydna.yleaf_native import trees

        params = with_config_defaults(params)
        tree = params.tree or trees.DEFAULT_TREE
        licence = trees.MANIFEST["trees"].get(tree, {}).get("license")
        return [str(licence)] if licence else []
    if isinstance(params, MicroarrayParams):
        return [_UCSC_CHAIN_LICENCE]
    if isinstance(params, MicroarrayLiftoverParams):
        terms = [_UCSC_CHAIN_LICENCE]
        if (
            params.target
            and "t2t" in params.target.lower()
            or (params.source_build and "t2t" in params.source_build.lower())
        ):
            terms.append(_T2T_CHAIN_LICENCE)
        return terms
    return []
