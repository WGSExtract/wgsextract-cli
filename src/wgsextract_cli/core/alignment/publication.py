"""Protect alignment inputs and publish complete alignment generations."""

import gzip
import stat
import tempfile
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.alignment.samtools_commands import written_index
from wgsextract_cli.core.atomic_output import publication_lock, publish_output_set
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.paths import PathInput, append_suffix, same_path
from wgsextract_cli.core.sidecar_permissions import apply_source_read_mode

AlignmentFormat = Literal["bam", "cram"]


def alignment_format(file: Path) -> AlignmentFormat | None:
    if not file.is_file():
        return None
    try:
        with file.open("rb") as stream:
            magic = stream.read(4)
        if magic == b"CRAM":
            return "cram"
        if magic.startswith(b"\x1f\x8b"):
            with gzip.open(file, "rb") as stream:
                magic = stream.read(4)
        if magic == b"BAM\x01":
            return "bam"
    except (OSError, EOFError, zlib.error):
        pass  # The alignment tool reports unreadable inputs.
    return None


def alignment_sidecars(
    path: PathInput,
    *,
    fmt: AlignmentFormat | None = None,
    unknown_format: bool = False,
) -> tuple[Path, ...]:
    file = Path(path)
    if not file.name:
        return ()
    fallback = (".csi", ".bai", ".crai") if unknown_format else ()
    suffixes = {".bam": (".csi", ".bai"), ".cram": (".crai",)}.get(
        f".{fmt}" if fmt else file.suffix.lower(), fallback
    )
    return tuple(
        dict.fromkeys(
            index
            for suffix in suffixes
            for index in (append_suffix(file, suffix), file.with_suffix(suffix))
            if index != file
        )
    )


def alignment_unindex_candidates(source: Path) -> tuple[Path, ...]:
    """Candidate index paths ``reads unindex`` checks and removes for ``source``,
    derived from its detected content format rather than its extension."""
    return tuple(
        dict.fromkeys(
            (
                *alignment_sidecars(
                    source, fmt=alignment_format(source), unknown_format=True
                ),
                *(
                    append_suffix(source, suffix)
                    for suffix in (".bai", ".crai", ".csi")
                ),
            )
        )
    )


def refuse_output_aliases(
    outputs: Sequence[PathInput],
    inputs: Sequence[PathInput],
    *,
    input_indexes: bool = True,
) -> None:
    """Reject paths naming an input or its index, including links."""
    article = "the" if len(inputs) == 1 else "an"
    for source in inputs:
        protected = (
            (
                source,
                *alignment_sidecars(
                    source, fmt=alignment_format(Path(source)), unknown_format=True
                ),
            )
            if input_indexes
            else (source,)
        )
        for output in outputs:
            for path in protected:
                # Missing sidecars aren't input files, but an input pathname
                # itself is protected even when the file does not exist yet.
                if path != source and not Path(path).exists():
                    continue
                if same_path(output, path):
                    raise WGSExtractError(
                        f"Output {output} would overwrite {article} input file {path}; "
                        "choose a different output location."
                    )


def guard_alignment_output(
    final: PathInput, *inputs: PathInput, fmt: AlignmentFormat | None = None
) -> None:
    refuse_output_aliases((final, *alignment_sidecars(final, fmt=fmt)), inputs)


def retired_alignment_indexes(
    final: Path,
    *,
    fmt: AlignmentFormat | None = None,
    unknown_format: bool = False,
) -> tuple[Path, ...]:
    indexes = alignment_sidecars(final, fmt=fmt, unknown_format=unknown_format)
    for index in indexes:
        try:
            mode = index.lstat().st_mode
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise WGSExtractError(
                f"Cannot replace {index}: not a regular file or symlink"
            )
    owners = {
        ".bai": (".bam",),
        ".crai": (".cram",),
        ".csi": (".bam", ".gz", ".bgz", ".bcf"),
    }
    for extension, suffixes in owners.items():
        short = final.with_suffix(extension)
        if short not in indexes or not (short.exists() or short.is_symlink()):
            continue
        for suffix in suffixes:
            sibling = final.with_suffix(suffix)
            if sibling == final or not sibling.is_file():
                continue
            if sibling.name.casefold() == final.name.casefold() and same_path(
                sibling, final
            ):
                continue
            raise WGSExtractError(
                f"Cannot replace {final}: {sibling.name} may share {short}."
            )
    return indexes


def publish_alignment(
    staged: Path,
    final: Path,
    *,
    indexed: bool = True,
    preserve_permissions: bool = True,
) -> None:
    files = {}
    fmt = alignment_format(staged)
    if indexed:
        files[Path(written_index(staged, fmt=fmt))] = Path(
            written_index(final, fmt=fmt)
        )
    files[staged] = final
    publish_output_set(
        files,
        retire=retired_alignment_indexes(final, fmt=fmt),
        checkpoint=checkpoint,
        preserve_permissions=preserve_permissions,
    )


@contextmanager
def staged_alignment_output(final: PathInput, *, indexed: bool = True) -> Iterator[str]:
    """Stage in the destination volume and publish only a complete generation."""
    final = Path(final)
    retired_alignment_indexes(final)
    with tempfile.TemporaryDirectory(
        dir=final.parent, prefix=".wgse_alignment_"
    ) as work:
        staged = Path(work, f"alignment{final.suffix}")
        yield str(staged)
        publish_alignment(staged, final, indexed=indexed)


@contextmanager
def staged_alignment_index(alignment: PathInput) -> Iterator[tuple[str, Path]]:
    """Replace the alignment's preferred index without replacing the alignment."""
    file = Path(alignment)
    with publication_lock(file, checkpoint=checkpoint):
        fmt = alignment_format(file)
        final = Path(written_index(file, fmt=fmt))
        obsolete = retired_alignment_indexes(file, fmt=fmt, unknown_format=True)
        refuse_output_aliases([final, *obsolete], [file], input_indexes=False)
        with tempfile.TemporaryDirectory(
            dir=file.parent, prefix=".wgse_index_"
        ) as work:
            staged = Path(work, f"alignment{final.suffix}")
            yield str(staged), final
            apply_source_read_mode(staged, file)
            publish_output_set({staged: final}, retire=obsolete, checkpoint=checkpoint)
