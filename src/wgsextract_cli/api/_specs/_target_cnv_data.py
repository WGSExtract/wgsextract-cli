"""GIAB track catalog and cache paths shared by target-CNV specs and runners."""

from collections.abc import Iterator
from pathlib import Path

GIAB_ROOT = (
    "https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab/release/"
    "genome-stratifications/v3.5"
)


ASSEMBLIES = {"hg19": "GRCh37", "hg38": "GRCh38", "t2t": "CHM13"}


TRACKS = (
    ("SegmentalDuplications", "segdups"),
    ("Mappability", "lowmappabilityall"),
)


DIGESTS = {
    "hg19": (
        "59a73c1381e066c51b742cd8213f018888318371a5d9389651bd671912cd79be",
        "0f8e4d735bdc64300131481f92b575d4535215b47ff44d74280be0275150bec6",
    ),
    "hg38": (
        "09ac029a7d0d681a9f0ed6581a6bc10fc708a834bc3f91c46a9bef504f6055c5",
        "593b1e126f9cc3d2bdeedc9ab2e61ea97fe2b21102db46d4607aa86ca0c897b0",
    ),
    "t2t": (
        "2e88c01ea7a1c6f85cdd72a3a0400df81c00f538e7d14f139568af1b4ea4cc2e",
        "5a95c5a51d64db674fb272fe70c98c27ccacdfcf7f63ae5b47eff6b21f8bae50",
    ),
}


def giab_tracks(build: str) -> Iterator[tuple[str, str, str]]:
    assembly = ASSEMBLIES[build]
    for (folder, suffix), digest in zip(TRACKS, DIGESTS[build], strict=True):
        filename = f"{assembly}_{suffix}.bed.gz"
        yield filename, f"{GIAB_ROOT}/{assembly}@all/{folder}/{filename}", digest


def mask_cache() -> Path:
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library
    from wgsextract_cli.core.ref_library.layout import downloads_dir

    return downloads_dir(resolve_reference_library()) / "target-cnv-giab-v3.5"


def mask_cache_paths() -> Iterator[Path]:
    cache = mask_cache()
    yield cache
    yield cache.parent
    for build in ASSEMBLIES:
        for filename, _, _ in giab_tracks(build):
            yield from _track_paths(cache / filename)


def _track_paths(path: Path) -> Iterator[Path]:
    yield path
    for suffix in (".partial", ".partial.source", ".partial.segments", ".lock.guard"):
        yield path.with_name(path.name + suffix)
