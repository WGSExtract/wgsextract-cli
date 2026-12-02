"""Protect alignment inputs and publish complete alignment generations."""

import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from wgsextract_cli.core.alignment.samtools_commands import written_index
from wgsextract_cli.core.atomic_output import publication_lock, publish_output_set
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.paths import PathInput, append_suffix, same_path


def alignment_sidecars(
    path: PathInput, *, unknown_format: bool = False
) -> tuple[Path, ...]:
    file = Path(path)
    if not file.name:
        return ()
    fallback = (".csi", ".bai", ".crai") if unknown_format else ()
    suffixes = {".bam": (".csi", ".bai"), ".cram": (".crai",)}.get(
        file.suffix.lower(), fallback
    )
    return tuple(
        dict.fromkeys(
            index
            for suffix in suffixes
            for index in (append_suffix(file, suffix), file.with_suffix(suffix))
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
            (source, *alignment_sidecars(source, unknown_format=True))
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


def guard_alignment_output(final: PathInput, *inputs: PathInput) -> None:
    refuse_output_aliases((final, *alignment_sidecars(final)), inputs)


def retired_alignment_indexes(
    final: Path, *, unknown_format: bool = False
) -> tuple[Path, ...]:
    indexes = alignment_sidecars(final, unknown_format=unknown_format)
    for index in indexes:
        try:
            mode = index.lstat().st_mode
        except FileNotFoundError:
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
            raise WGSExtractError(
                f"Cannot replace {index}: not a regular file or symlink"
            )
    short_csi = final.with_suffix(".csi")
    if short_csi in indexes and (short_csi.exists() or short_csi.is_symlink()):
        # A short CSI may belong to a same-stem compressed VCF.
        for suffix in (".gz", ".bgz", ".bcf"):
            sibling = final.with_suffix(suffix)
            if sibling.is_file():
                raise WGSExtractError(
                    f"Cannot replace {final}: {sibling.name} may share {short_csi}."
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
    if indexed:
        files[Path(written_index(staged))] = Path(written_index(final))
    files[staged] = final
    publish_output_set(
        files,
        retire=retired_alignment_indexes(final),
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
def staged_alignment_index(alignment: PathInput) -> Iterator[str]:
    """Replace the alignment's preferred index without replacing the alignment."""
    file = Path(alignment)
    final = Path(written_index(file))
    with publication_lock(file, checkpoint=checkpoint):
        obsolete = retired_alignment_indexes(file, unknown_format=True)
        refuse_output_aliases([final, *obsolete], [file], input_indexes=False)
        with tempfile.TemporaryDirectory(
            dir=file.parent, prefix=".wgse_index_"
        ) as work:
            staged = Path(work, f"alignment{final.suffix}")
            yield str(staged)
            publish_output_set({staged: final}, retire=obsolete, checkpoint=checkpoint)
