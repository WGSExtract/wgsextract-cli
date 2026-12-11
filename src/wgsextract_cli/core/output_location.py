"""Where outputs go when config.toml sets no output_directory.

A lab delivers primary files: a BAM or CRAM, FASTQs, VCFs or a raw microarray
file, maybe with their indexes. The folder holding them is the lab's results
and is treated as immutable: outputs go to a ``WGSEv6/`` folder inside it, so
the original folder and its ``WGSEv6/`` together are the person's genome file
set. An input already in a
``WGSEv6/`` folder (or the ``wgse/`` folder of
releases up to v0.8.8) was made by this tool, and further outputs go beside it.

Only an index that must sit beside its file (.bai, .crai, .tbi, ...) is ever
written in the lab's folder, unless the user points output_directory there.
Machine-readable metadata (``*.manifest.json`` and ``*.wgse_info.json``) goes
into a ``manifests/`` subfolder of the output directory: when a run writes an
index into the lab's folder, its manifest goes to the output directory's
``manifests/``. (``sign create`` writes beside its inputs by design.)"""

import hashlib
import logging
import os
import stat
from collections.abc import Callable, Iterable
from os import PathLike, fspath
from pathlib import Path
from typing import Literal, NamedTuple
from zipfile import BadZipFile, ZipFile

from wgsextract_cli.core.paths import PathInput, absolute_path, expand_path

OUTPUT_FOLDER = "WGSEv6"
# Folders this tool made, compared case-insensitively: ``wgse`` is the name
# releases up to v0.8.8 used, so their outputs don't get a nested ``WGSEv6/``.
LEGACY_OUTPUT_FOLDER = "wgse"
_OUTPUT_FOLDERS = frozenset({OUTPUT_FOLDER.lower(), LEGACY_OUTPUT_FOLDER})
# Commands whose outputs belong beside the files they describe, as an index
# does: a checksum manifest (and its signature) lists the files around it.
BESIDE_INPUT_COMMANDS = frozenset({"sign create"})

_COMPRESSED = (".gz", ".bgz", ".zip", ".bz2", ".xz", ".zst")
# The primary file kinds, in the order that picks the output folder when a
# command reads more than one: alignments, then reads, then variants, then
# microarray results.
_KINDS: tuple[tuple[str, ...], ...] = (
    (".bam", ".cram", ".sam"),
    (".fastq", ".fq", ".ora"),
    (".vcf", ".bcf", ".gvcf"),
    (".txt", ".csv", ".tsv", ".dfna"),
)


def primary_rank(path: str | PathLike[str]) -> int | None:
    """The primary file kind's rank (0 = alignment ... 3 = microarray), or
    None for any other file (a reference FASTA, an index, a folder)."""
    name = Path(fspath(path)).name.lower()
    if name.endswith(".zip"):
        try:
            with ZipFile(path) as archive:
                members = [
                    item
                    for item in archive.infolist()
                    if not item.is_dir()
                    and not Path(item.filename).name.startswith(".")
                    and "__MACOSX" not in item.filename
                ]
                if (
                    len(members) == 1
                    and Path(members[0].filename).suffix.lower() in _KINDS[3]
                ):
                    return 3
        except (OSError, BadZipFile):
            pass
        return None
    for suffix in _COMPRESSED:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    for rank, suffixes in enumerate(_KINDS):
        if name.endswith(suffixes):
            return rank
    return None


def _is_local(value: str) -> bool:
    return "://" not in value


def primary_input(values: Iterable[object]) -> Path | None:
    """The input that decides the output folder: the first of the highest
    ranked primary files among ``values`` (paths, or tuples of them)."""
    best: tuple[int, Path] | None = None
    for value in _flatten(values):
        text = expand_path(fspath(value))
        if not text or not _is_local(text):
            continue
        rank = primary_rank(text)
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, absolute_path(text))
    return best[1] if best else None


class OutputFallback(NamedTuple):
    reason: Literal["not_allowed", "not_writable"]
    lab_folder: Path
    destination: Path

    def message(self, destination: str | Path | None = None) -> str:
        why = (
            "isn't in your allowed folders"
            if self.reason == "not_allowed"
            else "isn't writable"
        )
        return f"The lab folder {self.lab_folder} {why}. Output folder: {destination or self.destination}"


def workspace_output_directory() -> Path:
    from wgsextract_cli.core.users_workspace import users_workspace

    return users_workspace() / "output"


def fallback_output_directory(source: Path, root: Path) -> Path:
    # The readable stem is not unique: independent lab folders often deliver
    # files named sample.bam. Use the canonical input path to separate them.
    identity = os.fsencode(os.path.normcase(str(source.resolve())))
    digest = hashlib.sha256(identity).hexdigest()[:20]
    stem = source.stem[:48].rstrip(". ")
    return root / f"{stem}-{digest}"


def _writable_directory(folder: Path) -> bool:
    # Estimates and API parameter binding must not create directories or files.
    for ancestor in (folder, *folder.parents):
        try:
            mode = ancestor.stat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return (
            stat.S_ISDIR(mode)
            and bool(mode & 0o222)
            and os.access(ancestor, os.W_OK | os.X_OK)
        )
    return False


def default_output_directory(
    values: Iterable[object],
    *,
    on_fallback: Callable[[OutputFallback], None] | None = None,
) -> Path | None:
    """Use a writable, allowed WGSEv6/ beside the primary input, else an input folder under workspace output/."""
    from wgsextract_cli.core import read_scope

    source = primary_input(values)
    if source is None:
        return None
    parent = source.parent
    folder = (
        parent if parent.name.lower() in _OUTPUT_FOLDERS else parent / OUTPUT_FOLDER
    )
    reason: Literal["not_allowed", "not_writable"]
    if not read_scope.may_follow(folder):
        reason = "not_allowed"
    elif (folder == parent or not folder.is_symlink()) and _writable_directory(folder):
        return folder
    else:
        reason = "not_writable"
    notice = OutputFallback(
        reason, parent, fallback_output_directory(source, workspace_output_directory())
    )
    if on_fallback is not None:
        on_fallback(notice)
    else:
        logging.warning(notice.message())
    return notice.destination


def primary_overwrite_warning(
    output: str | PathLike[str], inputs: Iterable[object], outdir: object
) -> str | None:
    """Why ``output``, a primary file kind, may replace a file from the lab:
    it lands in the folder of an input (a lab results folder) that isn't the
    output folder the user chose. None when it doesn't."""
    target = absolute_path(expand_path(fspath(output)))
    if primary_rank(target) is None:
        return None
    if outdir and target.parent == absolute_path(expand_path(fspath(str(outdir)))):
        return None
    lab_folders = {
        absolute_path(expand_path(fspath(value))).parent
        for value in _flatten(inputs)
        if _is_local(fspath(value)) and primary_rank(value) is not None
    }
    if target.parent not in lab_folders:
        return None
    return (
        f"Wrote {target} into the folder of the lab's original files, where it "
        "could replace one of them. Choose an output folder elsewhere to keep "
        "them untouched."
    )


def make_output_folder(folder: str | PathLike[str]) -> Path | None:
    """Create ``folder`` (and its parents); returns it when this created it."""
    path = Path(expand_path(fspath(folder)))
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True)
    return None if existed else path


def remove_if_empty(folder: Path | None) -> None:
    """Remove an output folder a run created and left empty (it failed, or
    wrote nothing), so no empty WGSEv6/ is left beside the lab's files."""
    if folder is None:
        return
    try:
        folder.rmdir()
    except OSError:
        pass  # it holds the run's files, or is gone already


def _flatten(values: Iterable[object]) -> Iterable[str | PathLike[str]]:
    for value in values:
        if isinstance(value, (list, tuple, set, frozenset)):
            yield from _flatten(value)
        elif isinstance(value, (str, PathLike)) and fspath(value):
            yield value


def single_output_path(
    input_path: PathInput, output: PathInput | None, outdir: PathInput | None, name: str
) -> str:
    """``output``, else ``<outdir>/<name>`` (outdir defaults to the input's
    folder), refusing a path that is the input itself or not a regular file."""
    from wgsextract_cli.core.utils import WGSExtractError

    if output:
        target = absolute_path(expand_path(fspath(output)))
    else:
        folder = expand_path(fspath(outdir)) if outdir else None
        parent = folder or absolute_path(expand_path(fspath(input_path))).parent
        target = absolute_path(Path(parent, name))
    try:
        aliases_input = target.samefile(expand_path(fspath(input_path)))
    except FileNotFoundError:
        aliases_input = False
    if aliases_input:
        raise WGSExtractError(f"Output {target} would overwrite the input.")
    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            raise WGSExtractError(f"Output {target} is not a regular file.")
    except FileNotFoundError:
        pass
    return str(target)
