"""The library as a whole: its entries, each entry's files in display order,
and the one-row summary of an entry shown in the library table."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import (
    SINGLETS_FOLDER,
    CatalogFile,
    Entry,
    library_root,
    load_entry,
    load_entry_confined,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import (
    BOOKKEEPING,
    GVCF_SUFFIXES,
    MAIN_ROLES,
    ROLES,
    Origin,
    classify,
    classify_stream,
    classify_subtype,
    generated_origin,
    indexes_of,
    infer_build_from_name,
    is_hidden,
    is_index,
    needs_contents,
    suffix_role,
)
from wgsextract_cli.core.mygenomes.outputs import RECORD_FOLDERS
from wgsextract_cli.core.paths import (
    is_cloud_offline,
    is_cloud_offline_path,
    is_reparse_link,
    same_stat_file,
)
from wgsextract_cli.core.person_photo import detect_person_photo
from wgsextract_cli.core.pinned_folder import PinnedFolder, StagedPathError, pin_folder
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE, SampleWorkspace
from wgsextract_cli.core.utils import WGSExtractError

_MAX_DEPTH = 3
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _has_data(folder: Path) -> bool:
    """Whether an older --genome folder (no catalog yet) holds results itself."""
    if not read_scope.may_follow(folder):
        return False
    try:
        return any(
            not is_hidden(p)
            and read_scope.may_follow(p)
            and p.is_file()
            and classify(p)[0] in MAIN_ROLES
            for p in folder.iterdir()
        )
    except OSError:
        return False


def _is_regular_non_link_child(folder: PinnedFolder, name: str) -> bool:
    try:
        info = folder.lstat(name)
    except OSError:
        return False
    return not is_reparse_link(info) and stat.S_ISREG(info.st_mode)


def _has_data_confined(folder: PinnedFolder) -> bool:
    """No-follow equivalent of ``_has_data`` for an already-pinned directory."""
    try:
        for name in folder.iter_names():
            if name.startswith("."):
                continue
            try:
                info = folder.lstat(name)
            except OSError:
                continue
            if is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
                continue
            role = suffix_role(name)
            if role in MAIN_ROLES:
                return True
            if needs_contents(name) and not is_cloud_offline(info):
                try:
                    fd = folder.open(name, os.O_RDONLY | _NONBLOCK)
                except OSError:
                    continue
                try:
                    stream = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                try:
                    with stream:
                        opened = os.fstat(stream.fileno())
                        if not stat.S_ISREG(opened.st_mode) or not same_stat_file(
                            info, opened
                        ):
                            continue
                        role, _ = classify_stream(stream, name)
                except OSError:
                    continue
                if role in MAIN_ROLES:
                    return True
    except OSError:
        return False
    return False


def entries(
    root: Path | None = None,
    *,
    include_removed: bool = False,
    unreadable: list[Path] | None = None,
    no_follow: bool = False,
) -> list[Entry]:
    """Every entry: a folder with a catalog (or sample workspace), or an older
    --genome folder holding results, at most three folders deep.

    An entry whose catalog can't be read raises, unless ``unreadable`` is
    given: then its folder is added there and the other entries are listed.
    With ``no_follow`` true, root and child directories as well as catalog files
    are traversed strictly without following symbolic links."""
    root = root or library_root()
    found: list[Entry] = []

    if no_follow:
        try:
            root_pinned = pin_folder(root, resolve=False)
        except FileNotFoundError:
            return []
        except StagedPathError:
            raise
        except OSError:
            return []

        def visit_confined(folder: PinnedFolder, prefix: str, depth: int) -> None:
            try:
                names = sorted(
                    name for name in folder.iter_names() if not name.startswith(".")
                )
            except OSError:
                return
            for name in names:
                try:
                    info = folder.lstat(name)
                except OSError:
                    continue
                if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
                    continue
                try:
                    child = folder.child(name)
                except OSError:
                    continue
                with child:
                    entry_id = f"{prefix}/{name}" if prefix else name
                    has_cfg = _is_regular_non_link_child(child, GENOME_CONFIG_NAME)
                    has_ws = _is_regular_non_link_child(child, WORKSPACE_FILE)
                    # Refuse to read a symlinked genome-config.toml without following it.
                    linked_cfg = False
                    if not has_cfg:
                        try:
                            cfg_info = child.lstat(GENOME_CONFIG_NAME)
                            linked_cfg = is_reparse_link(cfg_info) or not stat.S_ISREG(
                                cfg_info.st_mode
                            )
                        except OSError:
                            pass
                    if linked_cfg:
                        continue
                    marked = has_cfg or has_ws
                    if marked or (
                        name != SINGLETS_FOLDER and _has_data_confined(child)
                    ):
                        try:
                            loaded = load_entry_confined(child, entry_id)
                        except (WGSExtractError, StagedPathError):
                            if unreadable is None:
                                raise
                            unreadable.append(child.path)
                            continue
                        if include_removed or not loaded.removed:
                            found.append(loaded)
                    elif depth < _MAX_DEPTH:
                        visit_confined(child, entry_id, depth + 1)

        with root_pinned:
            visit_confined(root_pinned, "", 1)
        return found

    def visit(folder: Path, depth: int) -> None:
        if not read_scope.may_follow(folder):
            return
        try:
            children = sorted(
                p
                for p in folder.iterdir()
                if not is_hidden(p) and read_scope.may_follow(p) and p.is_dir()
            )
        except OSError:
            return
        for child in children:
            entry_id = child.relative_to(root).as_posix()
            config_path = child / GENOME_CONFIG_NAME
            workspace_path = child / WORKSPACE_FILE
            if not read_scope.may_follow(config_path):
                continue
            marked = config_path.is_file() or (
                read_scope.may_follow(workspace_path) and workspace_path.is_file()
            )
            if marked or (child.name != SINGLETS_FOLDER and _has_data(child)):
                try:
                    loaded = load_entry(child, entry_id)
                except WGSExtractError:
                    if unreadable is None:
                        raise
                    unreadable.append(child)
                    continue
                if include_removed or not loaded.removed:
                    found.append(loaded)
            elif depth < _MAX_DEPTH:
                visit(child, depth + 1)

    if read_scope.may_follow(root) and root.is_dir():
        visit(root, 1)
    return found


@dataclass(frozen=True)
class LibraryOrigins:
    """The origin the library's entries give a file today, as the New UI
    Library's effective origin does: a ``[[files]]`` record (``lab`` from any
    catalog wins), a mark the caller holds outside the catalogs (``marked``,
    such as the New UI's own origin marks), an entry's exclusion (``lab``), or
    the nearest entry folder holding it (``generated`` when the entry was made
    here or the file sits in an output folder, else ``lab``). Being in the
    library alone decides nothing."""

    recorded: dict[str, Origin]
    excluded: frozenset[str]
    folders: tuple[tuple[Path, bool], ...]
    marked: Callable[[Path], Origin | None] | None = None

    @classmethod
    def of(
        cls,
        known: Iterable[Entry],
        *,
        marked: Callable[[Path], Origin | None] | None = None,
    ) -> LibraryOrigins:
        recorded: dict[str, Origin] = {}
        excluded: set[str] = set()
        folders: list[tuple[Path, bool]] = []
        for entry in known:
            for f in entry.files:
                key = path_key(f.path)
                if recorded.get(key) != "lab":
                    recorded[key] = f.origin
            excluded.update(path_key(entry.folder / rel) for rel in entry.excluded)
            folders.append((entry.folder.absolute(), bool(entry.created)))
        return cls(recorded, frozenset(excluded), tuple(folders), marked)

    def origin(self, path: Path) -> Origin | None:
        """``path``'s origin from the entries, or None when none covers it."""
        key = path_key(path)
        if key in self.recorded:
            return self.recorded[key]
        if self.marked is not None and (mark := self.marked(path)) is not None:
            return mark
        if key in self.excluded:
            return "lab"
        absolute = path.absolute()
        enclosing = [
            (folder, created)
            for folder, created in self.folders
            if absolute.is_relative_to(folder)
        ]
        if not enclosing:
            return None
        _, created = max(enclosing, key=lambda item: len(item[0].parts))
        return "generated" if created or generated_origin(absolute) else "lab"


@dataclass
class FileView:
    """A file of an entry as listed: catalogued, or found in its folder."""

    file: CatalogFile
    exists: bool
    in_folder: bool
    indexes: list[Path]
    online_only: bool = False

    def to_json(self) -> dict[str, Any]:
        f = self.file
        subtype = classify_subtype(
            f.path, f.role, origin=f.origin, peek=self.exists and not self.online_only
        )
        stats = dict(f.stats)
        if not stats.get("build"):
            if inferred := infer_build_from_name(f.path.name):
                stats["build"] = inferred
        shown: dict[str, Any] = {
            "path": str(f.path),
            "name": f.path.name,
            "role": f.role,
            "subtype": subtype,
            "origin": f.origin,
            "size": f.size,
            "exists": self.exists,
            "in_entry_folder": self.in_folder,
            "user_added": f.user,
            "archive": f.archive,
            "indexes": [str(p) for p in self.indexes],
            "stats": stats,
        }
        if self.online_only:
            shown["online_only"] = True
        return shown


def _folder_files(entry: Entry) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(entry.folder):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and d.lower() not in RECORD_FOLDERS
        )
        if (
            Path(dirpath) != entry.folder
            and (Path(dirpath) / GENOME_CONFIG_NAME).is_file()
        ):
            dirnames[:] = []  # a nested entry's files are its own
            continue
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if name not in BOOKKEEPING and not is_hidden(path):
                yield path


def entry_files(entry: Entry, *, include_hidden: bool = False) -> list[FileView]:
    """The entry's files: lab originals first, then what was made from them;
    within each, reads, alignments, variants, raw data, sequences, others."""
    views: dict[str, FileView] = {}
    hidden_keys: set[str] = set()
    indexes: set[str] = set()
    for f in entry.files:
        key = path_key(f.path)
        if f.hidden and not include_hidden:
            hidden_keys.add(key)
            continue
        try:
            info = f.path.stat()
            exists = stat.S_ISREG(info.st_mode)
        except OSError:
            info = None
            exists = False
        online_only = bool(info is not None and exists and is_cloud_offline(info))
        if exists and info is not None:
            f.size = info.st_size
        views[key] = FileView(
            f,
            exists,
            f.path.is_relative_to(entry.folder),
            [],
            online_only=online_only,
        )
    for path in _folder_files(entry):
        key = path_key(path)
        if is_index(path):
            indexes.add(key)
        elif (
            key not in views and key not in hidden_keys and not entry.is_excluded(path)
        ):
            try:
                info = path.stat()
            except OSError:
                continue
            online_only = is_cloud_offline(info)
            role, archive = classify(path)
            # An entry the catalog made holds only outputs; an older --genome
            # folder may hold the lab's files too.
            origin: Origin = (
                "generated" if entry.created or generated_origin(path) else "lab"
            )
            made = CatalogFile(path, role, origin, size=info.st_size, archive=archive)
            views[key] = FileView(made, True, True, [], online_only=online_only)
    for view in views.values():
        view.indexes = _indexes(view.file.path)
    return sorted(
        views.values(),
        key=lambda v: (
            v.file.origin != "lab",
            ROLES.index(v.file.role),
            v.file.path.name.lower(),
        ),
    )


def _indexes(path: Path) -> list[Path]:
    return indexes_of(path) if path.is_file() else []


def summary(entry: Entry, files: list[FileView] | None = None) -> dict[str, Any]:
    """The entry's row in the library table."""
    files = entry_files(entry) if files is None else files
    present = [v for v in files if v.exists]
    roles = {role: any(v.file.role == role for v in present) for role in ROLES[:-1]}
    size = sum(v.file.size or 0 for v in present)
    for view in present:
        for index in view.indexes:
            try:
                size += index.stat().st_size
            except FileNotFoundError:
                continue
    from wgsextract_cli.core.mygenomes.plan import infer_typed_defaults

    primary = infer_typed_defaults([v.file for v in files], entry.primary)
    from wgsextract_cli.core.read_diagnostics import read_diagnostics, read_messages
    from wgsextract_cli.core.read_inventory import (
        READ_SLOTS,
        observe_read,
        resolve_library_reads,
    )
    from wgsextract_cli.core.read_names import read_name

    candidates = tuple(
        observe_read(v.file.path, v.file.origin)
        for v in files
        if (v.file.role == "fastq" or read_name(v.file.path)[0] == "pacbio_reads")
        and not v.file.hidden
        and not v.file.archive
        and not entry.is_excluded(v.file.path)
    )
    reads = {key: path for key, path in primary.items() if key in READ_SLOTS}
    diagnostic = read_diagnostics(
        candidates,
        resolve_library_reads(candidates, reads),
        "default" if any(key in entry.primary for key in READ_SLOTS) else "automatic",
    )
    photo = detect_person_photo(entry.folder, person_name=entry.name)
    return {
        "id": entry.id,
        "name": entry.name,
        "kind": entry.kind,
        "sample_id": entry.sample_id,
        "folder": str(entry.folder),
        "first_tested": entry.first_tested,
        "sex": _fact(entry, "sex") or _measured(entry, present, "sex"),
        "build": _build(entry, present),
        "depth": _measured(entry, present, "depth"),
        "sequencing_type": _measured(entry, present, "sequencing_type"),
        "wes_depth": _measured(entry, present, "wes_depth"),
        "files": len(present),
        "missing": sum(not v.exists for v in files),
        "size": size,
        "roles": roles,
        "primary": {key: str(path) for key, path in primary.items()},
        **(
            {"read_diagnostics": diagnostic, "read_messages": read_messages(diagnostic)}
            if diagnostic
            else {}
        ),
        "microarray": next(
            (str(v.file.path) for v in present if v.file.role == "microarray"), ""
        ),
        "outputs": sum(v.in_folder and v.file.origin == "generated" for v in present),
        "photo": (
            {
                "path": photo.rel_path,
                "mtime": photo.mtime_ms,
                "media_type": photo.media_type,
            }
            if photo is not None
            else None
        ),
    }


def _fact(entry: Entry, name: str) -> str:
    workspace = SampleWorkspace(entry.folder)
    if not workspace.path.is_file() or is_cloud_offline_path(workspace.path):
        return ""
    fact = workspace.fact(name, None)
    if fact is None:
        detected = workspace.detected_facts(name)
        fact = detected[0] if detected else None
    return str(fact.value) if fact is not None else ""


def _measured(entry: Entry, files: list[FileView], key: str) -> str:
    """A figure ``info`` measured for the entry's primary alignment, else for
    any of its alignments."""
    primary = {path_key(p) for p in entry.primary.values()}
    ranked = sorted(
        (v for v in files if v.file.stats.get(key) not in (None, "", "Unknown")),
        key=lambda v: (path_key(v.file.path) not in primary, v.file.origin != "lab"),
    )
    return str(ranked[0].file.stats[key]) if ranked else ""


def _build(entry: Entry, files: list[FileView]) -> str:
    """The reference build of the entry's primary alignment (else of any lab
    alignment or VCF), as recorded when it was catalogued or detected later."""
    detected = _fact(entry, "build")
    if detected:
        return detected
    primary = {path_key(p) for p in entry.primary.values()}
    ranked = sorted(
        (v for v in files if v.file.stats.get("build")),
        key=lambda v: (
            path_key(v.file.path) not in primary,
            v.file.origin != "lab",
            ROLES.index(v.file.role) if v.file.role in ROLES else 9,
        ),
    )
    return str(ranked[0].file.stats["build"]) if ranked else ""


def resolve_entry_inputs(entry_id: str) -> tuple[str | None, list[str]]:
    """Resolve the primary alignment and all sample VCF files for a My Genomes entry."""
    from wgsextract_cli.core.mygenomes import catalog as mygenomes_catalog
    from wgsextract_cli.core.mygenomes.plan import infer_typed_defaults

    ent = mygenomes_catalog.entry(entry_id)
    views = entry_files(ent)

    alignment: str | None = None
    primary = infer_typed_defaults([v.file for v in views], ent.primary)
    default_alignment = primary.get("alignment")
    if default_alignment and default_alignment.is_file():
        alignment = str(default_alignment)

    vcfs: list[str] = []
    seen_vcfs: set[str] = set()

    def _maybe_add_vcf(path: Path) -> None:
        lower = path.name.lower()
        if lower.startswith(("significant_", "chain_annotated")):
            return
        if lower.endswith(GVCF_SUFFIXES):
            return
        key = mygenomes_catalog.path_key(path)
        if key not in seen_vcfs and path.is_file():
            seen_vcfs.add(key)
            vcfs.append(str(path))

    for slot in ("vcf", "vcf_snp", "vcf_indel", "vcf_cnv", "vcf_sv"):
        if slot_path := ent.primary.get(slot):
            _maybe_add_vcf(slot_path)

    lab_vcfs: list[Path] = []
    other_vcfs: list[Path] = []
    for view in views:
        if not view.exists or view.online_only or view.file.hidden:
            continue
        if view.file.role == "alignment" and alignment is None:
            alignment = str(view.file.path)
        elif view.file.role == "vcf":
            if view.file.origin == "lab":
                lab_vcfs.append(view.file.path)
            else:
                sub = classify_subtype(view.file.path, "vcf", origin=view.file.origin)
                if sub not in {"vcf_chry", "vcf_chrm"}:
                    other_vcfs.append(view.file.path)

    # Prefer the sample's lab-delivered VCFs when present so generated subsets aren't
    # pulled alongside a lab VCF; explicit user primary overrides above are always kept.
    preferred_vcfs = lab_vcfs or other_vcfs
    if preferred_vcfs:
        preferred_keys = {mygenomes_catalog.path_key(p) for p in preferred_vcfs}
        for slot in ("vcf", "vcf_snp", "vcf_indel", "vcf_cnv", "vcf_sv"):
            slot_path = primary.get(slot)
            if slot_path and mygenomes_catalog.path_key(slot_path) in preferred_keys:
                _maybe_add_vcf(slot_path)
        for path in preferred_vcfs:
            _maybe_add_vcf(path)

    return alignment, vcfs
