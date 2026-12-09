"""Cheap, offline availability checks; each runner still verifies asset content."""

from pathlib import Path
from typing import Any, NamedTuple

from wgsextract_cli.api._params import Params
from wgsextract_cli.api._specs.lineage import LineageMtParams, LineageYParams
from wgsextract_cli.api._specs.microarray import MicroarrayParams
from wgsextract_cli.core import haplogrep_trees, online_only, read_scope
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.microarray.targets import HG38_TO_HG19_CHAIN
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS
from wgsextract_cli.core.ref_library.resolver import library_roots
from wgsextract_cli.core.utils import WGSExtractError


class Asset(NamedTuple):
    label: str
    urls: tuple[str, ...] = ()
    cache_root: str | Path | None = None

    def describe(self) -> str:
        return f"{self.label} ({self.urls[0]})" if self.urls else self.label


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


def _yleaf_missing(params: LineageYParams, build: str | None) -> list[Asset]:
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
            )
        )
    if meta["data"] == "modules":
        for module, asset in meta["modules"].items():
            if (module == "tree" or use_panel) and not _cached(
                trees.module_root(tree, module, library), asset["files"]
            ):
                missing.append(Asset(f"{tree} {module}", (asset["url"],), library))
    elif build in ("hg19", "hg38", "t2t") and not _cached(
        root, archives[build]["files"]
    ):
        missing.append(
            Asset(f"Yleaf {build} tables", (archives[build]["url"],), library)
        )
    return missing


def missing_analysis_data(params: Params, build: str | None) -> list[Asset]:
    """Name prerequisites that can be detected without opening sample reads."""
    if isinstance(params, LineageMtParams):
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
            return [Asset(f"Haplogrep tree {tree.spec}", (meta["url"],), library)]
    elif isinstance(params, LineageYParams):
        try:
            return _yleaf_missing(params, build)
        except WGSExtractError as error:
            return [Asset(str(error))]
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
                return [Asset(resource.name, tuple(resource.urls), roots.root)]
    return []
