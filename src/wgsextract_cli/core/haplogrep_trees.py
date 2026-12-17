"""Pinned Haplogrep 3 phylogenetic trees, downloaded and verified on first use.

Haplogrep 3 ships without trees and installs them into its own folder. Instead,
the pinned upstream tree archives in ``haplogrep_trees.json`` are verified into
the reference library, and each run points Haplogrep at one through a private
configuration file, so the Pixi environment is never modified.
"""

import json
import logging
import os
import shutil
import tempfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from wgsextract_cli.core.dev_download_cache import process_umask
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.haplogrep_config import (
    CONFIG_FILENAME as CONFIG_FILENAME,
)
from wgsextract_cli.core.haplogrep_config import (
    write_config as write_config,
)
from wgsextract_cli.core.online_only import reference_sha256
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.policy import require_allowed_haplogrep_tree

MANIFEST: dict[str, Any] = json.loads(
    Path(__file__).with_name("haplogrep_trees.json").read_text(encoding="utf-8")
)
TREE_IDS: tuple[str, ...] = tuple(MANIFEST["trees"])
DEFAULT_TREE: str = MANIFEST["default"]
# Called on every run, after the selected trees.
ALWAYS_TREES: tuple[str, ...] = tuple(MANIFEST["always"])


@dataclass(frozen=True)
class HaplogrepTree:
    id: str
    version: str
    name: str
    path: Path

    @property
    def spec(self) -> str:
        """The ``id@version`` Haplogrep's ``--tree`` takes."""
        return f"{self.id}@{self.version}"


def _verified(root: Path, files: dict[str, Any]) -> bool:
    for name, meta in files.items():
        path = root / name
        if (
            not path.is_file()
            or path.is_symlink()
            or path.stat().st_size != meta["size"]
            or reference_sha256(path) != meta["sha256"]
        ):
            return False
    return True


def _extract(archive: Path, root: Path, files: dict[str, Any]) -> None:
    """Extract only the manifest's regular files; never follow archive paths."""
    with zipfile.ZipFile(archive) as stream:
        seen = set()
        for entry in stream.infolist():
            if entry.is_dir():
                continue
            name = PurePosixPath(entry.filename)
            if (
                entry.filename not in files
                or entry.filename in seen
                or name.is_absolute()
                or ".." in name.parts
                or entry.file_size != files[entry.filename]["size"]
            ):
                raise WGSExtractError("Unexpected file in Haplogrep tree archive.")
            seen.add(entry.filename)
            target = root / entry.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with stream.open(entry) as source, target.open("wb") as dest:
                shutil.copyfileobj(source, dest)
        if seen != set(files):
            raise WGSExtractError("Incomplete Haplogrep tree archive.")
    if not _verified(root, files):
        raise WGSExtractError("Haplogrep tree failed SHA-256 verification.")


def selected_tree_ids(raw: str | None) -> list[str]:
    """The trees a run calls for a comma-separated ``raw`` selection (empty: the
    default tree), primary first. Unknown IDs are kept for the caller to refuse.

    The default tree, when selected, is primary: multi-select UIs sort options
    alphabetically. ``ALWAYS_TREES`` follow the selection they aren't part of."""
    selected = [part.strip() for part in (raw or "").split(",") if part.strip()]
    selected = selected or [DEFAULT_TREE]
    if DEFAULT_TREE in selected:
        selected.insert(0, DEFAULT_TREE)
    return list(dict.fromkeys([*selected, *ALWAYS_TREES]))


def configured_tree_spec() -> str:
    """``id@version`` of the trees a run without --tree calls: config.toml's
    haplogrep_tree, else the default, and those every run calls, at each tree's
    pinned version."""
    from wgsextract_cli.core.config import settings

    tree_ids = selected_tree_ids(str(settings.get("haplogrep_tree") or ""))
    return ",".join(
        f"{tid}@{MANIFEST['trees'].get(tid, {}).get('version', '')}" for tid in tree_ids
    )


def tree_location(tree_id: str, library: str | Path | None = None) -> HaplogrepTree:
    """The pinned tree's cache location, without checking or installing it."""
    meta = MANIFEST["trees"].get(tree_id)
    if meta is None:
        raise WGSExtractError(
            f"Unknown Haplogrep tree {tree_id!r}; choose one of {', '.join(TREE_IDS)}."
        )
    version = str(meta["version"])
    base = Path(library or resolve_reference_library())
    root = base / "haplogrep3" / "trees" / tree_id / version
    return HaplogrepTree(tree_id, version, str(meta["name"]), root / "tree.yaml")


def reference_library_for(ref: Path | None) -> str:
    """Reference library for ``lineage mt``: explicit folder or owning library, else config."""
    from wgsextract_cli.core.ref_library.resolver import library_roots

    roots = library_roots(ref)
    return resolve_reference_library(roots.root)


def tree_archive_path(tree: HaplogrepTree) -> Path:
    """Staging archive path ``ensure_tree`` writes while downloading."""
    return tree.path.parent.parent / f"{tree.id}-{tree.version}.zip"


def ensure_trees(
    tree_ids: Sequence[str], library: str | Path | None = None
) -> list[HaplogrepTree]:
    """Validate and preflight all requested trees atomically before downloading any."""
    unique_ids = list(dict.fromkeys(tree_ids))
    for tree_id in unique_ids:
        tree_location(tree_id, library)
        require_allowed_haplogrep_tree(tree_id)
    return [ensure_tree(tree_id, library) for tree_id in unique_ids]


def ensure_tree(tree_id: str, library: str | Path | None = None) -> HaplogrepTree:
    """The pinned tree, downloaded into the reference library if missing."""
    tree = tree_location(tree_id, library)
    require_allowed_haplogrep_tree(tree_id)
    root = tree.path.parent
    version = tree.version
    meta = MANIFEST["trees"][tree_id]
    files: dict[str, Any] = meta["files"]
    if _verified(root, files):
        return tree
    from wgsextract_cli.core.network_policy import require_download

    require_download(f"Haplogrep tree {tree.spec}")
    root.parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(root.parent / f"{version}.lock")):
        if _verified(root, files):
            return tree
        from wgsextract_cli.core.ref_library.downloads import download_file

        logging.info(f"Downloading Haplogrep tree {tree.spec} ({tree.name})...")
        archive = tree_archive_path(tree)
        try:
            if not download_file(
                meta["url"],
                str(archive),
                expected_sha256=meta["sha256"],
                resolve_release_digest=False,
            ):
                raise WGSExtractError(
                    f"Cannot download the verified Haplogrep tree {tree.spec}. If "
                    "offline, connect once to populate the reference library."
                )
            staging = Path(tempfile.mkdtemp(prefix="unpack-", dir=root.parent))
            try:
                _extract(archive, staging, files)
                # mkdtemp makes 0700; publish readable to a shared library's users.
                if os.name != "nt":
                    os.chmod(staging, 0o777 & ~process_umask())
                shutil.rmtree(root, ignore_errors=True)
                staging.replace(root)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        except (OSError, zipfile.BadZipFile) as error:
            raise WGSExtractError(
                f"Unable to prepare Haplogrep tree {tree.spec}: {error}"
            ) from error
        finally:
            archive.unlink(missing_ok=True)
    return tree
