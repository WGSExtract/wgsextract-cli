"""What a run does to the My Genomes library: where its outputs go, and what
it records in the entry its input belongs to.

A run whose primary input belongs to a genome entry (a file catalogued for
it, or a file in its folder) writes its outputs to the entry's folder unless
config.toml sets an output_directory, so a person's outputs stay together and
the lab's folder is left alone. After the run, outputs written anywhere else
are catalogued for the entry, and the top-level figures ``info`` measured for
a file (depth, reads, sex, ...) are kept with it for the library's tables.

Microarray Singlets are left out: a tester's raw data is listed there, and
what is made from it goes beside it as before."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from pathlib import Path

from wgsextract_cli.core.command_renames import canonical_command
from wgsextract_cli.core.mygenomes.catalog import (
    CatalogFile,
    Entry,
    library_root,
    now,
    path_key,
)
from wgsextract_cli.core.mygenomes.files import (
    BOOKKEEPING,
    classify,
    is_hidden,
    is_index,
)

# Folders inside an entry that hold run records, not results.
RECORD_FOLDERS = frozenset({"manifests"})
_RECORD_SUFFIXES = (".manifest.json", ".wgse_info.json", ".result.json")
# Commands whose metrics describe their input file, and the figures kept from
# them: (metric, stats key, decimals; None keeps the value as it is).
_STATS: dict[str, tuple[tuple[str, str, int | None], ...]] = {
    "info": (
        ("ard_mapped", "depth", 1),
        ("sequencing_type", "sequencing_type", None),
        ("ard_wes", "wes_depth", 1),
        ("reads_mapped_m", "reads_m", 1),
        ("gbases_mapped", "gbases", 1),
        ("avg_read_len", "read_length", 0),
        ("is_paired", "paired", None),
        ("sequencer", "sequencer", None),
        ("reference_model", "reference", None),
        ("sex", "sex", None),
    ),
    "info chip": (
        ("probes", "probes", None),
        ("nocalls", "nocalls", None),
        ("revision", "chip", None),
    ),
}


def _inside(path: Path, folder: Path) -> bool:
    key, base = path_key(path), path_key(folder)
    return key == base or key.startswith(base.rstrip(os.sep) + os.sep)


def owning_entry(path: Path, root: Path | None = None) -> Entry | None:
    """The genome entry ``path`` belongs to: the innermost entry whose folder
    holds it, else one that catalogues it. None outside the library."""
    from wgsextract_cli.core.mygenomes.library import entries

    root = root or library_root()
    if not root.is_dir():
        return None
    found = [e for e in entries(root) if e.kind == "genome"]
    holding = [e for e in found if _inside(path, e.folder)]
    if holding:
        best = max(holding, key=lambda e: len(path_key(e.folder)))
        return None if best.is_excluded(path) else best
    return next((e for e in found if e.find(path) is not None), None)


def entry_output_folder(source: Path) -> Path | None:
    """The folder outputs made from ``source`` go to by default: its genome
    entry's folder, or None when it belongs to none (or the library can't be
    read, which never stops a run)."""
    try:
        found = owning_entry(source)
    except (OSError, ValueError) as e:
        logging.debug(f"My Genomes library not consulted for {source}: {e}")
        return None
    return found.folder if found else None


def is_record(path: Path) -> bool:
    """A run record or index, not a result: never catalogued."""
    name = path.name.lower()
    return (
        name in BOOKKEEPING
        or name.endswith(_RECORD_SUFFIXES)
        or is_index(path)
        or is_hidden(path)
        or path.parent.name.lower() in RECORD_FOLDERS
    )


def _stats(command: str, metrics: Mapping[str, object]) -> dict[str, object]:
    kept: dict[str, object] = {}
    for metric, key, digits in _STATS.get(canonical_command(command), ()):
        value = metrics.get(metric)
        if value is None or value == "":
            continue
        if digits is not None and isinstance(value, int | float):
            if isinstance(value, bool):
                continue
            value = round(float(value), digits) if digits else int(round(value))
        if isinstance(value, str | int | float | bool):
            kept[key] = value
    return kept


def _catalogued(entry: Entry, path: Path, origin: str) -> CatalogFile:
    """The entry's catalog record for ``path``, added when it has none."""
    found = entry.find(path)
    if found is None:
        role, archive = classify(path)
        found = CatalogFile(
            path,
            role,
            "generated" if origin == "generated" else "lab",
            archive=archive,
            added=now(),
        )
        entry.files.append(found)
    return found


def record_run(
    command: str,
    status: str,
    inputs: Iterable[str],
    outputs: Iterable[str],
    metrics: Mapping[str, object],
) -> Entry | None:
    """Catalogue a finished run's outputs for the entry its primary input
    belongs to, and keep the figures it measured for that input. Returns the
    entry when it changed."""
    from wgsextract_cli.core.output_location import primary_input

    if status != "ok":
        return None
    source = primary_input(list(inputs))
    if source is None:
        return None
    entry = owning_entry(source)
    if entry is None:
        return None
    changed = False
    for text in outputs:
        path = Path(text)
        if (
            not path.is_file()
            or is_record(path)
            or _inside(path, entry.folder)  # its folder's files are its own
            or entry.find(path) is not None
            or entry.is_excluded(path)
        ):
            continue
        made = _catalogued(entry, path, "generated")
        stat = path.stat()
        made.size, made.mtime = stat.st_size, int(stat.st_mtime)
        changed = True
    stats = _stats(command, metrics)
    if stats and source.is_file():
        origin = "generated" if _inside(source, entry.folder) else "lab"
        record = entry.find(source) or _catalogued(entry, source, origin)
        merged = {**record.stats, **stats}
        if merged != record.stats:
            record.stats = merged
            changed = True
    if changed:
        entry.save()
    return entry if changed else None


def record_result(result: object) -> None:
    """``record_run`` for a CommandResult; a library it can't update is
    logged, never an error of the run."""
    try:
        record_run(
            str(getattr(result, "command", "")),
            str(getattr(result, "status", "")),
            [r.path for r in getattr(result, "inputs", [])],
            [r.path for r in getattr(result, "outputs", [])],
            dict(getattr(result, "metrics", {}) or {}),
        )
    except Exception as e:  # noqa: BLE001 - the run itself succeeded
        logging.warning(f"Could not update the My Genomes library: {e}")
