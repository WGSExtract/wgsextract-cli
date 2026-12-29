"""Change the library: apply a confirmed scan plan, add or remove files, and
pick the files ``--genome`` uses. Lab files are only ever referenced; nothing
here writes beside them, moves or deletes them."""

from __future__ import annotations

import copy
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_NAME,
    GenomeConfigChanged,
)
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
    create_entry,
    create_entry_confined,
    entry,
    entry_confined,
    now,
    path_key,
    save_entry_confined,
)
from wgsextract_cli.core.mygenomes.facts import file_facts, file_facts_from_stream
from wgsextract_cli.core.mygenomes.files import (
    BOOKKEEPING,
    OS_METADATA,
    ROLES,
    Origin,
    Role,
    classify,
    classify_stream,
    classify_subtype,
    generated_origin,
    is_index,
)
from wgsextract_cli.core.mygenomes.library import LibraryOrigins
from wgsextract_cli.core.mygenomes.library import entries as library_entries
from wgsextract_cli.core.mygenomes.outputs import RECORD_FOLDERS, RECORD_SUFFIXES
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA
from wgsextract_cli.core.mygenomes.walk import WalkedFile, file_fingerprint
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_cloud_offline_path,
    is_reparse_link,
)
from wgsextract_cli.core.pinned_folder import pin_folder
from wgsextract_cli.core.read_inventory import (
    READ_SLOTS,
    observe_read,
    ranked_read_default,
    resolve_library_reads,
)
from wgsextract_cli.core.read_names import read_name
from wgsextract_cli.core.read_pair_inputs import validate_read_pair_inputs
from wgsextract_cli.core.read_set import ReadChoice, ReadSetRequest, resolve_read_set
from wgsextract_cli.core.result_files import OUTSIDE_CALL_SOURCE_SUFFIX
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.core.utils import UsageError, WGSExtractError

# VCFs that hold only part of the calls: not the entry's main VCF.
_PARTIAL_VCF = ("cnv", "sv", "indel", "chry", "chrm", "mtdna", "_y.", "_x.", "str")


class PlanFileChanged(UsageError):
    """A selected plan file is no longer the regular file that was checked."""


def _changed(path: Path) -> PlanFileChanged:
    return PlanFileChanged(
        f"Cannot import {path}: the file changed or is unsafe. Scan again."
    )


@contextmanager
def open_plan_file(
    path: Path, fingerprint: str = "", *, resolve_parent: bool = True
) -> Iterator[tuple[BinaryIO, os.stat_result, str]]:
    """Open a plan file once, without following a link or reading a replacement.
    A legacy or client-supplied plan without a fingerprint still gets a
    verified open; the server can also require its known canonical parent."""
    with ExitStack() as opened:
        try:
            folder = opened.enter_context(
                pin_folder(path.parent, resolve=resolve_parent)
            )
            if not read_scope.may_follow(folder.path / path.name):
                raise _changed(path)
            info = folder.lstat(path.name)
            if is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
                raise _changed(path)
            if is_cloud_offline(info):
                raise OnlineOnlyError(path)
            checked = file_fingerprint(folder.path, info)
            if fingerprint and fingerprint != checked:
                raise _changed(path)
            stream = opened.enter_context(WalkedFile(path, info, folder).open())
        except OSError as error:
            if dataless_read_refused(error):
                raise OnlineOnlyError(path) from error
            raise _changed(path) from error
        yield stream, info, checked
        # Don't persist a path that changed while its descriptor was read.
        try:
            named = path.lstat()
            parent = Path(os.path.realpath(path.parent))
        except OSError as error:
            raise _changed(path) from error
        if (
            is_reparse_link(named)
            or not stat.S_ISREG(named.st_mode)
            or checked != file_fingerprint(parent, named)
        ):
            raise _changed(path)


@without_dataless_materialization()
def catalog_file(
    path: Path,
    library: Path,
    *,
    role: str = "",
    origin: str = "",
    user: bool = False,
    fingerprint: str | None = None,
    resolve_parent: bool = True,
) -> CatalogFile:
    """Role, origin, size and quick facts. A plan passes its fingerprint
    (empty for legacy plans) and all reads use the verified descriptor."""
    if fingerprint is None:
        if not path.is_file():
            raise WGSExtractError(f"Not a file: {path}")
        if is_cloud_offline_path(path):
            raise OnlineOnlyError(path)
    if is_index(path):
        raise UsageError(f"{path.name} is an index; add the file it indexes instead.")
    chosen: Role
    try:
        if fingerprint is None:
            found, archive = classify(path)
            chosen = next((r for r in ROLES if r == role), found)
            facts = file_facts(path, chosen, archive)
            info = path.stat()
        else:
            with open_plan_file(path, fingerprint, resolve_parent=resolve_parent) as (
                stream,
                info,
                _checked,
            ):
                found, archive = classify_stream(stream, path.name)
                chosen = next((r for r in ROLES if r == role), found)
                stream.seek(0)
                facts = file_facts_from_stream(stream, path.name, chosen, archive)
    except OSError as error:
        if dataless_read_refused(error):
            raise OnlineOnlyError(path) from error
        raise
    resolved_origin = (
        origin
        if origin in ("lab", "generated")
        else ("generated" if generated_origin(path, library) else "lab")
    )
    return CatalogFile(
        path=path.absolute(),
        role=chosen,
        origin=resolved_origin,  # type: ignore[arg-type]
        size=info.st_size,
        mtime=int(info.st_mtime),
        added=now(),
        user=user,
        archive=archive,
        stats=facts,
    )


def add_files(target: Entry, files: list[CatalogFile]) -> list[CatalogFile]:
    """Catalogue files for an entry (those it already has are skipped), and
    pick its main files where none is chosen yet."""
    added = []
    for f in files:
        existing = target.find(f.path)
        if existing is None:
            target.files.append(f)
            added.append(f)
        elif existing.hidden:
            existing.hidden = False
            added.append(existing)
        if f.path.is_relative_to(target.folder):
            relative = f.path.relative_to(target.folder).as_posix()
            target.excluded = [p for p in target.excluded if p != relative]
    choose_primary(target)
    return added


def remove_files(target: Entry, paths: list[Path]) -> list[Path]:
    """Take files out of an entry. A file inside the entry folder stays on
    disk, listed as excluded; nothing is deleted."""
    previous = target.primary
    removed_keys = {path_key(path) for path in paths}
    keep_r1_only = (
        "fastq_r1" in previous
        and "fastq_r2" in previous
        and path_key(previous["fastq_r2"]) in removed_keys
        and path_key(previous["fastq_r1"]) not in removed_keys
    )
    removed = []
    for path in paths:
        f = target.find(path)
        if f is not None:
            target.files.remove(f)
        inside = path.absolute().is_relative_to(target.folder)
        if inside:
            target.excluded.append(
                path.absolute().relative_to(target.folder).as_posix()
            )
        if f is not None or inside:
            removed.append(path)
        for key, chosen in target.primary.items():
            if path_key(chosen) == path_key(path):
                target.set_primary(key, None)
    choose_primary(target, infer_reads=not keep_r1_only)
    return removed


def _rank_size(f: CatalogFile) -> tuple[bool, bool, int]:
    return (f.origin != "lab", f.archive, -(f.size or 0))


_TYPED_SLOTS = (
    "alignment_chry",
    "alignment_chrm",
    "vcf_snp",
    "vcf_indel",
    "vcf_cnv",
    "vcf_sv",
    "vcf_chry",
    "vcf_chrm",
    "vcf_chry_annotated",
    "fasta_mtdna",
    "fasta_cfasta",
)
_PARTIAL_SUBTYPES = frozenset(
    {
        "vcf_cnv",
        "vcf_sv",
        "vcf_indel",
        "vcf_chry",
        "vcf_chrm",
        "vcf_chry_annotated",
        "vcf_gvcf",
    }
)


def infer_typed_defaults(
    files: list[CatalogFile],
    existing: dict[str, Path] | None = None,
    *,
    infer_reads: bool = True,
) -> dict[str, Path]:
    """Compute typed default slots for an entry's files without mutating it."""
    usable = [f for f in files if not f.hidden and not f.archive and f.path.is_file()]
    subtypes = {
        path_key(f.path): classify_subtype(f.path, f.role, origin=f.origin)
        for f in usable
    }
    chosen: dict[str, Path] = {
        k: p for k, p in (existing or {}).items() if k in READ_SLOTS or p.is_file()
    }

    if "alignment" not in chosen:
        alignments = sorted(
            (f for f in usable if f.role == "alignment"),
            key=lambda f: (
                subtypes.get(path_key(f.path), "")
                in ("alignment_chry", "alignment_chrm"),
                *_rank_size(f),
            ),
        )
        if alignments:
            chosen["alignment"] = alignments[0].path

    if "vcf" not in chosen:
        vcfs = sorted(
            (f for f in usable if f.role == "vcf"),
            key=lambda f: (
                subtypes.get(path_key(f.path), "") in _PARTIAL_SUBTYPES
                or any(p in f.path.name.lower() for p in _PARTIAL_VCF),
                *_rank_size(f),
            ),
        )
        if vcfs:
            chosen["vcf"] = vcfs[0].path

    for slot in _TYPED_SLOTS:
        if slot in chosen:
            continue
        matches = sorted(
            (f for f in usable if subtypes.get(path_key(f.path), "") == slot),
            key=_rank_size,
        )
        if matches:
            chosen[slot] = matches[0].path

    if "microarray" not in chosen:
        raws = sorted((f for f in usable if f.role == "microarray"), key=_rank_size)
        if raws:
            chosen["microarray"] = raws[0].path

    if not infer_reads:
        return chosen

    reads = sorted(
        (f for f in files if f.role == "fastq" and not f.hidden and not f.archive),
        key=_rank_size,
    )
    resolution = resolve_library_reads(
        tuple(observe_read(f.path, f.origin) for f in reads),
        {key: value for key, value in chosen.items() if key in READ_SLOTS},
    )
    if not any(slot in chosen for slot in READ_SLOTS):
        resolution = ranked_read_default(resolution)
    if resolution.status in {"complete_pair", "single_end"}:
        assert resolution.selected is not None
        for slot, file in zip(
            READ_SLOTS, (resolution.selected.r1, resolution.selected.r2), strict=True
        ):
            if file is not None:
                chosen[slot] = Path(file.path)
            else:
                chosen.pop(slot, None)

    return chosen


def choose_primary(target: Entry, *, infer_reads: bool = True) -> None:
    """Pick the alignment, VCF (overall and SNP/InDel/CNV/SV/chrY/chrM), FASTA,
    microarray, and read set defaults where unset or gone."""
    current = target.primary
    inferred = infer_typed_defaults(target.files, current, infer_reads=infer_reads)
    for slot, path in inferred.items():
        if slot not in READ_SLOTS and (
            slot not in current or not current[slot].is_file()
        ):
            target.set_primary(slot, path)
    # Both read slots are one proposal. The caller saves once with its existing
    # catalogue stamp/lock; unchanged saved spellings are left untouched.
    for slot in READ_SLOTS:
        if current.get(slot) != inferred.get(slot):
            target.set_primary(slot, inferred.get(slot))


def _included_plan_files(item: dict[str, Any]) -> Iterator[tuple[Path, dict[str, Any]]]:
    for listed in item.get("files", []):
        if isinstance(listed, dict) and listed.get("include") is not False:
            yield Path(str(listed.get("path", ""))).expanduser(), listed


def _plan_files(
    item: dict[str, Any],
    library: Path,
    origins: LibraryOrigins,
    *,
    resolve_parent: bool = True,
) -> list[tuple[CatalogFile, str]]:
    """The files a plan item adds, each with the fingerprint it was verified
    against. A file the plan gives no origin keeps the one the library gives
    it today, else its own path decides; being in the library alone never
    makes it generated."""
    files = []
    for path, listed in _included_plan_files(item):
        if "fingerprint" in listed:
            fingerprint = listed["fingerprint"]
            if not isinstance(fingerprint, str) or not fingerprint:
                raise _changed(path)
        else:
            if not os.path.lexists(path):
                continue
            # A legacy plan has no fingerprint: take the one seen now, so the
            # file can be checked again just before it is saved.
            with open_plan_file(path, resolve_parent=resolve_parent) as (
                _stream,
                _info,
                fingerprint,
            ):
                pass
        origin = str(listed.get("origin", ""))
        if origin not in ("lab", "generated"):
            origin = origins.origin(path) or (
                "generated" if generated_origin(path) else "lab"
            )
        files.append(
            (
                catalog_file(
                    path,
                    library,
                    role=str(listed.get("role", "")),
                    origin=origin,
                    fingerprint=fingerprint,
                    resolve_parent=resolve_parent,
                ),
                fingerprint,
            )
        )
    return files


def _recheck(
    files: list[tuple[CatalogFile, str]], *, resolve_parent: bool = True
) -> list[CatalogFile]:
    """Check each file is still the one verified when the plan was read, just
    before an entry is saved with it."""
    for checked, fingerprint in files:
        with open_plan_file(checked.path, fingerprint, resolve_parent=resolve_parent):
            pass
    return [checked for checked, _ in files]


def apply_plan(
    plan: dict[str, Any],
    library: Path,
    *,
    marked: Callable[[Path], Origin | None] | None = None,
    confined: bool = False,
) -> list[dict[str, Any]]:
    """Add what a (possibly edited) scan plan proposes. Each entry or singlet
    with ``include`` not false is added to ``existing`` (or ``merge_into``)
    when given, else made as a new entry named ``name``. ``marked`` is as for
    ``LibraryOrigins``: a file the plan gives no origin keeps such a mark.
    With ``confined`` true, catalog discovery, creation, saving, and input
    parent checks never follow symbolic links."""
    if plan.get("schema") != PLAN_SCHEMA:
        raise UsageError(f"Not a My Genomes plan ({PLAN_SCHEMA}).")
    items = [
        (item, kind)
        for section, kind in (("entries", "genome"), ("singlets", "microarray"))
        for item in plan.get(section, [])
        if isinstance(item, dict) and item.get("include") is not False
    ]
    online_only = sorted(
        {
            str(path)
            for item, _ in items
            for path, _ in _included_plan_files(item)
            if is_cloud_offline_path(path, follow_symlinks=False)
        }
    )
    if online_only:
        listed = "\n  ".join(online_only)
        raise UsageError(
            "Nothing imported. Make these online-only files available on this device "
            f"first, or unselect them in the plan:\n  {listed}"
        )
    resolve_parent = not confined
    origins = LibraryOrigins.of(
        library_entries(library, include_removed=True, no_follow=confined),
        marked=marked,
    )
    # Verify every selected file before saving anything, so a file that
    # changed since the scan refuses the whole import instead of leaving the
    # earlier entries saved (and duplicated on retry).
    planned = [
        (
            item,
            kind,
            _plan_files(item, library, origins, resolve_parent=resolve_parent),
        )
        for item, kind in items
    ]
    done: list[dict[str, Any]] = []
    for item, kind, verified in planned:
        if not verified:
            continue
        into = str(item.get("merge_into") or item.get("existing") or "")
        made: Entry | None = None
        try:
            files = _recheck(verified, resolve_parent=resolve_parent)
            if into:
                target = (
                    entry_confined(into, library) if confined else entry(into, library)
                )
            elif confined:
                target = made = create_entry_confined(
                    str(item.get("name") or item.get("sample_id") or "Genome"),
                    kind,  # type: ignore[arg-type]
                    library,
                    sample_id=str(item.get("sample_id") or ""),
                )
            else:
                target = made = create_entry(
                    str(item.get("name") or item.get("sample_id") or "Genome"),
                    kind,  # type: ignore[arg-type]
                    library,
                    sample_id=str(item.get("sample_id") or ""),
                )
            added = add_files(target, files)
            if confined:
                save_entry_confined(target, library)
            else:
                target.save()
        except (GenomeConfigChanged, PlanFileChanged, OnlineOnlyError) as error:
            saved = _saved_changes(done, made)
            if not saved:
                raise
            # Keep the error's class (online-only, changed or config) and add
            # what was already saved, so a retry doesn't repeat it blindly.
            reported = copy.copy(error)
            reported.args = (f"{error} Already saved: {saved}.",)
            raise reported from error
        created = made is not None
        done.append(
            {
                "id": target.id,
                "name": target.name,
                "created": created,
                "added": [str(f.path) for f in added],
            }
        )
    return done


def _saved_changes(done: list[dict[str, Any]], made: Entry | None) -> str:
    """What ``apply_plan`` saved before a save was refused: the items in
    ``done`` that changed, and ``made``, an entry it made but couldn't add
    files to."""
    saved = [
        f"{'made' if item['created'] else 'updated'} {item['id']} "
        f"({len(item['added'])} file{'' if len(item['added']) == 1 else 's'} added)"
        for item in done
        if item["created"] or item["added"]
    ]
    if made is not None:
        saved.append(f"made {made.id}, with no files yet")
    return "; ".join(saved)


def primary_slot(role: str, path: Path) -> str | None:
    """Which ``genome-config.toml`` primary slot a file fills, or None."""
    sub = classify_subtype(path, role)
    if sub in _TYPED_SLOTS:
        return sub
    if role == "alignment":
        return "alignment"
    if role == "vcf":
        return "vcf"
    if role == "microarray":
        return "microarray"
    if role == "fastq":
        return "fastq_r2" if read_name(path)[0] == "r2" else "fastq_r1"
    return None


def set_primary(target: Entry, path: Path, *, library: Path | None = None) -> str:
    """Set ``path`` as the entry's default file for its role slot."""
    f = target.find(path)
    if f is None:
        absolute = path.absolute()
        if (
            library is not None
            and absolute.is_relative_to(target.folder)
            and not target.is_excluded(absolute)
        ):
            f = catalog_file(absolute, library)
            # Preserve the entry's implicit origin (matches entry_files) when
            # cataloguing a folder file solely to record its primary slot.
            f.origin = (
                "generated" if target.created or generated_origin(absolute) else "lab"
            )
            target.files.append(f)
        else:
            raise UsageError(f"{path} is not a file of {target.id}; add it first.")
    slot = primary_slot(f.role, f.path)
    if slot is None:
        raise UsageError(f"{path.name} is {f.role}; choose an alignment, VCF or FASTQ.")
    if f.role == "fastq":
        set_primary_defaults(target, (f.path,))
        return slot
    target.set_primary(slot, f.path)
    if f.role == "vcf" and slot != "vcf":
        target.set_primary("vcf", f.path)
    return slot


def set_primary_defaults(
    target: Entry,
    paths: tuple[Path, ...],
    *,
    r1: Path | None = None,
    r2: Path | None = None,
) -> None:
    """Plan a whole read choice before mutating any default slots."""
    if not paths and r1 is None and r2 is None:
        return
    from wgsextract_cli.core.mygenomes.library import entry_files

    views = entry_files(target)
    available = {
        path_key(view.file.path): view.file
        for view in views
        if not view.file.hidden and not view.file.archive
    }

    def member(path: Path) -> CatalogFile:
        found = available.get(path_key(path))
        if found is None:
            raise UsageError(f"{path} is not a file of {target.id}; add it first.")
        return found

    selected = [member(path) for path in paths]
    read_edits = [file for file in selected if file.role == "fastq"]
    if (r1 is None) != (r2 is None):
        raise UsageError(
            "Give --r1 and --r2 together; use --primary PATH for a single read file."
        )
    if r1 is not None and read_edits:
        raise UsageError(
            "Use --r1 and --r2, or FASTQ --primary edits, not both in one call."
        )
    choice = None
    if r1 is not None and r2 is not None:
        first, second = member(r1), member(r2)
        if first.role != "fastq" or second.role != "fastq":
            raise UsageError("--r1 and --r2 must name FASTQ files of this entry.")
        choice = ReadChoice(
            observe_read(first.path, first.origin),
            observe_read(second.path, second.origin),
            "explicit_default",
        )
    elif len(read_edits) == 1:
        file = read_edits[0]
        observed = observe_read(file.path, file.origin)
        choice = (
            ReadChoice(None, observed, "explicit_default")
            if observed.role == "r2"
            else ReadChoice(observed, origin="explicit_default")
        )
    elif read_edits:
        r1_files = [file for file in read_edits if read_name(file.path)[0] == "r1"]
        r2_files = [file for file in read_edits if read_name(file.path)[0] == "r2"]
        if len(read_edits) != 2 or len(r1_files) != 1 or len(r2_files) != 1:
            raise UsageError(
                "Choose one labelled R1/R2 pair with --primary, or use --r1 PATH --r2 PATH for an unlabelled pair."
            )
        choice = ReadChoice(
            observe_read(r1_files[0].path, r1_files[0].origin),
            observe_read(r2_files[0].path, r2_files[0].origin),
            "explicit_default",
        )
    resolved = None
    if choice is not None:
        result = resolve_read_set(
            ReadSetRequest(
                tuple(
                    observe_read(view.file.path, view.file.origin)
                    for view in views
                    if view.file.role == "fastq"
                    and not view.file.hidden
                    and not view.file.archive
                ),
                explicit=choice,
            )
        )
        if result.status not in {"complete_pair", "single_end"}:
            raise UsageError(
                f"Read defaults are {result.status.replace('_', ' ')}; choose --r1 PATH --r2 PATH together."
            )
        resolved = result.selected
        assert resolved is not None
        validate_read_pair_inputs(
            "reads align",
            Path(resolved.r1.path) if resolved.r1 else None,
            Path(resolved.r2.path) if resolved.r2 else None,
        )
    # All validation succeeded. The caller performs one stamp-checked save.
    for file in selected:
        if file.role != "fastq":
            if target.find(file.path) is None:
                target.files.append(file)
            set_primary(target, file.path)
    if resolved is not None:
        for slot, selected_read in zip(
            READ_SLOTS, (resolved.r1, resolved.r2), strict=True
        ):
            target.set_primary(
                slot, Path(selected_read.path) if selected_read else None
            )
            if (
                selected_read is not None
                and target.find(Path(selected_read.path)) is None
            ):
                target.files.append(member(Path(selected_read.path)))


def set_origin(target: Entry, path: Path, origin: Origin, library: Path) -> CatalogFile:
    """Mark ``path`` as a lab original or generated output on ``target``."""
    f = target.find(path)
    if f is None:
        absolute = path.absolute()
        # A file the entry's folder holds is listed without being catalogued.
        if not absolute.is_relative_to(target.folder) or target.is_excluded(absolute):
            raise UsageError(f"{path} is not a file of {target.id}; add it first.")
        f = catalog_file(absolute, library)
        target.files.append(f)
    f.origin = origin
    return f


def set_entry_metadata(
    target: Entry,
    *,
    name: str | None = None,
    sample_id: str | None = None,
    first_tested: str | None = None,
) -> None:
    """Update an entry's editable metadata fields."""
    if name is not None:
        if not name.strip():
            raise UsageError("--name can't be empty.")
        target.name = name.strip()
    if sample_id is not None:
        target.sample_id = sample_id.strip()
    if first_tested is not None:
        target.first_tested = first_tested.strip()


def entry_generated_outputs(target: Entry) -> list[Path]:
    """Existing generated files stored inside ``target.folder`` (never lab files)."""
    from wgsextract_cli.core.mygenomes.library import entry_files

    target.require_readable_catalog("checking generated outputs")
    return [
        v.file.path
        for v in entry_files(target)
        if v.in_folder and v.file.origin == "generated" and v.exists
    ]


def _refuse_unlisted_contents(target: Entry, listed: set[Path]) -> None:
    """Check everything rmtree would remove, including folders hidden from display."""
    kept = {rel for rel in target.excluded if os.path.lexists(target.folder / rel)}

    def unreadable(exc: OSError) -> None:
        raise UsageError(
            f"Could not check the contents of {target.folder}: {exc}"
        ) from exc

    for dirpath, _, filenames in os.walk(target.folder, onerror=unreadable):
        folder = Path(dirpath)
        if folder != target.folder and any(
            os.path.lexists(folder / name)
            for name in (GENOME_CONFIG_NAME, WORKSPACE_FILE)
        ):
            raise UsageError(
                f"{target.folder} holds another entry "
                f"({folder.relative_to(target.folder).as_posix()}); move it out "
                "of this entry's folder before removing this entry."
            )
        for name in filenames:
            path = folder / name
            if path in listed or name in OS_METADATA:
                continue
            if folder == target.folder and name in BOOKKEEPING:
                continue
            if folder.name.lower() in RECORD_FOLDERS and (
                name.lower().endswith(RECORD_SUFFIXES)
                or path.match(f".?*{OUTSIDE_CALL_SOURCE_SUFFIX}")
            ):
                continue
            if re.fullmatch(r"\.wgse_publish-[0-9a-f]{32}\.guard", name):
                continue
            kept.add(path.relative_to(target.folder).as_posix())
    if kept:
        raise UsageError(
            f"{target.folder} holds files removed from this entry or not listed in it "
            f"({', '.join(sorted(kept)[:3])}); move them out of the library before "
            "removing this entry."
        )


def remove_entry(target: Entry, *, remove_outputs: bool) -> list[str]:
    """Remove an entry from the library. Its catalog goes; what WGS Extract
    made in its folder is deleted only with ``remove_outputs``, and an entry
    whose folder still holds outputs is kept otherwise. An entry whose folder
    holds lab files, unlisted lab records, files removed from the entry or
    another entry is never deleted."""
    from wgsextract_cli.core.mygenomes.library import entry_files

    target.require_readable_catalog(
        "deleting outputs" if remove_outputs else "removing this entry"
    )
    views = [v for v in entry_files(target, include_hidden=True) if v.in_folder]
    _refuse_unlisted_contents(
        target, {path for view in views for path in (view.file.path, *view.indexes)}
    )
    inside = [v.file for v in views]
    lab = [f.path.name for f in inside if f.origin == "lab"]
    if lab:
        raise UsageError(
            f"{target.folder} holds lab files ({', '.join(lab[:3])}); move them "
            "out of the library before removing this entry."
        )
    outputs = [f.path for f in inside]
    if outputs and not remove_outputs:
        raise UsageError(
            f"{target.folder} holds {len(outputs)} file(s) made for this entry. "
            "Give --remove-outputs to delete them with the entry, or move them first."
        )
    shutil.rmtree(target.folder)
    return [str(p) for p in outputs]
