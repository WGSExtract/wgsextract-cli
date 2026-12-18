# SPDX-License-Identifier: GPL-3.0-or-later
"""The Yleaf Y haplogroup tree registry: each tree's version, license, files
and QC rules.

``trees.json`` lists the built-in trees. Yleaf v4.1.9's data archives carry the
ftdna and isogg trees and their marker tables. The yfull tree comes
as two separately licensed data modules built by ``scripts/build_yfull_tree.py``:
the YFull YTree (CC-BY-4.0) and its YBrowse-derived marker tables (CC-BY-SA).
Each is pinned by SHA-256 and verified into its own reference-library folder
when first needed; the marker module only when a run uses its tables. A
user's own trees come from config.toml ``[y_trees.<id>]`` tables or
``--tree-file`` (see ``custom_trees``).
"""

import json
import logging
import os
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core import online_only, read_scope
from wgsextract_cli.core.dev_download_cache import process_umask
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.policy import resource_license

from . import data as _data
from .data import ensure_data, extract_archive, verified
from .predict import QcRules

_MODULE_POLICY_LICENSES: dict[tuple[str, str], str] = {
    ("yfull", "tree"): "yleaf_yfull_tree",
    ("yfull", "positions"): "yleaf_ybrowse_positions",
    ("theytree", "tree"): "yleaf_theytree",
    ("theytree", "positions"): "yleaf_theytree",
    ("ftdna", "polarity"): "yleaf_ybrowse_positions",
    ("isogg", "polarity"): "yleaf_ybrowse_positions",
}


def _module_license(tree_id: str, module: str, spec: dict[str, Any]) -> str:
    policy_id = _MODULE_POLICY_LICENSES.get((tree_id, module))
    if policy_id is not None:
        return resource_license(policy_id).license
    return str(spec["license"]) if spec.get("license") else ""


Panel = Literal["regular", "ancient"]

BUILDS = ("hg19", "hg38", "t2t")

MANIFEST: dict[str, Any] = json.loads(
    Path(__file__).with_name("trees.json").read_text(encoding="utf-8")
)
TREE_IDS: tuple[str, ...] = tuple(MANIFEST["trees"])
"""The built-in trees."""
DEFAULT_TREE: str = MANIFEST["default"]
QC_PROFILES: tuple[str, ...] = tuple(MANIFEST["qc"])


@dataclass(frozen=True)
class YleafTree:
    id: str
    name: str
    version: str
    date: str
    license: str
    source: str
    tree_file: Path
    positions_files: dict[str, Path]
    """Marker table per build."""
    qc: QcRules
    origin: str
    """Where the marker tables come from: data-module, yleaf-data or custom-tree."""
    root: Path | None = None
    """The folder marker table identifiers are relative to (None: file names)."""
    ancient_files: dict[str, Path] = field(default_factory=dict)
    polarity_file: Path | None = None
    """Separately licensed corrections for an exact upstream marker table."""
    terms: str = ""
    """Where the licence was checked, and what the source's terms say."""
    alternate_ancient_builds: frozenset[str] = frozenset()
    """Builds with a distinct configured ancient panel that need not be fetched."""

    def has_distinct_ancient_panel(self, build: str) -> bool:
        ancient = self.ancient_files.get(build)
        return build in self.alternate_ancient_builds or (
            ancient is not None and ancient != self.positions_files.get(build)
        )

    def positions(self, build: str, ancient: bool = False) -> Path:
        if ancient:
            if build not in self.ancient_files:
                raise WGSExtractError(
                    f"Y tree {self.id!r} has no ancient-DNA {build} marker table; "
                    "run without --ancient, or add one to the tree."
                )
            return self.ancient_files[build]
        if build not in self.positions_files:
            raise WGSExtractError(
                f"Y tree {self.id!r} has no {build} marker table; it covers "
                f"{', '.join(self.positions_files) or 'no build'}."
            )
        return self.positions_files[build]

    def identifier(self, path: Path) -> str:
        """How run.json names a marker table of this tree."""
        if self.root is not None and path.is_relative_to(self.root):
            return path.relative_to(self.root).as_posix()
        return path.name

    @property
    def label(self) -> str:
        return tree_label(self.provenance())

    def provenance(self) -> dict[str, str]:
        record = {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "date": self.date,
            "license": self.license,
            "source": self.source,
        }
        if self.terms:
            record["terms"] = self.terms
        return record


def tree_label(meta: dict[str, Any]) -> str:
    """E.g. ``YFull YTree 14.06.0 (2026-09-22, CC-BY-4.0)``."""
    notes = [meta["date"]] if meta["date"] and meta["date"] != meta["version"] else []
    unknown = meta["license"] == "unspecified"
    notes.append("license unspecified" if unknown else meta["license"])
    return f"{meta['name']} {meta['version']} ({', '.join(notes)})"


def tree_metadata(tree_id: str) -> dict[str, Any]:
    """A built-in tree's trees.json entry."""
    meta: dict[str, Any] | None = MANIFEST["trees"].get(tree_id)
    if meta is None:
        raise WGSExtractError(
            f"Unknown Yleaf tree {tree_id!r}; choose one of {', '.join(TREE_IDS)}."
        )
    return meta


def qc_rules(profile: str, data: Path | None) -> QcRules:
    """``profile``'s QC1 backbone tables in Yleaf's data folder ``data``."""
    if profile == "none":
        return QcRules()
    if data is None:
        raise WGSExtractError(f"Yleaf QC profile {profile!r} requires Yleaf data.")
    rules = MANIFEST["qc"][profile]
    tables = data / "hg_prediction_tables"
    return QcRules(
        backbone=tables / rules["backbone"],
        tables=tables / rules["tables"],
        major_tree_list=rules["major_tree_list"],
        ftdna_rules=rules["ftdna_rules"],
    )


def shared_qc_rules(profile: str, library: Path | None = None) -> QcRules:
    """``qc_rules`` in Yleaf's build-independent tables, downloaded if missing."""
    if profile == "none":
        return QcRules()
    return qc_rules(profile, ensure_data(None, library))


@dataclass(frozen=True)
class TreeDownloadAsset:
    """One pinned archive or data module that ``ensure_tree`` may fetch."""

    label: str
    url: str
    archive: Path
    extract_root: Path
    files: dict[str, Any]
    size: int | None
    licenses: tuple[str, ...] = ()
    legacy_extract_root: Path | None = None


_LEGACY_ARCHIVE_NOTICES: tuple[tuple[str, str, str], ...] = (
    (
        "hg_prediction_tables/yfull_v10_tree.json",
        "{build}/yfull_v10_positions_{build}.txt",
        "YFull YTree 10.01.0: unspecified for the exact legacy snapshot",
    ),
)


def _archive_licenses(
    files: dict[str, Any], *, build: str | None = None
) -> tuple[str, ...]:
    """Notices for registered and legacy datasets present in this shared Yleaf archive."""
    terms: list[str] = []
    for meta in MANIFEST["trees"].values():
        if meta["data"] != "yleaf" or not meta.get("license"):
            continue
        if meta["tree"] in files or (
            build is not None
            and any(
                meta[key].format(build=build) in files
                for key in ("positions", "positions_ancient")
            )
        ):
            terms.append(f"{meta['name']} {meta['version']}: {meta['license']}")
    for tree_path, pos_template, notice in _LEGACY_ARCHIVE_NOTICES:
        if tree_path in files or (
            build is not None and pos_template.format(build=build) in files
        ):
            terms.append(notice)
    return tuple(dict.fromkeys(terms))


def module_root(tree_id: str, module: str, library: Path | None = None) -> Path:
    """Where a built-in tree's data ``module`` lives in the reference library.

    Keyed by the module's SHA-256, so a same-version repack installs beside
    the earlier payload instead of replacing it under a running process.
    """
    spec = tree_metadata(tree_id)["modules"][module]
    key = spec["sha256"]
    base = Path(library or resolve_reference_library())
    return base / "yleaf" / "modules" / str(spec["folder"]) / str(key)


def legacy_module_root(
    tree_id: str, module: str, library: Path | None = None
) -> Path | None:
    """Pre-#2676 version-keyed module folder, checked read-only before re-downloading."""
    if module == "polarity":
        return None
    meta = tree_metadata(tree_id)
    spec = meta["modules"][module]
    base = Path(library or resolve_reference_library())
    return base / "yleaf" / "modules" / str(spec["folder"]) / str(meta["version"])


def usable_module_root(
    tree_id: str, module: str, library: Path | None = None
) -> Path | None:
    """Verified install folder for ``module`` (content-addressed or legacy version folder)."""
    files: dict[str, Any] = tree_metadata(tree_id)["modules"][module]["files"]
    root = module_root(tree_id, module, library)
    if verified(root, files):
        return root
    legacy = legacy_module_root(tree_id, module, library)
    if legacy is not None and _verified_legacy_root(legacy, files):
        return legacy
    return None


def _files_present(root: Path, files: dict[str, Any], *, verify_hash: bool) -> bool:
    for name, meta in files.items():
        path = root / name
        try:
            if (
                not read_scope.may_follow(path)
                or not path.is_file()
                or path.is_symlink()
                or not online_only.may_read(path)
                or path.stat().st_size != meta["size"]
            ):
                return False
            if verify_hash and _data.file_sha256(path) != meta["sha256"]:
                return False
        except OSError:
            return False
    return True


def _verified_legacy_root(legacy: Path, files: dict[str, Any]) -> bool:
    """Single source of truth for legacy version-keyed module verification."""
    return _files_present(legacy, files, verify_hash=True)


def asset_cached(asset: TreeDownloadAsset) -> bool:
    """True when ``asset`` is present in its content-addressed root (cheap size check)
    or in a pre-#2676 legacy version folder matching ``usable_module_root`` verification."""
    if _files_present(asset.extract_root, asset.files, verify_hash=False):
        return True
    return asset.legacy_extract_root is not None and _verified_legacy_root(
        asset.legacy_extract_root, asset.files
    )


def module_archive_path(tree_id: str, module: str, library: Path | None = None) -> Path:
    """Staging archive path ``ensure_module`` writes while downloading."""
    meta = tree_metadata(tree_id)
    spec = meta["modules"][module]
    root = module_root(tree_id, module, library)
    return root.parent / f"{spec['folder']}-{root.name}.tar.gz"


def required_modules(tree_id: str, *, use_panel: bool = True) -> tuple[str, ...]:
    """Built-in module keys that ``ensure_tree`` fetches for ``tree_id``."""
    meta = tree_metadata(tree_id)
    modules = meta.get("modules", {})
    needed: list[str] = []
    if meta["data"] == "modules":
        needed.append("tree")
        if use_panel and "positions" in modules:
            needed.append("positions")
    if use_panel and "polarity" in modules:
        needed.append("polarity")
    return tuple(needed)


def tree_download_assets(
    tree_id: str,
    build: str | None,
    library: Path | None = None,
    *,
    use_panel: bool = True,
) -> list[TreeDownloadAsset]:
    """Pinned archives and modules that ``ensure_tree`` may fetch for a built-in tree.

    When ``build`` is None for a legacy Yleaf archive tree, all supported builds
    are included so offline disclosures cover whichever build the sample uses.
    """
    from .data import archive_root, manifest

    meta = tree_metadata(tree_id)
    modular = meta["data"] == "modules"
    needs_yleaf_qc = not modular or meta.get("qc") != "none"
    base = Path(library or resolve_reference_library())
    assets = manifest()
    archives = assets["archives"]
    data_root = archive_root(assets, base)
    found: list[TreeDownloadAsset] = []
    if needs_yleaf_qc:
        prediction = archives["hg_prediction_tables"]
        found.append(
            TreeDownloadAsset(
                label="Yleaf prediction tables",
                url=str(prediction["url"]),
                archive=data_root / Path(prediction["url"]).name,
                extract_root=data_root,
                files=prediction["files"],
                size=prediction["size"]
                if isinstance(prediction.get("size"), int)
                else None,
                licenses=_archive_licenses(prediction["files"]),
            )
        )
    if not modular:
        builds = (build,) if build in BUILDS else BUILDS
        for key in builds:
            asset = archives[key]
            found.append(
                TreeDownloadAsset(
                    label=f"Yleaf {key} tables",
                    url=str(asset["url"]),
                    archive=data_root / Path(asset["url"]).name,
                    extract_root=data_root,
                    files=asset["files"],
                    size=asset["size"] if isinstance(asset.get("size"), int) else None,
                    licenses=_archive_licenses(asset["files"], build=key),
                )
            )
    for module in required_modules(tree_id, use_panel=use_panel):
        spec = meta["modules"][module]
        licence = _module_license(tree_id, module, spec)
        found.append(
            TreeDownloadAsset(
                label=f"{tree_id} {module}",
                url=str(spec["url"]),
                archive=module_archive_path(tree_id, module, base),
                extract_root=module_root(tree_id, module, base),
                files=spec["files"],
                size=spec["size"] if isinstance(spec.get("size"), int) else None,
                licenses=(licence,) if licence else (),
                legacy_extract_root=legacy_module_root(tree_id, module, base),
            )
        )
    return found


def ensure_module(tree_id: str, module: str, library: Path | None = None) -> Path:
    """A built-in tree's pinned data ``module``, downloaded and verified if missing.

    Each module is a separately licensed download with its own SHA-256 pin and
    folder; its one-line licence notice is logged when it is downloaded.
    """
    meta = tree_metadata(tree_id)
    spec: dict[str, Any] = meta["modules"][module]
    root = module_root(tree_id, module, library)
    label = (
        spec["folder"]
        if module == "polarity"
        else f"{spec['folder']} {meta['version']}"
    )
    files: dict[str, Any] = spec["files"]
    if existing := usable_module_root(tree_id, module, library):
        return existing
    from wgsextract_cli.core.network_policy import require_download

    require_download(f"{tree_id} {module} data")
    root.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(root.parent / f"{root.name}.lock")):
        if existing := usable_module_root(tree_id, module, library):
            return existing
        logging.info(spec["notice"])
        archive = module_archive_path(tree_id, module, library)
        try:
            if not download_file(
                spec["url"],
                str(archive),
                expected_sha256=spec["sha256"],
                resolve_release_digest=False,
            ):
                raise WGSExtractError(
                    f"Cannot download the verified {label} data "
                    "module. If offline, connect once to populate the reference "
                    "library."
                )
            staging = Path(tempfile.mkdtemp(prefix="unpack-", dir=root.parent))
            try:
                extract_archive(archive, staging, files)
                # mkdtemp makes 0700; publish readable to a shared library's users.
                if os.name != "nt":
                    os.chmod(staging, 0o777 & ~process_umask())
                shutil.rmtree(root, ignore_errors=True)
                staging.replace(root)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        except (OSError, tarfile.TarError) as error:
            raise WGSExtractError(
                f"Unable to prepare the {label} data module: {error}"
            ) from error
        finally:
            archive.unlink(missing_ok=True)
    return root


def ensure_tree(
    tree_id: str,
    build: str,
    library: Path | None = None,
    panel: Panel | None = "regular",
) -> YleafTree:
    """The tree and the ``build`` marker tables it needs, downloaded if missing.

    ``tree_id`` is a built-in tree or a config.toml ``[y_trees.<id>]`` entry.
    Only the ``panel`` marker table is needed (None: none, as with
    ``--pos-file``): a custom tree fetches just that table, and a modular
    built-in tree skips its marker module.
    """
    from .custom_trees import check_tree_id, ensure_custom_tree

    if build not in BUILDS:
        raise WGSExtractError(f"Unsupported Yleaf build: {build}")
    check_tree_id(tree_id)
    if tree_id not in MANIFEST["trees"]:
        return ensure_custom_tree(tree_id, build, library, panel)
    meta = tree_metadata(tree_id)
    modular = meta["data"] == "modules"
    needs_yleaf_data = not modular or meta.get("qc") != "none"
    # Modules carry the tree and marker tables; Yleaf's archive supplies QC1's
    # when the tree uses a Yleaf QC profile.
    data = (
        ensure_data(None if modular else build, library) if needs_yleaf_data else None
    )
    resolved_modules = {
        module: ensure_module(tree_id, module, library)
        for module in required_modules(tree_id, use_panel=bool(panel))
    }
    tree_root = resolved_modules["tree"] if modular else data
    assert tree_root is not None
    root: Path | None = resolved_modules.get("positions") if modular else data
    tables = {
        key: {b: root / meta[key].format(build=b) for b in meta["builds"]}
        if root
        else {}
        for key in ("positions", "positions_ancient")
    }
    return YleafTree(
        id=tree_id,
        name=str(meta["name"]),
        version=str(meta["version"]),
        date=str(meta["date"]),
        license=str(meta["license"]),
        source=str(meta["source"]),
        terms=str(meta.get("terms", "")),
        tree_file=tree_root / meta["tree"],
        positions_files=tables["positions"],
        ancient_files=tables["positions_ancient"],
        qc=qc_rules(meta["qc"], data),
        origin="data-module" if modular else "yleaf-data",
        root=root,
        polarity_file=(
            resolved_modules["polarity"] / "polarity.json"
            if "polarity" in resolved_modules
            else None
        ),
    )
