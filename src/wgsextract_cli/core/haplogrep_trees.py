"""Pinned Haplogrep 3 phylogenetic trees, downloaded and verified on first use.

Haplogrep 3 ships without trees and installs them into its own folder. Instead,
the pinned upstream tree archives in ``haplogrep_trees.json`` are verified into
the reference library, and each run points Haplogrep at one through a private
configuration file, so the Pixi environment is never modified.
"""

import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Iterator, Mapping, Sequence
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
_TREE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Called on every run, after the selected trees.
ALWAYS_TREES: tuple[str, ...] = tuple(MANIFEST["always"])


@dataclass(frozen=True)
class HaplogrepTree:
    id: str
    version: str
    name: str
    path: Path
    haplogrep_id: str | None = None
    files: tuple[tuple[str, Path], ...] = ()

    @property
    def spec(self) -> str:
        """The ``id@version`` Haplogrep's ``--tree`` takes."""
        return f"{self.haplogrep_id or self.id}@{self.version}"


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


def configured_mt_trees() -> dict[str, dict[str, Any]]:
    """config.toml's ``mt_trees`` table."""
    from wgsextract_cli.core.config import settings

    trees = settings.get("mt_trees") or {}
    if not isinstance(trees, Mapping):
        raise WGSExtractError("config.toml [mt_trees]: must be a TOML table of trees.")
    result: dict[str, dict[str, Any]] = {}
    for tree_id, entry in trees.items():
        if not isinstance(tree_id, str) or not _TREE_ID_RE.match(tree_id):
            raise WGSExtractError(f"config.toml [mt_trees.{tree_id}]: invalid tree id.")
        if tree_id in MANIFEST["trees"]:
            raise WGSExtractError(
                f"config.toml [mt_trees.{tree_id}]: cannot override built-in "
                f"Haplogrep tree {tree_id!r}."
            )
        if not isinstance(entry, Mapping):
            raise WGSExtractError(
                f"config.toml [mt_trees.{tree_id}]: must be a TOML table."
            )
        result[tree_id] = dict(entry)
    return result


def available_tree_ids() -> tuple[str, ...]:
    """Built-in and config.toml ``[mt_trees.<id>]`` Haplogrep tree ids."""
    return (*TREE_IDS, *configured_mt_trees())


def _origin_config(section: str) -> Path:
    """The config file that set ``section`` (walking up dotted keys)."""
    from wgsextract_cli.core.config import get_config_path, setting_origins

    origins = setting_origins()
    key = section
    while key:
        if key in origins:
            return origins[key]
        key, _, _ = key.rpartition(".")
    return get_config_path()


def _resolve_config_path(raw: str, *, setting_key: str) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    return _origin_config(setting_key).parent / path


def _load_tree_yaml(
    source: Path,
    *,
    where: str,
    config_id: str | None = None,
    name_override: str | None = None,
    version_override: str | None = None,
) -> HaplogrepTree:
    """Validate and load a Haplogrep 3 ``tree.yaml`` (or folder containing it)."""
    from wgsextract_cli.core import online_only, read_scope

    tree_yaml = (source / "tree.yaml") if source.is_dir() else source
    if not read_scope.may_follow(tree_yaml):
        raise WGSExtractError(
            f"{where}: Haplogrep tree file is outside allowed paths: {tree_yaml}"
        )
    if not tree_yaml.is_file():
        raise WGSExtractError(f"{where}: Haplogrep tree file not found: {tree_yaml}")
    import yaml

    try:
        with online_only.reference_read(tree_yaml):
            data = yaml.safe_load(tree_yaml.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise WGSExtractError(
            f"{where}: cannot read Haplogrep tree YAML {tree_yaml}: {error}"
        ) from error
    if not isinstance(data, Mapping):
        raise WGSExtractError(
            f"{where}: Haplogrep tree YAML {tree_yaml} must be a mapping."
        )
    hap_id = str(data.get("id") or "").strip()
    yaml_version = str(data.get("version") or "").strip()
    if not hap_id or not yaml_version:
        raise WGSExtractError(
            f"{where}: {tree_yaml} must define non-empty 'id' and 'version'."
        )
    if version_override is not None and version_override != yaml_version:
        raise WGSExtractError(
            f"{where}: version {version_override!r} does not match "
            f"{tree_yaml}'s version {yaml_version!r}."
        )
    resolved_yaml = tree_yaml.resolve()
    root = resolved_yaml.parent
    bundle_files: list[tuple[str, Path]] = [("yaml", resolved_yaml)]
    for key in ("tree", "weights", "fasta"):
        rel = str(data.get(key) or "").strip()
        if not rel:
            raise WGSExtractError(
                f"{where}: {tree_yaml} is missing required key {key!r}."
            )
        target = (root / rel) if not Path(rel).is_absolute() else Path(rel)
        if not read_scope.may_follow(target):
            raise WGSExtractError(
                f"{where}: {tree_yaml} references {key} outside allowed paths: {target}"
            )
        if not target.is_file():
            raise WGSExtractError(
                f"{where}: {tree_yaml} references missing {key} file: {target}"
            )
        bundle_files.append((key, target.resolve()))
    for opt_key in ("alignmentRules", "gff", "aacTable"):
        opt_rel = str(data.get(opt_key) or "").strip()
        if not opt_rel:
            continue
        opt_target = (
            (root / opt_rel) if not Path(opt_rel).is_absolute() else Path(opt_rel)
        )
        if not read_scope.may_follow(opt_target):
            raise WGSExtractError(
                f"{where}: {tree_yaml} references {opt_key} outside allowed paths: {opt_target}"
            )
        if not opt_target.is_file():
            if opt_key == "alignmentRules":
                raise WGSExtractError(
                    f"{where}: {tree_yaml} references missing alignmentRules file: {opt_target}"
                )
            continue
        bundle_files.append((opt_key, opt_target.resolve()))
    tree_id = config_id or hap_id
    name = name_override or str(data.get("name") or tree_id).strip() or tree_id
    return HaplogrepTree(
        id=tree_id,
        version=yaml_version,
        name=name,
        path=tree_yaml.resolve(),
        haplogrep_id=hap_id,
        files=tuple(bundle_files),
    )


def custom_tree_spec(tree_id: str) -> HaplogrepTree:
    """Resolve and validate a ``[mt_trees.<id>]`` entry from config.toml."""
    entries = configured_mt_trees()
    if tree_id not in entries:
        raise WGSExtractError(
            f"Unknown Haplogrep tree {tree_id!r}; choose one of "
            f"{', '.join(available_tree_ids())}, or add a [mt_trees.{tree_id}] "
            "table in config.toml."
        )
    entry = entries[tree_id]
    where = f"config.toml [mt_trees.{tree_id}]"
    raw_tree = entry.get("tree")
    if not isinstance(raw_tree, str) or not raw_tree.strip():
        raise WGSExtractError(
            f"{where}: 'tree' must be a path to a Haplogrep 3 tree.yaml file or folder."
        )
    name_raw = entry.get("name")
    name_override = (
        str(name_raw).strip()
        if isinstance(name_raw, str) and name_raw.strip()
        else None
    )
    ver_raw = entry.get("version")
    version_override = (
        str(ver_raw).strip() if isinstance(ver_raw, str) and ver_raw.strip() else None
    )
    return _load_tree_yaml(
        _resolve_config_path(raw_tree.strip(), setting_key=f"mt_trees.{tree_id}.tree"),
        where=where,
        config_id=tree_id,
        name_override=name_override,
        version_override=version_override,
    )


def file_tree(path: Path) -> HaplogrepTree:
    """Resolve and validate a Haplogrep 3 ``tree.yaml`` passed via ``--tree-file``."""
    return _load_tree_yaml(path.expanduser(), where="--tree-file")


def tree_file_dependencies(source: Path) -> Iterator[Path]:
    """Yield ``tree.yaml`` and all bundle paths it references for server scope checks."""
    expanded = source.expanduser()
    tree_yaml = (expanded / "tree.yaml") if expanded.is_dir() else expanded
    yield tree_yaml
    if not tree_yaml.is_file():
        return
    try:
        import yaml

        from wgsextract_cli.core import online_only

        with online_only.reference_read(tree_yaml):
            data = yaml.safe_load(tree_yaml.read_text(encoding="utf-8"))
    except (OSError, ImportError, Exception):
        return
    if not isinstance(data, Mapping):
        return
    root = tree_yaml.resolve().parent
    for key in ("tree", "weights", "fasta", "alignmentRules", "gff", "aacTable"):
        rel = str(data.get(key) or "").strip()
        if not rel:
            continue
        yield (root / rel) if not Path(rel).is_absolute() else Path(rel)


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


def configured_tree_step() -> tuple[str, dict[str, str]]:
    """``(spec, inputs)`` for the tree(s) a run without ``--tree`` uses,
    fingerprinting every local custom bundle file in ``inputs`` so edits or
    same-version bundle swaps invalidate cached workflow steps."""
    from wgsextract_cli.core.config import settings

    tree_ids = selected_tree_ids(str(settings.get("haplogrep_tree") or ""))
    specs: list[str] = []
    inputs: dict[str, str] = {}
    custom = configured_mt_trees()
    for tid in tree_ids:
        if tid in MANIFEST["trees"]:
            specs.append(f"{tid}@{MANIFEST['trees'][tid].get('version', '')}")
        elif tid in custom:
            try:
                tree = custom_tree_spec(tid)
            except WGSExtractError:
                specs.append(f"{tid}@{custom[tid].get('version', '')}")
            else:
                specs.append(tree.spec)
                for role, path in tree.files:
                    inputs[f"mt_tree.{tid}.{role}"] = str(path)
        else:
            specs.append(f"{tid}@")
    return ",".join(specs), inputs


def configured_tree_spec() -> str:
    """``id@version`` of the trees a run without --tree calls: config.toml's
    haplogrep_tree, else the default, and those every run calls, at each tree's
    pinned version."""
    spec, _ = configured_tree_step()
    return spec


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
    return HaplogrepTree(
        tree_id,
        version,
        str(meta["name"]),
        root / "tree.yaml",
        haplogrep_id=meta.get("haplogrep_id"),
    )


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
    """The pinned or custom tree, downloaded into the reference library if built-in and missing."""
    if tree_id not in MANIFEST["trees"]:
        return custom_tree_spec(tree_id)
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
