"""`library list|show|scan|import|add|remove|set|migrate`: the My Genomes library."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from wgsextract_cli.api._specs.library import (
    LibraryAddParams,
    LibraryImportParams,
    LibraryListParams,
    LibraryMigrateParams,
    LibraryRemoveParams,
    LibraryScanParams,
    LibrarySetParams,
    LibraryShowParams,
)
from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.genome_library import GenomeConfigChanged
from wgsextract_cli.core.mygenomes.catalog import (
    SINGLETS_FOLDER,
    Entry,
    create_entry,
    entry,
)
from wgsextract_cli.core.mygenomes.files import Origin
from wgsextract_cli.core.mygenomes.library import entries, entry_files, summary
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    apply_plan,
    catalog_file,
    remove_entry,
    remove_files,
    set_entry_metadata,
    set_origin,
    set_primary_defaults,
)
from wgsextract_cli.core.mygenomes.scan import scan
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline_path,
    online_only_message,
)
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.sample_workspace import FACTS, SampleWorkspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError

_ROLE_MARKS = (
    ("fastq", "FASTQ"),
    ("alignment", "BAM"),
    ("vcf", "VCF"),
    ("microarray", "RAW"),
    ("fasta", "FASTA"),
)


def _size(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return f"{value:.1f} TB"


def run_list(params: LibraryListParams) -> None:
    found = entries(params.library)
    rows = [summary(e) for e in found if e.kind == "genome"]
    singlets = [summary(e) for e in found if e.kind == "microarray"]
    singlet_row = {
        "id": SINGLETS_FOLDER,
        "testers": len(singlets),
        "files": sum(s["files"] for s in singlets),
        "size": sum(s["size"] for s in singlets),
    }
    current_result().set_details(
        {"library": str(params.library), "entries": rows, "singlets": singlet_row}
    )
    human_output(f"My Genomes library: {params.library}")
    if not rows and not singlets:
        human_output("  No entries yet; add some with 'wgsextract library add FOLDER'.")
    for row in rows:
        marks = " ".join(label for role, label in _ROLE_MARKS if row["roles"][role])
        facts = ", ".join(x for x in (row["sample_id"], row["sex"], row["build"]) if x)
        human_output(
            f"  {row['name']}{f' ({facts})' if facts else ''}: {row['files']} files, "
            f"{_size(row['size'])}; {marks or 'no results yet'}"
        )
        for message in row.get("read_messages", []):
            human_output(f"    {message}")
    if singlets:
        human_output(
            f"  {SINGLETS_FOLDER}: {singlet_row['testers']} testers, "
            f"{singlet_row['files']} files"
        )


def _file_line(view: dict[str, Any]) -> str:
    notes = [view["origin"], view["role"]]
    if view["archive"]:
        notes.append("zipped")
    if view.get("online_only"):
        notes.append("online only")
    if not view["exists"]:
        notes.append("missing")
    return f"  {view['path']}  ({', '.join(notes)})"


def run_show(params: LibraryShowParams) -> None:
    if params.entry.strip("/") == SINGLETS_FOLDER:
        _show_singlets(params)
        return
    found = entry(params.entry, params.library)
    files = entry_files(found)
    details = {**summary(found, files), "file_list": [v.to_json() for v in files]}
    current_result().set_details(details)
    human_output(f"{found.name} ({found.id}): {found.folder}")
    if photo := details.get("photo"):
        human_output(f"  Photo: {photo['path']} ({photo['media_type']})")
    for message in details.get("read_messages", []):
        human_output(f"  {message}")
    for view in details["file_list"]:
        human_output(_file_line(view))


def _show_singlets(params: LibraryShowParams) -> None:
    testers = [e for e in entries(params.library) if e.kind == "microarray"]
    rows = []
    for tester in testers:
        for view in entry_files(tester):
            rows.append({**view.to_json(), "entry": tester.id, "tester": tester.name})
    current_result().set_details(
        {
            "id": SINGLETS_FOLDER,
            "kind": "singlets",
            "testers": [summary(t) for t in testers],
            "file_list": rows,
        }
    )
    human_output(f"{SINGLETS_FOLDER}: {len(testers)} testers")
    for row in rows:
        human_output(f"  {row['tester']}: {row['path']}")


def _report_walk(plan: dict[str, Any]) -> None:
    """Say where the scan stopped early and how many links it skipped."""
    if limited := plan.get("limited"):
        human_output(
            f"Stopped at the {limited['reason']} limit ({limited['limit']:,}); "
            "scan the folders below it separately to find the rest."
        )
    if links := plan.get("skipped_links"):
        human_output(
            f"Skipped {links:,} symbolic link{'' if links == 1 else 's'}; "
            "scan the folders they point to, or name the files, to include them."
        )


@without_dataless_materialization()
def run_scan(params: LibraryScanParams) -> None:
    missing = [str(p) for p in params.paths if not p.exists()]
    if missing:
        raise WGSExtractError(f"Not found: {', '.join(missing)}")
    plan = scan(
        list(params.paths),
        entries(params.library),
        params.library,
        layout=params.layout,  # type: ignore[arg-type]
        origin_mode=params.origin_mode,  # type: ignore[arg-type]
    )
    current_result().set_details(plan)
    _report_walk(plan)
    human_output(
        f"{len(plan['entries'])} entries and {len(plan['singlets'])} Microarray "
        "Singlets proposed (nothing added yet):"
    )
    for item in [*plan["entries"], *plan["singlets"]]:
        into = f" -> add to {item['existing']}" if item.get("existing") else ""
        human_output(
            f"  {item['name']}: {len(item['files'])} files in {item['folder']}{into}"
        )


def _report_changes(done: list[dict[str, Any]]) -> None:
    done = [item for item in done if item["created"] or item["added"]]
    current_result().set_details({"changed": done})
    for item in done:
        verb = "Made" if item["created"] else "Updated"
        count = len(item["added"])
        human_output(
            f"{verb} {item['id']}: {count} file{'' if count == 1 else 's'} added"
        )
    if not done:
        human_output("Nothing new to add.")


@without_dataless_materialization()
def run_import(params: LibraryImportParams) -> None:
    if is_cloud_offline_path(params.plan):
        raise OnlineOnlyError(params.plan)
    try:
        plan = json.loads(params.plan.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        if dataless_read_refused(e):
            raise OnlineOnlyError(params.plan) from e
        raise UsageError(f"Can't read the plan {params.plan}: {e}") from None
    if isinstance(plan, dict) and isinstance(plan.get("details"), dict):
        plan = plan["details"]  # a whole 'scan --json' result
    if not isinstance(plan, dict):
        raise UsageError(f"{params.plan} is not a My Genomes plan.")
    _report_changes(apply_plan(plan, params.library))


@without_dataless_materialization()
def run_add(params: LibraryAddParams) -> None:
    if params.entry is not None:
        target = entry(params.entry, params.library)
        files = [
            catalog_file(p, params.library, role=params.role or "", user=True)
            for p in params.paths
        ]
        added = add_files(target, files)
        target.save()
        _report_changes(
            [
                {
                    "id": target.id,
                    "name": target.name,
                    "created": False,
                    "added": [str(f.path) for f in added],
                }
            ]
        )
        return
    if not params.paths:
        made = create_entry(str(params.name), params.kind, params.library)  # type: ignore[arg-type]
        _report_changes(
            [{"id": made.id, "name": made.name, "created": True, "added": []}]
        )
        return
    for path in params.paths:
        if path.is_file() and is_cloud_offline_path(path):
            raise UsageError(online_only_message(path))
    plan = scan(
        list(params.paths),
        entries(params.library),
        params.library,
        layout=params.layout,  # type: ignore[arg-type]
        origin_mode=params.origin_mode,  # type: ignore[arg-type]
    )
    proposals = [*plan["entries"], *plan["singlets"]]
    if params.only:
        unknown = set(params.only) - {p["key"] for p in proposals}
        if unknown:
            raise UsageError(
                f"No proposal {', '.join(sorted(unknown))}; scan the PATHs again."
            )
        for p in proposals:
            p["include"] = p["key"] in params.only
        proposals = [p for p in proposals if p["include"]]
    if params.name and len(proposals) == 1:
        proposals[0]["name"] = params.name
    _report_walk(plan)
    _report_changes(apply_plan(plan, params.library))


def _file_owners(
    entry_id: str, paths: list[Path], library: Path | None
) -> list[tuple[Entry, list[Path]]]:
    """The entries the files belong to, each with its files: the one entry
    named, or for the Microarray Singlets each file's own tester."""
    if entry_id.strip("/") != SINGLETS_FOLDER:
        return [(entry(entry_id, library), paths)]
    testers = [e for e in entries(library) if e.kind == "microarray"]
    owners: dict[str, tuple[Entry, list[Path]]] = {}
    for path in paths:
        owner = next(
            (
                t
                for t in testers
                if t.find(path) or path.absolute().is_relative_to(t.folder)
            ),
            None,
        )
        if owner is None:
            raise UsageError(f"{path} is not a file of the Microarray Singlets.")
        owners.setdefault(owner.id, (owner, []))[1].append(path)
    return list(owners.values())


def run_remove(params: LibraryRemoveParams) -> None:
    if params.file:
        removed: list[Path] = []
        for target, paths in _file_owners(
            params.entry, [Path(p) for p in params.file], params.library
        ):
            removed += remove_files(target, paths)
            target.save()
        shown = params.entry.strip("/")
        current_result().set_details(
            {"id": shown, "removed": [str(p) for p in removed]}
        )
        human_output(f"Removed {len(removed)} file(s) from {shown}; none deleted.")
        return
    target = entry(params.entry, params.library)
    deleted = remove_entry(target, remove_outputs=params.remove_outputs)
    current_result().set_details({"id": target.id, "deleted": deleted})
    human_output(
        f"Removed {target.id} from the library"
        + (f" and deleted {len(deleted)} of its outputs." if deleted else ".")
    )


def _set_origins(params: LibrarySetParams) -> list[Entry]:
    """Mark the files ``--lab`` and ``--generated`` name on the entries that
    hold them, unsaved, so a single entry is saved once with its other
    changes."""
    lab: Origin = "lab"
    generated: Origin = "generated"
    marks = [(Path(p), lab) for p in params.lab or ()] + [
        (Path(p), generated) for p in params.generated or ()
    ]
    if not marks:
        return []
    library = params.library
    changed = []
    for target, paths in _file_owners(
        params.entry, [path for path, _ in marks], params.library
    ):
        for path in paths:
            origin = next(o for p, o in marks if p == path)
            set_origin(target, path, origin, library)
        changed.append(target)
    return changed


def _save_testers(testers: list[Entry]) -> None:
    """Save each Microarray Singlets tester's own catalog. One refused because
    the app saved it meanwhile says which testers were already saved."""
    saved: list[str] = []
    for tester in testers:
        try:
            tester.save()
        except GenomeConfigChanged as error:
            if not saved:
                raise
            raise GenomeConfigChanged(
                f"{error} The changes to {', '.join(saved)} were already saved; "
                "running the same command again is safe."
            ) from error
        saved.append(tester.id)


def run_set(params: LibrarySetParams) -> None:
    changed = _set_origins(params)
    if params.entry.strip("/") == SINGLETS_FOLDER:
        _save_testers(changed)
        current_result().set_details(
            {"id": SINGLETS_FOLDER, "changed": [t.id for t in changed]}
        )
        human_output(f"Updated {len(changed)} Microarray Singlets tester(s).")
        return
    target = changed[0] if changed else entry(params.entry, params.library)
    set_entry_metadata(
        target,
        name=params.name,
        sample_id=params.sample_id,
        first_tested=params.first_tested,
    )
    set_primary_defaults(
        target,
        tuple(Path(path) for path in params.primary or ()),
        r1=params.r1,
        r2=params.r2,
    )
    target.save()
    if params.sex is not None:
        sex = FACTS["sex"].normalize(params.sex)
        SampleWorkspace(target.folder).set_overrides({"sex": sex})
    details = summary(target)
    current_result().set_details(details)
    human_output(f"Updated {target.id}: {details['name']}")


def run_migrate(params: LibraryMigrateParams) -> None:
    from wgsextract_cli.core.command_migration import migrate_workspace

    summary_result = migrate_workspace(
        params.paths,
        library=params.mygenomes_library,
    )
    current_result().set_details(summary_result.to_dict())
    message = (
        f"Command-name migration (v{summary_result.version}): "
        f"scanned {summary_result.scanned} JSON file(s), "
        f"rewrote {summary_result.rewritten}, "
        f"left {summary_result.unchanged} unchanged, "
        f"skipped {summary_result.skipped}."
    )
    if summary_result.skipped_roots:
        skipped_list = ", ".join(summary_result.skipped_roots)
        message += (
            f" Skipped {len(summary_result.skipped_roots)} locked folder(s): "
            f"{skipped_list} (stop the running server and re-run to migrate it)."
        )
    human_output(message)


__all__ = [
    "run_add",
    "run_import",
    "run_list",
    "run_migrate",
    "run_remove",
    "run_scan",
    "run_set",
    "run_show",
]
