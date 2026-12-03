"""An explicitly requested local comparison, never an assignment."""

import shutil
from pathlib import Path
from uuid import uuid4

from wgsextract_cli.core.errors import WGSExtractError

from .library_browse import genome_selection
from .library_registry import LibraryRegistry, selection_values
from .operations import PathGuard
from .transport import LibraryEvidence, LibrarySuggestion

MAX_COMPARISONS = 6
MAX_VCF_BYTES = 1 << 30


def suggest(
    parameters: object, registry: LibraryRegistry, guard: PathGuard, browse_guard: PathGuard
) -> LibrarySuggestion:
    from wgsextract_cli.commands.qc.relate_preview import compare_single_sample_vcfs

    data = selection_values(parameters, {"root", "path"})
    source = genome_selection(browse_guard, data["root"], data["path"])
    report: LibrarySuggestion = {
        "status": "insufficient_data", "compared": 0, "matches": [], "incomplete": False,
    }
    if not _eligible(source):
        return report
    locations: dict[str, Path] = {}
    library = registry.snapshot(guard, browse_guard, locations=locations)
    candidates: list[tuple[str, Path]] = []
    for person in library["people"]:
        for file in person["files"]:
            path = locations.get(file["id"])
            if file["kind"] == "VCF" and path and path != source and _eligible(path):
                candidates.append((person["id"], path))
    if not candidates:
        return report
    report["incomplete"] = library["truncated"] or len(candidates) > MAX_COMPARISONS
    matches: dict[str, LibraryEvidence] = {}
    work = registry.path.parent / f".relatedness-{uuid4().hex}"
    work.mkdir(mode=0o700)
    try:
        for index, (person, candidate) in enumerate(candidates[:MAX_COMPARISONS]):
            if not guard.allows(candidate):
                report["incomplete"] = True
                continue
            pair_dir = work / str(index)
            pair_dir.mkdir(mode=0o700)
            try:
                evidence = compare_single_sample_vcfs(source, candidate, pair_dir)
            except (OSError, ValueError, WGSExtractError):
                evidence = None
            if evidence is None:
                report["incomplete"] = True
                continue
            shared, relatedness, same = evidence
            report["compared"] += 1
            previous = matches.get(person)
            if same and (previous is None or shared > previous["shared_sites"]):
                matches[person] = {
                    "person_id": person, "shared_sites": shared, "relatedness": relatedness,
                }
    finally:
        shutil.rmtree(work)
    report["matches"] = sorted(matches.values(), key=lambda match: -match["shared_sites"])
    if len(matches) > 1:
        report["status"] = "ambiguous"
    elif matches:
        report["status"] = "match"
    elif report["compared"] and not report["incomplete"]:
        report["status"] = "no_match"
    return report


def _eligible(path: Path) -> bool:
    from .library import _kind, _linked

    try:
        info = path.lstat()
        return not _linked(info) and info.st_size <= MAX_VCF_BYTES and _kind(path) == "VCF"
    except OSError:
        return False
