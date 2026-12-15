"""How an alignment was made: duplicates marked, quality binning, the warnings."""

from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.commands.info.render import render_info
from wgsextract_cli.core.alignment import health as health_module
from wgsextract_cli.core.alignment.health import alignment_health, warn_about_alignment

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()


def _bam(
    tmp_path: Path,
    n: int,
    dup_every: int = 0,
    length: int = 100,
    *,
    omit_quals: bool = False,
) -> str:
    """n reads near chr1:20 Mb; every dup_every-th is flagged a duplicate."""
    seq = "ACGT" * (length // 4)
    bam_path = tmp_path / f"s{n}_{dup_every}_{length}_{int(omit_quals)}.bam"
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": 248956422}],
        }
        quals = (
            None
            if omit_quals
            else _pysam.qualitystring_to_array("I#5?" * (length // 4))
        )
        cigar = [(0, length)]
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for i in range(n):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"r{i}"
                seg.flag = 1024 if dup_every and i % dup_every == 0 else 0
                seg.reference_id = 0
                seg.reference_start = 20_000_000 + 50 * i
                seg.mapping_quality = 60
                seg.cigartuples = cigar
                seg.query_sequence = seq
                seg.query_qualities = quals
                out.write(seg)
        _pysam.index(str(bam_path))
        return str(bam_path)
    quals_str = "*" if omit_quals else "I#5?" * (length // 4)
    reads = [
        f"r{i}\t{1024 if dup_every and i % dup_every == 0 else 0}\tchr1\t"
        f"{20_000_001 + 50 * i}\t60\t{length}M\t*\t0\t0\t{seq}\t{quals_str}"
        for i in range(n)
    ]
    return sam_to_bam(["@SQ\tSN:chr1\tLN:248956422", *reads], bam_path)


@pytest.fixture(scope="session")
def _health_bams(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    specs = {
        "marked": (2500, 20, 100, False),
        "unmarked": (2500, 0, 100, False),
        "too_few": (100, 0, 100, False),
        "long_reads": (2500, 0, 2000, True),
    }
    names = tuple(
        name
        for n, dup, length, omit in specs.values()
        for base in (f"s{n}_{dup}_{length}_{int(omit)}.bam",)
        for name in (base, f"{base}.bai")
    )

    def build(root: Path) -> None:
        for n, dup, length, omit in specs.values():
            _bam(root, n, dup_every=dup, length=length, omit_quals=omit)

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "alignment-health"),
        b"alignment-health-bams-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    return {
        key: str(cached / f"s{n}_{dup}_{length}_{int(omit)}.bam")
        for key, (n, dup, length, omit) in specs.items()
    }


@needs_htslib
def test_marked_duplicates_and_quality_levels_are_read(_health_bams):
    health = alignment_health(_health_bams["marked"])
    assert health["duplicates_marked"] is True
    assert health["duplicate_pct"] == 5.0
    assert health["quality_levels"] == 4
    assert health["alt_aware"] is None  # no ALT contigs to judge by


@needs_htslib
def test_unmarked_duplicates_are_recognised_and_warned_about(_health_bams, caplog):
    bam = _health_bams["unmarked"]
    assert alignment_health(bam)["duplicates_marked"] is False
    warn_about_alignment(bam)
    assert "never marked" in caplog.text


@needs_htslib
def test_no_verdict_from_too_few_reads_or_long_reads(_health_bams):
    assert alignment_health(_health_bams["too_few"])["duplicates_marked"] is None
    # PacBio and ONT reads aren't duplicate-marked as a rule.
    assert alignment_health(_health_bams["long_reads"])["duplicates_marked"] is None


def test_unindexed_input_gets_no_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(health_module, "alt_unaware", lambda *_a: None)
    bam = tmp_path / "x.bam"
    bam.write_bytes(b"")
    assert alignment_health(bam) == dict.fromkeys(health_module.HEALTH_KEYS)


def test_info_shows_how_the_alignment_was_made():
    text = render_info(
        {
            "alignment_health": {
                "duplicates_marked": False,
                "quality_levels": 41,
                "alt_aware": False,
            }
        }
    )
    assert "Duplicates Marked           No" in text
    assert "Base Quality Values         41 (full resolution)" in text
    assert "ALT-aware Mapping           No" in text
    marked = render_info(
        {"alignment_health": {"duplicates_marked": True, "duplicate_pct": 3.3,
                              "quality_levels": 4, "alt_aware": True}}
    )  # fmt: skip
    assert "Yes (3.3% of reads" in marked and "4 (binned)" in marked


@needs_htslib
def test_map_and_base_quality_are_sampled(_health_bams):
    # Every read is MAPQ 60 with qualities I (40), # (2), 5 (20) and ? (30).
    health = alignment_health(_health_bams["unmarked"])
    assert health["map_quality"] == [60.0, 0.0]
    assert health["base_quality"] == [50.0, 75.0]


def test_info_shows_map_and_base_quality_as_v5_did():
    text = render_info(
        {"alignment_health": {"map_quality": [13.4, 19.2],
                              "base_quality": [92.3, 99.6]}}
    )  # fmt: skip
    assert "Map Quality                 Q13 ± 19" in text
    assert "Base Quality                92% >=Q30; 100% >=Q20" in text
