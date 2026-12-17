import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from wgsextract_cli.core.builds import build_from_chry_length
from wgsextract_cli.core.temp_directory import scratch_parent
from wgsextract_cli.core.utils import WGSExtractError

_POZ_BUILDS = ("hg19", "hg38", "t2t")
_BEDS = files("wgsextract_cli").joinpath("assets").joinpath("reference").joinpath("poz")


def y_build(contigs: dict[str, int], chromosome: str) -> str | None:
    """hg19, hg38 or t2t from an exact chrY length that chr1 (if any) agrees with."""
    return build_from_chry_length(contigs, chromosome=chromosome, allowed=_POZ_BUILDS)


def poz_intervals(build: str) -> list[tuple[int, int]]:
    """The bundled Poz regions of ``build``: zero-based, half-open."""
    return [
        (int(start), int(end))
        for _, start, end in (
            line.split("\t")
            for line in _BEDS.joinpath(f"{build}.bed")
            .read_text(encoding="utf-8")
            .splitlines()
        )
    ]


@contextmanager
def poz_bed(contigs: dict[str, int], chromosome: str, outdir: str) -> Iterator[str]:
    """Select only exact supported Y assemblies, then adapt the contig name."""
    build = y_build(contigs, chromosome)
    if not build:
        raise WGSExtractError(
            "--poz supports only GRCh37/hg19, GRCh38 and T2T-CHM13v2.0 Y "
            "coordinates. Unknown or inconsistent Y assemblies need an "
            "independently validated BED; use reads extract --region <bed>."
        )
    with tempfile.TemporaryDirectory(
        dir=scratch_parent(outdir), prefix=".poz_"
    ) as directory:
        path = Path(directory, "targets.bed")
        path.write_text(
            "".join(
                f"{chromosome}\t{start}\t{end}\n" for start, end in poz_intervals(build)
            ),
            encoding="utf-8",
            newline="\n",
        )
        yield str(path)
