"""Reference and neighbouring index names, without library or process setup."""

import re
from os import fspath
from pathlib import Path

from wgsextract_cli.core.constants import MINIMAP2_INDEX_PRESETS
from wgsextract_cli.core.paths import PathInput

FASTA_EXTENSIONS = (
    ".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz",
    ".fa.bgz", ".fasta.bgz", ".fna.bgz",
)  # fmt: skip
FASTA_SUFFIX_RE = re.compile(r"\.(fa|fasta|fna)(\.(gz|bgz))?$", re.IGNORECASE)


def is_fasta_path(path: PathInput) -> bool:
    return fspath(path).lower().endswith(FASTA_EXTENSIONS)


def fasta_prefix(fasta: PathInput) -> str:
    """Strip the FASTA extension: ref/hg38.fa.gz -> ref/hg38."""
    return FASTA_SUFFIX_RE.sub("", fspath(fasta))


# A genome's download state beside its FASTA, which no tool reads.
DOWNLOAD_STATE_SIDECARS = (".partial", ".partial.source", ".partial.segments")
# Files made from a genome's FASTA beside it: download state, indexes, aligner indexes.
MINIMAP2_SIDECARS = tuple(
    f".{preset}.mmi{suffix}"
    for preset in MINIMAP2_INDEX_PRESETS
    for suffix in ("", ".json")
)
GENOME_SIDECARS = (
    *DOWNLOAD_STATE_SIDECARS,
    ".fai", ".gzi", ".dict", ".alt",
    ".amb", ".ann", ".bwt", ".pac", ".sa", ".bwa.pending", ".bwa.complete",
    ".0123", ".bwt.2bit.64", ".bwa-mem2.pending", ".bwa-mem2.complete",
)  # fmt: skip


def reference_dict_path(fasta: PathInput) -> str:
    """Sequence dictionary path GATK/Picard expect: hg38.fa.gz -> hg38.dict."""
    canonical = fasta_prefix(fasta) + ".dict"
    # Versions before #3160 indexed .bgz inputs without stripping the suffix.
    legacy = fspath(fasta) + ".dict"
    if (
        fspath(fasta).lower().endswith(".bgz")
        and not Path(canonical).is_file()
        and Path(legacy).is_file()
    ):
        return legacy
    return canonical


def reference_indexes(path: Path) -> tuple[Path, ...]:
    """Files that a native tool can derive from the name of a FASTA."""
    return (
        Path(reference_dict_path(path)),
        *(
            Path(f"{path}{suffix}")
            for suffix in (*GENOME_SIDECARS, *MINIMAP2_SIDECARS)
            if suffix not in DOWNLOAD_STATE_SIDECARS
            and not suffix.endswith((".pending", ".complete", ".json"))
        ),
    )
