"""The bundled genetic map and its generator (#2162)."""

import io

import pytest

from scripts.build_genetic_map import chain_blocks, cumulative, lift
from wgsextract_cli.core.chromosomes import autosome_lengths
from wgsextract_cli.core.genetic_map import bundled_genetic_map, parse_genetic_map
from wgsextract_cli.core.utils import WGSExtractError


def test_interval_length_interpolates_and_is_flat_beyond_the_ends() -> None:
    genetic_map = parse_genetic_map(
        "chromosome\tposition\tcm\n1\t100\t0.5\n1\t200\t2.5\n1\t400\t3.5\n", "hg38"
    )
    assert genetic_map.length_cm("chr1", 151, 300) == pytest.approx(1.5)
    assert genetic_map.length_cm("1", 1, 1000) == 3.0
    # Adjacent intervals add up: no base is counted twice or missed.
    assert genetic_map.length_cm("1", 1, 150) + genetic_map.length_cm(
        "1", 151, 1000
    ) == pytest.approx(3.0)


@pytest.mark.parametrize("row", ["1\t100\t3.0", "1\t300\t2.0"])
def test_a_map_that_runs_backwards_is_refused(row: str) -> None:
    text = f"chromosome\tposition\tcm\n1\t100\t0.5\n1\t200\t2.5\n{row}\n"
    with pytest.raises(WGSExtractError, match="runs backwards at 1:"):
        parse_genetic_map(text, "hg38")


@pytest.mark.parametrize("build", ["hg19", "hg38", "t2t"])
def test_bundled_map_covers_every_autosome_within_its_bounds(build: str) -> None:
    genetic_map = bundled_genetic_map(build)
    lengths = autosome_lengths(build)
    assert genetic_map is not None and lengths is not None
    assert genetic_map.chromosomes.keys() == lengths.keys()
    for name, (positions, _cms) in genetic_map.chromosomes.items():
        assert positions[-1] <= lengths[name]
        assert lengths[name] - positions[-1] <= 500_000
    # Lifting must not lose map length: the source totals 3,462 cM.
    total = sum(genetic_map.length_cm(c, 1, n) for c, n in lengths.items())
    assert total == pytest.approx(3462, abs=5)


def test_generator_averages_sexes_and_cuts_the_last_window() -> None:
    maternal = {0: 2.0, 1_000_000: 4.0}
    paternal = {0: 1.0, 1_000_000: 0.0}
    assert cumulative(maternal, paternal, 1_800_000) == [
        (0, 0.0),
        (1_000_000, 1.5),
        (1_800_000, pytest.approx(3.1)),
    ]
    with pytest.raises(SystemExit, match="do not cover"):
        cumulative(maternal, paternal, 2_600_000)
    del maternal[0], paternal[0]
    with pytest.raises(SystemExit, match="not contiguous"):
        cumulative(maternal, paternal, 1_800_000)


def test_generator_lifts_edges_across_gaps_and_inversions() -> None:
    chain = io.StringIO(
        # Aligned, then 200 kb absent from the target, then aligned.
        "chain 9 chr1 9000000 + 0 4000000 chr1 9000000 + 100 3800100 1\n"
        "900000\t200000\t0\n2900000\n\n"
        # A translocated piece lands behind its neighbours.
        "chain 8 chr1 9000000 + 4100000 5100000 chr1 9000000 + 1000 1001000 2\n"
        "1000000\n\n"
        "chain 7 chr1 9000000 + 6000000 7000000 chr1 9000000 - 0 1000000 3\n"
        "1000000\n\n"
        "chain 6 chr1 9000000 + 7000000 8000000 chr2 9000000 + 0 1000000 4\n"
        "1000000\n"
    )
    blocks = chain_blocks(chain)["1"]
    points = [(i * 1_000_000, float(i)) for i in range(9)]
    assert lift(points, blocks) == [
        (100, 0.0),
        # The edge at 1 Mb moved to the gap's left side, 0.9 Mb and 0.9 cM.
        (900_100, pytest.approx(0.9)),
        (1_800_100, 2.0),
        (2_800_100, 3.0),
        (3_800_100, 4.0),
    ]
