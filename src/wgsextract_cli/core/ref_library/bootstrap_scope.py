"""Scope checks and layout normalization for reference-library bootstrap."""

from __future__ import annotations

import contextlib
import filecmp
import hashlib
import logging
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME, BOOTSTRAP_VERSION
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.liftover_chains import CHAINS
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.ref_library.download_manifest import manifest_path
from wgsextract_cli.core.ref_library.layout import DOWNLOAD_DIRS, LEGACY_DOWNLOADS_DIR
from wgsextract_cli.core.results import manifest_path_for
from wgsextract_cli.core.utils import WGSExtractError

BOOTSTRAP_MARKER_PREFIX = ".bootstrap-"
# Libraries extracted before the marker existed: files spread across the
# archive, so an interrupted extraction is not taken for a finished one, and
# that no command deletes (unlike genomes/*_ncnt.csv, removed with a genome).
LEGACY_BOOTSTRAP_SENTINELS = (
    "chm13v2-grch38.chain",
    "hg19-chm13v2.chain",
    "microarray/raw_file_templates/head/MyHeritage_V2.csv",
    "xgen_plus_spikein.GRCh38num.bed",
)
BOOTSTRAP_SUPPORT_SENTINELS = (
    "chm13v2-grch38.chain.gz",
    "hg19-chm13v2.chain.gz",
    "microarray/raw_file_templates/head/MyHeritage_V2.csv",
    "xgen_plus_spikein.GRCh38num.bed",
)
PLOIDY_FILENAMES = ("ploidy_hg19.txt", "ploidy_hg38.txt")
_ARCHIVE_LEFTOVERS = ("", ".partial", ".partial.segments", ".partial.source")

# Bootstrap files and subtrees whose content legitimately updates between
# bootstrap releases (e.g. v0.4.0 -> v1.0.0) and should replace the older copy
# on flatten: the README, manifest, liftOver chains, templates and all-sites VCFs.
BOOTSTRAP_REPLACE_FILES = frozenset(
    {"00README.txt", "bootstrap_manifest.json", *(c.name for c in CHAINS.values())}
)
BOOTSTRAP_REPLACE_PREFIXES = (
    "microarray/raw_file_templates/",
    "microarray/all_sites/",
)
_BOOTSTRAP_REPLACE_FILES = BOOTSTRAP_REPLACE_FILES
_BOOTSTRAP_REPLACE_PREFIXES = BOOTSTRAP_REPLACE_PREFIXES


def bootstrap_guarded_paths(library: Path) -> Iterator[Path]:
    """Every read/write destination ``data get bootstrap`` may touch in ``library``."""
    archive = library / BOOTSTRAP_FILENAME
    for suffix in _ARCHIVE_LEFTOVERS:
        yield Path(f"{archive}{suffix}")
    yield manifest_path(archive)
    yield library / f"{BOOTSTRAP_MARKER_PREFIX}{BOOTSTRAP_VERSION}"
    from wgsextract_cli.core.data_catalog import data_pack_update

    remote_bootstrap = data_pack_update(
        "bootstrap", None, bundled_version=BOOTSTRAP_VERSION, reflib_dir=library
    )
    effective_ver = remote_bootstrap.get("availableVersion")
    if isinstance(effective_ver, str) and effective_ver != BOOTSTRAP_VERSION:
        yield library / f"{BOOTSTRAP_MARKER_PREFIX}{effective_ver}"
    for name in PLOIDY_FILENAMES:
        yield library / name

    for chain in CHAINS.values():
        yield library / chain.name
    yield library / "bootstrap_manifest.json"
    for sub in (*DOWNLOAD_DIRS, "microarray"):
        yield library / sub
    yield library / "microarray" / "all_sites"

    yield library / "reference"
    yield library / LEGACY_DOWNLOADS_DIR
    yield library / "00README.txt"
    yield library / "microarray" / "raw_file_templates"
    yield library / "genomes"
    yield library / "manifests"
    yield manifest_path_for(library / "bootstrap")
    for name in (*LEGACY_BOOTSTRAP_SENTINELS, *BOOTSTRAP_SUPPORT_SENTINELS):
        yield library / name
    for chain in CHAINS.values():
        if chain.legacy_name is not None:
            yield library / chain.legacy_name

    if not library.is_dir():
        return
    yield from sorted(library.glob(f"{BOOTSTRAP_MARKER_PREFIX}*"))
    nested = library / "reference"
    if nested.is_dir() and not nested.is_symlink():
        for current_dir, dirs, files in os.walk(nested, followlinks=False):
            current = Path(current_dir)
            for name in (*dirs, *files):
                source = current / name
                yield source
                yield library / source.relative_to(nested)
    templates = library / "microarray" / "raw_file_templates"
    if templates.is_dir() and not templates.is_symlink():
        for current_dir, dirs, files in os.walk(templates, followlinks=False):
            current = Path(current_dir)
            for name in (*dirs, *files):
                yield current / name


def require_bootstrap_scope(library: str | Path) -> None:
    """Refuse bootstrap before reading or writing anything outside ``read_scope``."""
    root = Path(library)
    if not read_scope.may_follow(root):
        raise WGSExtractError(
            f"Reference library {root} is outside the allowed folders."
        )
    for path in bootstrap_guarded_paths(root):
        if not read_scope.may_follow(path):
            raise WGSExtractError(
                f"Bootstrap path {path} is outside the allowed folders."
            )


def normalize_bootstrap_layout(reflib_dir: str) -> None:
    if not read_scope.may_follow(reflib_dir):
        raise WGSExtractError(
            f"Reference library {reflib_dir} is outside the allowed folders."
        )
    nested = Path(reflib_dir, "reference")
    if not read_scope.may_follow(nested):
        raise WGSExtractError(
            f"Bootstrap normalization folder {nested} is outside the allowed folders."
        )
    if nested.is_dir() and not nested.is_symlink():
        _merge_directory(
            str(nested),
            reflib_dir,
            replace_files=_BOOTSTRAP_REPLACE_FILES,
            replace_prefixes=_BOOTSTRAP_REPLACE_PREFIXES,
        )
        _remove_empty_directories(str(nested))
        if nested.is_dir() and not os.listdir(nested):
            nested.rmdir()
    _remove_macos_metadata(reflib_dir)
    for chain in CHAINS.values():
        if chain.legacy_name is None:
            continue
        obsolete = Path(reflib_dir, chain.legacy_name)
        replacement = Path(reflib_dir, chain.name)
        if (
            read_scope.may_follow(obsolete)
            and obsolete.is_file()
            and not obsolete.is_symlink()
            and _matches_pinned_sha256(replacement, chain.sha256)
        ):
            with contextlib.suppress(OSError):
                obsolete.unlink()
    # The archive still carries an empty ref/; downloads now go in downloads/.
    legacy = Path(reflib_dir, LEGACY_DOWNLOADS_DIR)
    if (
        read_scope.may_follow(legacy)
        and legacy.is_dir()
        and not legacy.is_symlink()
        and not os.listdir(legacy)
    ):
        with contextlib.suppress(OSError):  # something was just written there
            legacy.rmdir()


def _matches_pinned_sha256(path: Path, expected_sha256: str) -> bool:
    if not read_scope.may_follow(path) or path.is_symlink() or not path.is_file():
        return False
    try:
        with reference_read(path), path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except (OSError, OnlineOnlyError):
        return False
    return digest == expected_sha256


def _merge_directory(
    src: str,
    dst: str,
    *,
    replace_files: frozenset[str] = frozenset(),
    replace_prefixes: tuple[str, ...] = (),
    _rel: str = "",
) -> None:
    Path(dst).mkdir(parents=True, exist_ok=True)
    for name in os.listdir(src):
        source = str(Path(src, name))
        if name.startswith("._") or name == ".DS_Store":
            if Path(source).is_symlink() or read_scope.may_follow(source):
                _remove_path(source)
            continue
        rel_path = f"{_rel}/{name}" if _rel else name
        target = str(Path(dst, name))
        if not read_scope.may_follow(source) or not read_scope.may_follow(target):
            raise WGSExtractError(
                f"Bootstrap path {target} is outside the allowed folders."
            )
        if Path(source).is_dir() and not Path(source).is_symlink():
            if Path(target).is_symlink():
                logging.warning(
                    "Leaving bootstrap directory in place; target is a symlink: %s",
                    target,
                )
                continue
            _merge_directory(
                source,
                target,
                replace_files=replace_files,
                replace_prefixes=replace_prefixes,
                _rel=rel_path,
            )
            if not os.listdir(source):
                Path(source).rmdir()
        elif not Path(target).exists() and not Path(target).is_symlink():
            shutil.move(source, target)
        elif (
            (
                rel_path in replace_files
                or any(rel_path.startswith(prefix) for prefix in replace_prefixes)
            )
            and Path(source).is_file()
            and not Path(source).is_symlink()
            and Path(target).is_file()
            and not Path(target).is_symlink()
        ):
            Path(source).replace(target)
        elif (
            Path(source).is_file()
            and not Path(source).is_symlink()
            and Path(target).is_file()
            and not Path(target).is_symlink()
            and filecmp.cmp(source, target, shallow=False)
        ):
            Path(source).unlink()
        else:
            logging.warning("Leaving duplicate bootstrap file in place: %s", source)


def _remove_macos_metadata(root: str) -> None:
    if not read_scope.may_follow(root) or not Path(root).is_dir():
        return
    for current_dir, dirs, files in os.walk(root):
        if not read_scope.may_follow(current_dir):
            dirs.clear()
            continue
        for file_name in files:
            if file_name.startswith("._") or file_name == ".DS_Store":
                target = Path(current_dir, file_name)
                if target.is_symlink() or read_scope.may_follow(target):
                    _remove_path(str(target))
        for directory in list(dirs):
            if directory == "__MACOSX":
                target = Path(current_dir, directory)
                if target.is_symlink() or read_scope.may_follow(target):
                    _remove_path(str(target))
                dirs.remove(directory)


def _remove_empty_directories(root: str) -> None:
    if not Path(root).is_dir():
        return
    for current_dir, _, _ in os.walk(root, topdown=False):
        if current_dir != root and not os.listdir(current_dir):
            Path(current_dir).rmdir()


def _remove_path(path: str) -> None:
    if Path(path).is_dir() and not Path(path).is_symlink():
        shutil.rmtree(path)
    elif Path(path).exists() or Path(path).is_symlink():
        Path(path).unlink()
