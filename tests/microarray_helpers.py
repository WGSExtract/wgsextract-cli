"""Typed microarray parameters for tests of the generation helpers."""

from pathlib import Path
from typing import Any

from wgsextract_cli.api.microarray import MicroarrayMakeParams


def kit_text(path: str | Path) -> str:
    """The text of a microarray output: a vendor kit's ``<base>_<format>.zip``
    holds the one ``<base>_<format>.txt`` or ``.csv`` a vendor would export;
    the CombinedKit and reports are plain."""
    import io
    import zipfile

    if Path(path).suffix != ".zip":
        return Path(path).read_text(encoding="utf-8")
    with zipfile.ZipFile(path) as archive:
        (member,) = archive.namelist()
        assert member.startswith(Path(path).stem + "."), member
        # Universal newlines, as Path.read_text gives a plain file.
        with io.TextIOWrapper(archive.open(member), encoding="utf-8") as text:
            return text.read()


def microarray_params(
    input: str | Path = "sample.bam", **values: Any
) -> MicroarrayMakeParams:
    """``MicroarrayMakeParams`` with only the fields a test sets; ``input`` matters
    only to helpers that read it."""
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in values.items()}
    return MicroarrayMakeParams(input=Path(input), **values)


def install_all_sites(
    library: str | Path,
    build: str = "hg19",
    roots: list[str] | None = None,
    *,
    chains: dict[str, str] | None = None,
    lift_to_hg38: str | None = None,
    formats: tuple[str, ...] = (),
) -> str:
    """Stand in for reference bootstrap v1 (#2609): write ``build``'s
    all-sites targets (both naming styles) from the templates under ``roots``
    (default the library) and the bootstrap marker; returns the chr-named path.

    ``chains`` lifts non-GRCh37 templates to GRCh37 (as
    ``collect_template_markers`` takes it); ``lift_to_hg38`` places the
    GRCh37 markers on GRCh38 with that chain, as the release build does."""
    from pyliftover import LiftOver

    from wgsextract_cli.core.constants import BOOTSTRAP_VERSION
    from wgsextract_cli.core.microarray.aadr import _write_target
    from wgsextract_cli.core.microarray.all_sites import all_sites_path
    from wgsextract_cli.core.microarray.targets import collect_template_markers

    library = Path(library)
    markers = collect_template_markers(roots or [str(library)], chains, formats)
    if lift_to_hg38:
        lifter = LiftOver(lift_to_hg38)
        lifted = {}
        for (chrom, pos), marker in markers.items():
            hits = lifter.convert_coordinate(chrom, pos - 1) or []
            if len(hits) == 1:
                lifted[(hits[0][0], hits[0][1] + 1)] = marker
        markers = lifted
    for prefixed in (True, False):
        out = all_sites_path(str(library), build, prefixed)
        out.parent.mkdir(parents=True, exist_ok=True)
        named = {
            (
                (chrom if prefixed else chrom.removeprefix("chr").replace("M", "MT")),
                pos,
            ): m
            for (chrom, pos), m in markers.items()
        }
        _write_target(named, str(out))
    (library / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    return str(all_sites_path(str(library), build))
