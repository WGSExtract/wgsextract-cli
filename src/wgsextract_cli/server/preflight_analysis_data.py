"""Cheap, offline availability checks; each runner still verifies asset content."""

from pathlib import Path
from typing import Any

from wgsextract_cli.api._params import Params, with_config_defaults
from wgsextract_cli.api._specs.lineage import MtHaplogroupParams, YHaplogroupParams
from wgsextract_cli.api._specs.microarray import MicroarrayParams
from wgsextract_cli.core import haplogrep_trees, read_scope
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.microarray.targets import HG38_TO_HG19_CHAIN
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.utils import WGSExtractError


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


def _yleaf_missing(params: YHaplogroupParams, build: str | None) -> list[str]:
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
            return [f"{tree} positions for {build}"]
        names = [
            "custom Y tree file"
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
            names.append("Yleaf prediction tables")
        return list(dict.fromkeys(names))
    meta = trees.tree_metadata(tree)
    missing = []
    if not _cached(root, archives["hg_prediction_tables"]["files"]):
        missing.append(
            f"Yleaf prediction tables ({archives['hg_prediction_tables']['url']})"
        )
    if meta["data"] == "modules":
        for module, asset in meta["modules"].items():
            if (module == "tree" or use_panel) and not _cached(
                trees.module_root(tree, module, library), asset["files"]
            ):
                missing.append(f"{tree} {module} ({asset['url']})")
    elif build in ("hg19", "hg38", "t2t") and not _cached(
        root, archives[build]["files"]
    ):
        missing.append(f"Yleaf {build} tables ({archives[build]['url']})")
    return missing


def missing_analysis_data(params: Params, build: str | None) -> str | None:
    """Name prerequisites that can be detected without opening sample reads."""
    if isinstance(params, MtHaplogroupParams):
        selected = with_config_defaults(params, only={"tree", "ref"})
        ref = selected.ref
        tree = haplogrep_trees.tree_location(
            selected.tree or haplogrep_trees.DEFAULT_TREE,
            resolve_reference_library(ref if ref and ref.is_dir() else None),
        )
        meta = haplogrep_trees.MANIFEST["trees"][tree.id]
        if not _cached(tree.path.parent, meta["files"]):
            return f"Haplogrep tree {tree.spec} ({meta['url']})"
    elif isinstance(params, YHaplogroupParams):
        y_params = with_config_defaults(params, only={"tree"})
        try:
            missing = _yleaf_missing(y_params, build)
        except WGSExtractError as error:
            return str(error)
        if missing:
            return ", ".join(missing)
    elif isinstance(params, MicroarrayParams) and build == "hg38":
        from wgsextract_cli.core.microarray.aadr import aadr_panel

        if any(aadr_panel(key) is None for key in params.formats.split(",")):
            roots = library_roots(params.ref)
            resource = HG38_TO_HG19_CHAIN
            if not any(
                _present(Path(folder, sub, resource.name))
                for folder in (roots.beside_fasta, roots.root)
                if folder
                for sub in ("", *DOWNLOAD_DIRS, "microarray")
            ):
                return f"{resource.name} ({resource.urls[0]})"
    return None
