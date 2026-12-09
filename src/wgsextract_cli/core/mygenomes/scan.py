"""Group the files of lab result folders into proposed library entries.

A scan reads names and headers only and changes nothing; ``plan.apply``
adds what the user confirms. Sequencing results (reads, alignments,
variants, sequences) are grouped by the lab's sample ID, which every file of
one test carries in its name: files sharing an ID are one test, and a file
naming another file's ID as a second ID (a FASTQ named
<order>_<sample>_<flowcell>_1.fq.gz) or as its header's sample joins it. IDs
are lab-unique, so a test spread over several folders is still one entry;
files with no ID join their folder's only test. Microarray raw data joins a
sequencing entry whose ID it carries, else becomes a Microarray Singlet,
grouped by the tester's name. What WGS Extract made joins the entry it was
made from and is never a singlet."""

from __future__ import annotations

import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.mygenomes.catalog import Entry, library_root, path_key
from wgsextract_cli.core.mygenomes.facts import file_facts
from wgsextract_cli.core.mygenomes.files import (
    BOOKKEEPING,
    MAIN_ROLES,
    ROLES,
    LayoutMode,
    Origin,
    OriginMode,
    Role,
    classify,
    generated_folder,
    generated_origin,
    is_hidden,
    is_index,
    suffix_role,
)
from wgsextract_cli.core.mygenomes.library import LibraryOrigins
from wgsextract_cli.core.mygenomes.naming import aliases, id_tokens, stem, tester_name
from wgsextract_cli.core.paths import dataless_read_refused, is_cloud_offline

PLAN_SCHEMA = "wgsextract.mygenomes-plan/1"


@dataclass
class Found:
    """A file found by a scan."""

    path: Path
    role: Role
    origin: Origin
    archive: bool
    ids: list[str]
    facts: dict[str, Any]
    size: int
    catalogued_in: str = ""
    online_only: bool = False
    # The origin the library's entries already give the file, which a scan
    # proposes over its origin mode.
    recorded: Origin | None = None

    @property
    def _samples(self) -> list[str]:
        """The ID-like parts of the sample names in the file's header."""
        return [t for s in self.facts.get("samples", []) for t in id_tokens(str(s))]

    @property
    def keys(self) -> list[str]:
        """The IDs that are this file's own: its name's first ID (with its
        aliases) and its header's sample names."""
        own = [self.ids[0], *aliases(self.ids[0])] if self.ids else []
        return list(dict.fromkeys([*own, *self._samples]))

    @property
    def links(self) -> list[str]:
        """IDs that tie this file to files whose own ID they are: every ID in
        its name and its header's sample names."""
        return list(dict.fromkeys([*self.ids, *self._samples]))

    def to_json(self) -> dict[str, Any]:
        shown: dict[str, Any] = {
            "path": str(self.path),
            "name": self.path.name,
            "role": self.role,
            "origin": self.origin,
            "size": self.size,
        }
        if self.archive:
            shown["archive"] = True
        if self.online_only:
            shown["online_only"] = True
            shown["include"] = False
        if self.facts:
            shown["stats"] = self.facts
        if self.catalogued_in:
            shown["catalogued_in"] = self.catalogued_in
        return shown


@dataclass
class Proposal:
    """An entry or Microarray Singlet a scan proposes."""

    kind: str
    name: str
    files: list[Found]
    sample_id: str = ""
    folder: str = ""
    existing: str = ""
    names: list[str] = field(default_factory=list)
    key: str = ""

    def to_json(self) -> dict[str, Any]:
        files = sorted(
            self.files,
            key=lambda f: (f.origin != "lab", ROLES.index(f.role), f.path.name.lower()),
        )
        shown: dict[str, Any] = {
            "key": self.key,
            "kind": self.kind,
            "name": self.name,
            "sample_id": self.sample_id,
            "folder": self.folder,
            "include": True,
            "files": [f.to_json() for f in files],
        }
        if self.existing:
            shown["existing"] = self.existing
        if self.names:
            shown["other_names"] = self.names
        return shown


def _walk(paths: Iterable[Path], skip: Path) -> Iterator[Path]:
    for path in paths:
        if path.is_file():
            yield from (p for p in sorted(path.parent.iterdir()) if p.is_file())
            continue
        for dirpath, dirnames, filenames in os.walk(path):
            here = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".")
                and d != "$RECYCLE.BIN"
                and d != "System Volume Information"
                and path_key(here / d) != path_key(skip)
            )
            yield from (here / name for name in sorted(filenames))


def _proposed_origin(
    path: Path,
    recorded: Origin | None,
    origin_mode: OriginMode,
    tester_root: Path | None,
) -> Origin:
    """``recorded`` when the library already gives ``path`` an origin, else
    what the origin mode says; being in the library alone decides nothing."""
    if recorded is not None:
        return recorded
    generated = generated_origin(path, origin_mode=origin_mode, tester_root=tester_root)
    return "generated" if generated else "lab"


def _found(
    path: Path,
    origins: LibraryOrigins,
    catalogued: dict[str, str],
    *,
    origin_mode: OriginMode = "auto",
    tester_root: Path | None = None,
) -> Found | None:
    if is_hidden(path) or is_index(path) or path.name in BOOKKEEPING:
        return None
    try:
        info = path.stat()
    except OSError:
        return None
    online_only = is_cloud_offline(info)
    try:
        role, archive = classify(path)
        facts = {} if online_only else file_facts(path, role, archive)
    except OSError as error:
        if not dataless_read_refused(error):
            raise
        online_only = True
        role, archive, facts = suffix_role(path.name) or "other", False, {}
    recorded = origins.origin(path)
    return Found(
        path,
        role,
        _proposed_origin(path, recorded, origin_mode, tester_root),
        archive,
        id_tokens(path.name),
        facts,
        info.st_size,
        catalogued.get(path_key(path), ""),
        online_only=online_only,
        recorded=recorded,
    )


class _Groups:
    """Union-find over found files."""

    def __init__(self, files: list[Found]) -> None:
        self.parent = list(range(len(files)))

    def root(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, a: int, b: int) -> None:
        self.parent[self.root(a)] = self.root(b)


def _home(path: Path) -> Path:
    """The lab folder a file belongs to: an output folder's parent for files
    WGS Extract wrote into wgse/ or WGSEv6/."""
    folder = path.parent
    while generated_folder(folder) and folder.parent != folder:
        folder = folder.parent
    return folder


def _is_test(f: Found) -> bool:
    return f.role in MAIN_ROLES and f.role != "microarray"


def _cluster(files: list[Found]) -> dict[int, list[int]]:
    """Sequencing files grouped into tests: by ID, then by folder."""
    groups = _Groups(files)
    owners: dict[str, list[int]] = defaultdict(list)
    for i, f in enumerate(files):
        for key in f.keys:
            owners[key].append(i)
    for i, f in enumerate(files):
        for link in f.links:
            for j in owners.get(link, ()):
                groups.join(i, j)
    # Only IDs in file names tell tests apart within a folder; files tied
    # together by header sample names alone are still the folder's one test.
    named = {groups.root(i) for i, f in enumerate(files) if f.ids}
    by_home: dict[Path, list[int]] = defaultdict(list)
    for i, f in enumerate(files):
        by_home[_home(f.path)].append(i)
    for members in by_home.values():
        tests = {
            groups.root(i)
            for i in members
            if _is_test(files[i]) and groups.root(i) in named
        }
        loose = [
            i for i in members if _is_test(files[i]) and groups.root(i) not in named
        ]
        if len(tests) <= 1:  # one test (or none named): the folder is one test
            for i in loose:
                groups.join(i, next(iter(tests), loose[0]))
            tests = {groups.root(i) for i in members if _is_test(files[i])}
            if len(tests) == 1:  # and so are its other files that name no one
                (test,) = tests
                for i in members:
                    if not files[i].links:
                        groups.join(i, test)
        else:  # several: unnamed files sharing a first name part are one test
            by_stem: dict[str, int] = {}
            for i in loose:
                key = re.split(r"[._\s]", files[i].path.name, maxsplit=1)[0].casefold()
                groups.join(i, by_stem.setdefault(key, i))
        _attach_by_name(files, members, groups)
    clusters: dict[int, list[int]] = defaultdict(list)
    for i in range(len(files)):
        clusters[groups.root(i)].append(i)
    return {
        root: members
        for root, members in clusters.items()
        if any(_is_test(files[i]) for i in members)
    }


def _attach_by_name(files: list[Found], members: list[int], groups: _Groups) -> None:
    """Join an unnamed file to the test file whose name begins its own
    (sample_WH.bam's sample_WH_idxstats.csv), the longest such name."""
    stems = sorted(
        (
            (stem(files[i].path.name).casefold(), i)
            for i in members
            if _is_test(files[i])
        ),
        key=lambda pair: -len(pair[0]),
    )
    for i in members:
        f = files[i]
        if f.links or _is_test(f):
            continue
        name = stem(f.path.name).casefold()
        match = next(
            (j for s, j in stems if len(s) >= 4 and name.startswith(s) and i != j), None
        )
        if match is not None:
            groups.join(i, match)


def _sample_id(files: list[Found]) -> str:
    """The lab's sample ID, in the case the lab wrote it."""
    counts = Counter(
        f.ids[0] for f in files if f.ids and f.origin == "lab" and f.role in MAIN_ROLES
    ) or Counter(f.ids[0] for f in files if f.ids)
    if not counts:
        return ""
    best = counts.most_common(1)[0][0]
    for f in files:
        for token in stem(f.path.name).replace(" ", "_").replace(".", "_").split("_"):
            if token.casefold() == best:
                return token
    return best


def _common_folder(files: list[Found]) -> str:
    lab = [f for f in files if f.origin == "lab"] or files
    return str(Counter(_home(f.path) for f in lab).most_common(1)[0][0])


def _existing(
    files: list[Found], sample_id: str, known: Sequence[Entry], kind: str
) -> str:
    catalogued = Counter(f.catalogued_in for f in files if f.catalogued_in)
    if catalogued:
        return catalogued.most_common(1)[0][0]
    if sample_id:
        for entry in known:
            if (
                entry.kind == kind
                and entry.sample_id.casefold() == sample_id.casefold()
            ):
                return entry.id
    return ""


def _retag_origin(
    files: list[Found], origin_mode: OriginMode, tester_root: Path
) -> None:
    for f in files:
        f.origin = _proposed_origin(f.path, f.recorded, origin_mode, tester_root)


def _folder_proposal(
    group: list[Found],
    tester_root: Path,
    known: list[Entry],
    origin_mode: OriginMode,
    *,
    prefer_folder_name: bool = False,
    retag: bool = True,
) -> Proposal | None:
    if not any(f.role in MAIN_ROLES for f in group):
        return None
    if retag:
        _retag_origin(group, origin_mode, tester_root)
    has_seq = any(_is_test(f) for f in group)
    kind = "genome" if has_seq else "microarray"
    sample_id = _sample_id(group) if has_seq else ""
    name = tester_root.name if prefer_folder_name else (sample_id or tester_root.name)
    existing = _existing(group, sample_id, known, kind) or (
        _singlet_named(name, known) if kind == "microarray" else ""
    )
    return Proposal(
        kind,
        name,
        group,
        sample_id=sample_id,
        folder=str(tester_root),
        existing=existing,
    )


def _auto_proposals(
    files: list[Found],
    known: list[Entry],
    library: Path | None,
    origin_mode: OriginMode,
) -> list[Proposal]:
    raw = [f for f in files if f.role == "microarray" and f.origin == "lab"]
    sequencing = [
        f for f in files if not (f.role == "microarray" and f.origin == "lab")
    ]
    clusters = _cluster(sequencing)
    test_of: dict[str, int] = {}
    for root, members in clusters.items():
        for i in members:
            for key in sequencing[i].keys:
                test_of.setdefault(key, root)
    singles: list[Found] = []
    for f in raw:
        test = next((test_of[i] for i in f.ids if i in test_of), None)
        if test is None:
            singles.append(f)
        else:
            clusters[test].append(len(sequencing))
            sequencing.append(f)
    proposals: list[Proposal] = []
    for members in clusters.values():
        group = [sequencing[i] for i in members]
        folder = _common_folder(group)
        if library is not None and origin_mode == "top-lab-subfolders-generated":
            _retag_origin(group, origin_mode, Path(folder))
        sample_id = _sample_id(group)
        proposals.append(
            Proposal(
                "genome",
                sample_id or Path(folder).name,
                group,
                sample_id,
                folder,
                _existing(group, sample_id, known, "genome"),
            )
        )
    for name, group in _testers(singles).items():
        others = sorted({_tester(f)[0] for f in group} - {name, ""})
        folder = _common_folder(group)
        if library is not None and origin_mode == "top-lab-subfolders-generated":
            _retag_origin(group, origin_mode, Path(folder))
        proposals.append(
            Proposal(
                "microarray",
                name,
                group,
                folder=folder,
                existing=_existing(group, "", known, "microarray")
                or _singlet_named(name, known),
                names=others,
            )
        )
    return proposals


def _finish_proposals(proposals: list[Proposal], focus: set[str]) -> list[Proposal]:
    _distinct_names(proposals)
    if focus:
        proposals = [
            p for p in proposals if focus & {path_key(f.path) for f in p.files}
        ]
    proposals.sort(key=lambda p: (p.kind != "genome", p.folder.lower(), p.name.lower()))
    _keys(proposals)
    return proposals


def group_found(
    files: list[Found],
    known: Sequence[Entry] = (),
    *,
    focus: set[str] | None = None,
) -> list[Proposal]:
    """Group pre-discovered files into proposed genome and microarray entries
    with the ``auto`` layout and origin mode."""
    proposals = _auto_proposals(files, list(known), None, "auto")
    return _finish_proposals(proposals, focus or set())


@without_dataless_materialization()
def scan(
    paths: list[Path],
    known: list[Entry],
    library: Path | None = None,
    *,
    layout: LayoutMode = "auto",
    origin_mode: OriginMode = "auto",
    marked: Callable[[Path], Origin | None] | None = None,
) -> dict[str, Any]:
    """Proposed entries and Microarray Singlets for the files under ``paths``
    (a file stands for its folder, and only its own entry is proposed).
    ``marked`` gives an origin a caller holds outside the catalogs, which the
    proposals keep as ``LibraryOrigins`` does."""
    library = library or library_root()
    catalogued = {path_key(f.path): e.id for e in known for f in e.files}
    origins = LibraryOrigins.of(known, marked=marked)
    proposals: list[Proposal] = []
    if layout == "single-tester":
        files = [
            found
            for path in dict.fromkeys(_walk(paths, library))
            if (found := _found(path, origins, catalogued, origin_mode=origin_mode))
        ]
        if files:
            roots = [p for p in paths if p.is_dir()]
            tester_root = roots[0] if roots else files[0].path.parent
            if len(roots) > 1 and origin_mode == "top-lab-subfolders-generated":
                for f in files:
                    owner = next(
                        (r for r in roots if f.path.is_relative_to(r)), tester_root
                    )
                    f.origin = _proposed_origin(f.path, f.recorded, origin_mode, owner)
                proposal = _folder_proposal(
                    files, tester_root, known, origin_mode, retag=False
                )
            else:
                proposal = _folder_proposal(files, tester_root, known, origin_mode)
            if proposal is not None:
                proposals.append(proposal)
    elif layout == "subfolders-per-tester":
        loose: list[Found] = []
        for root in paths:
            if root.is_file():
                for p in sorted(root.parent.iterdir()):
                    if p.is_file() and (
                        found := _found(
                            p,
                            origins,
                            catalogued,
                            origin_mode=origin_mode,
                            tester_root=root.parent,
                        )
                    ):
                        loose.append(found)
                continue
            children = sorted(
                p
                for p in root.iterdir()
                if not p.name.startswith(".")
                and p.name not in ("$RECYCLE.BIN", "System Volume Information")
                and path_key(p) != path_key(library)
            )
            for child in children:
                if child.is_dir():
                    group = [
                        found
                        for p in dict.fromkeys(_walk([child], library))
                        if (
                            found := _found(
                                p,
                                origins,
                                catalogued,
                                origin_mode=origin_mode,
                                tester_root=child,
                            )
                        )
                    ]
                    if (
                        proposal := _folder_proposal(
                            group,
                            child,
                            known,
                            origin_mode,
                            prefer_folder_name=True,
                        )
                    ) is not None:
                        proposals.append(proposal)
                elif child.is_file() and (
                    found := _found(
                        child,
                        origins,
                        catalogued,
                        origin_mode=origin_mode,
                        tester_root=root,
                    )
                ):
                    loose.append(found)
        if loose:
            proposals.extend(_auto_proposals(loose, known, library, origin_mode))
    else:
        roots = [p for p in paths if p.is_dir()]
        default_root = (
            roots[0]
            if len(roots) == 1 and origin_mode == "top-lab-subfolders-generated"
            else None
        )
        files = [
            found
            for path in dict.fromkeys(_walk(paths, library))
            if (
                found := _found(
                    path,
                    origins,
                    catalogued,
                    origin_mode=origin_mode,
                    tester_root=default_root,
                )
            )
        ]
        proposals = _auto_proposals(files, known, library, origin_mode)
    focus = {path_key(p) for p in paths if p.is_file()}
    proposals = _finish_proposals(proposals, focus)
    return {
        "schema": PLAN_SCHEMA,
        "scanned": [str(p) for p in paths],
        "layout": layout,
        "origin_mode": origin_mode,
        "entries": [p.to_json() for p in proposals if p.kind == "genome"],
        "singlets": [p.to_json() for p in proposals if p.kind == "microarray"],
    }


def _keys(proposals: list[Proposal]) -> None:
    """A key per proposal, unique in the plan, that ``mygenomes add --only``
    picks it by: its sample ID, else its name."""
    seen: Counter[str] = Counter()
    for p in proposals:
        base = (p.sample_id or p.name).casefold()
        seen[base] += 1
        p.key = base if seen[base] == 1 else f"{base}#{seen[base]}"


def _distinct_names(proposals: list[Proposal]) -> None:
    """Entries named after their folder (no sample ID) and sharing a name are
    named after their largest file instead."""
    named = Counter(p.name for p in proposals if p.kind == "genome")
    for p in proposals:
        if p.kind == "genome" and not p.sample_id and named[p.name] > 1:
            main = max((f for f in p.files if _is_test(f)), key=lambda f: f.size)
            p.name = stem(main.path.name)


def _tester(f: Found) -> tuple[str, str]:
    """A raw-data file's tester (see ``tester_name``), leaving out the names
    of the folders it is in; a file naming nobody is its folder's."""
    folders = frozenset(
        word.casefold()
        for part in f.path.parent.parts
        for word in re.split(r"[._\-\s]+", part)
    )
    display, key = tester_name(f.path.name, folders)
    if key:
        return display, key
    return f.path.parent.name.replace("_", " "), path_key(f.path.parent)


def _testers(files: list[Found]) -> dict[str, list[Found]]:
    """Raw-data files by tester. In one folder, a name whose words are all in
    exactly one other tester's name (Walter in Walter Smith) is that tester."""
    by_key: dict[str, list[Found]] = defaultdict(list)
    names: dict[str, str] = {}
    folder_of: dict[str, set[Path]] = defaultdict(set)
    for f in files:
        display, key = _tester(f)
        by_key[key].append(f)
        names.setdefault(key, display)
        folder_of[key].add(f.path.parent)
    for key in sorted(by_key, key=len):
        words = set(key.split())
        wider = [
            other
            for other in by_key
            if other != key
            and words < set(other.split())
            and folder_of[key] & folder_of[other]
        ]
        if len(wider) == 1:
            by_key[wider[0]].extend(by_key.pop(key))
    testers: dict[str, list[Found]] = {}
    for key, group in by_key.items():
        name = names[key]
        while name in testers:
            name += " "
        testers[name] = group
    return testers


def _singlet_named(name: str, known: Sequence[Entry]) -> str:
    key = tester_name(name)[1] or name.casefold()
    for entry in known:
        if (
            entry.kind == "microarray"
            and (tester_name(entry.name)[1] or entry.name.casefold()) == key
        ):
            return entry.id
    return ""
