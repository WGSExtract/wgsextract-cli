"""``ancestry relate --segments`` (#2164) on a synthetic family of known haplotypes."""

from __future__ import annotations

import csv
import gzip
import json
import random
import re
import sys
from collections.abc import Mapping
from itertools import combinations, groupby
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from tests.htslib_helpers import needs_htslib, needs_tools, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.ancestry import _relate_segments, _relate_vcf
from wgsextract_cli.commands.qc import segments as segments_command
from wgsextract_cli.core.result_card import write_card
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError

CHROMOSOMES = {"chr1": 248_956_422, "chr2": 242_193_529}
BLOCK = 1_000_000
STEP = 5_000
# Blocks of sites on each chromosome, starting at base 1.
BLOCKS = 48
# Each person's two haplotypes: founder haplotypes by their first block. The
# aunt and the parent are full siblings; the child is the parent's.
Haplotype = Mapping[str, dict[int, str]]
PEOPLE: dict[str, tuple[Haplotype, Haplotype]] = {
    "grandma": (
        {"chr1": {0: "m1"}, "chr2": {0: "m1"}},
        {"chr1": {0: "m2"}, "chr2": {0: "m2"}},
    ),
    "aunt": (
        {"chr1": {0: "m1", 20: "m2"}, "chr2": {0: "m2"}},
        {"chr1": {0: "f1"}, "chr2": {0: "f1", 30: "f2"}},
    ),
    "parent": (
        {"chr1": {0: "m1"}, "chr2": {0: "m2", 24: "m1"}},
        {"chr1": {0: "f2", 34: "f1"}, "chr2": {0: "f2"}},
    ),
    "child": (
        {"chr1": {0: "m1", 12: "f2", 34: "f1"}, "chr2": {0: "f2", 10: "m2", 24: "f2"}},
        {"chr1": {0: "s1"}, "chr2": {0: "s1"}},
    ),
    "stranger": (
        {"chr1": {0: "u1"}, "chr2": {0: "u1"}},
        {"chr1": {0: "u2"}, "chr2": {0: "u2"}},
    ),
}
somalier_run = [
    needs_htslib,
    needs_tools("somalier"),
    pytest.mark.skipif(sys.platform == "win32", reason="somalier is Unix-only"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]


def founder(haplotype: Haplotype, chromosome: str, block: int) -> str:
    starts = haplotype[chromosome]
    return starts[max(start for start in starts if start <= block)]


def expected_segments(a: str, b: str) -> list[tuple[str, int, int]]:
    """The runs of blocks where two people carry a founder haplotype in common."""
    found = []
    for chromosome in CHROMOSOMES:
        shared = [
            bool(
                {founder(h, chromosome, i) for h in PEOPLE[a]}
                & {founder(h, chromosome, i) for h in PEOPLE[b]}
            )
            for i in range(BLOCKS)
        ]
        for value, run in groupby(range(BLOCKS), key=shared.__getitem__):
            blocks = list(run)
            if value:
                found.append(
                    (chromosome, blocks[0] * BLOCK + 1, (blocks[-1] + 1) * BLOCK)
                )
    return found


def write_vcf(
    path: Path,
    people: list[str] | None,
    genotypes: dict[str, list[str]],
    *,
    blocks: int = BLOCKS,
) -> Path:
    """An all-sites VCF of ``people``, or the panel itself (None)."""
    lines = ["##fileformat=VCFv4.2"]
    lines += [f"##contig=<ID={c},length={n}>" for c, n in CHROMOSOMES.items()]
    lines += [
        '##INFO=<ID=AF,Number=A,Type=Float,Description="Allele frequency">',
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        "\t".join(
            ["#CHROM", "POS", "ID", "REF", "ALT", "QUAL", "FILTER", "INFO"]
            + (["FORMAT", *people] if people else [])
        ),
    ]
    row = 0
    for chromosome in CHROMOSOMES:
        for pos in range(STEP // 2, blocks * BLOCK, STEP):
            cells = [chromosome, str(pos), ".", "A", "G", ".", "PASS", "AF=0.3"]
            if people:
                cells += ["GT", *(genotypes[p][row] for p in people)]
            lines.append("\t".join(cells))
            row += 1
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def family(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """panel.vcf, a joint VCF of parent and child, and one VCF per other person."""
    folder = tmp_path_factory.mktemp("segments-family")
    rng = random.Random(2164)
    names = {
        name
        for haplotypes in PEOPLE.values()
        for haplotype in haplotypes
        for starts in haplotype.values()
        for name in starts.values()
    }
    genotypes: dict[str, list[str]] = {person: [] for person in PEOPLE}
    for chromosome in CHROMOSOMES:
        for pos in range(STEP // 2, BLOCKS * BLOCK, STEP):
            alleles = {name: int(rng.random() < 0.3) for name in sorted(names)}
            for person, haplotypes in PEOPLE.items():
                a, b = (
                    alleles[founder(h, chromosome, (pos - 1) // BLOCK)]
                    for h in haplotypes
                )
                genotypes[person].append("./." if rng.random() < 0.02 else f"{a}/{b}")
    write_vcf(folder / "panel.vcf", None, genotypes)
    # somalier wants a FASTA, but reads no sequence for a VCF.
    write_fasta(folder / "ref.fa", dict.fromkeys(CHROMOSOMES, "A" * 100))
    write_vcf(folder / "joint.vcf", ["parent", "child"], genotypes)
    for person in ("grandma", "aunt", "stranger"):
        write_vcf(folder / f"{person}.vcf", [person], genotypes)
    return folder


def relate(family: Path, outdir: Path, *inputs: Path, **params: Any) -> CommandResult:
    return api.ancestry.relate(
        api.AncestryRelateParams(
            inputs=inputs,
            ref=family / "ref.fa",
            sites=family / "panel.vcf",
            outdir=outdir,
            ancestry=False,
            **params,
        )
    )


def read_table(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as source:
        return list(csv.DictReader(source, delimiter="\t"))


def read_pairs(outdir: Path) -> dict[frozenset[str], dict[str, str]]:
    rows = read_table(outdir / "relate.pairs.tsv")
    return {frozenset((r["sample_a"], r["sample_b"])): r for r in rows}


class TestRelateSegments:
    pytestmark = somalier_run

    def test_every_pair_recovers_its_planted_segments(
        self, family: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prepared: list[str] = []
        prepare = _relate_vcf.prepare

        def counted(vcf: str, *args: Any, **kwargs: Any) -> object:
            prepared.append(Path(vcf).name)
            return prepare(vcf, *args, **kwargs)

        monkeypatch.setattr(_relate_vcf, "prepare", counted)
        inputs = [family / f"{n}.vcf" for n in ("joint", "grandma", "aunt", "stranger")]
        result = relate(
            family,
            tmp_path,
            *inputs,
            segments=True,
            segment_sites=family / "panel.vcf",
            segment_block_size=BLOCK,
        )

        # One read per file serves the sketch and all of its pairs.
        assert sorted(prepared) == sorted(p.name for p in inputs)
        pairs = read_pairs(tmp_path)
        assert set(pairs) == {frozenset(p) for p in combinations(PEOPLE, 2)}
        for pair, row in pairs.items():
            a, b = sorted(pair)
            segments = read_table(tmp_path / row["segments_file"])
            found = [
                (s["chromosome"], int(s["start"]), int(s["end"])) for s in segments
            ]
            assert found == expected_segments(a, b), pair
            assert int(row["segments"]) == len(found)
            assert float(row["segment_total_mb"]) == pytest.approx(
                sum(end - start + 1 for _c, start, end in found) / 1e6
            )
            assert row["segments_skipped"] == ""
        # The fixture covers whole-chromosome, partial and no sharing.
        assert [
            pairs[frozenset(p)]["segments"]
            for p in (("parent", "child"), ("aunt", "child"), ("aunt", "stranger"))
        ] == ["2", "4", "0"]
        assert len({row["segments_file"] for row in pairs.values()}) == len(pairs)
        assert not [w for w in result.warnings if w.code == "segments_skipped"]

        card = tmp_path / "relate.card.html"
        write_card(result, card)
        links = re.findall(r'href="([^"]+segments\.tsv)"', card.read_text("utf-8"))
        assert {(card.parent / link).resolve() for link in links} == {
            (tmp_path / row["segments_file"]).resolve() for row in pairs.values()
        }

    def test_a_pair_matches_qc_segments(self, family: Path, tmp_path: Path) -> None:
        a, b = family / "grandma.vcf", family / "aunt.vcf"
        panel = tmp_path / "other-name.vcf"
        panel.write_bytes((family / "panel.vcf").read_bytes())
        relate(
            family,
            tmp_path / "relate",
            a,
            b,
            segments=True,
            segment_sites=panel,
            segment_block_size=BLOCK,
            segment_min_cm=20.0,
        )
        api.qc.segments(
            api.QcSegmentsParams(
                input=a,
                input2=b,
                sites=panel,
                outdir=tmp_path / "qc",
                block_size=BLOCK,
                min_cm=20.0,
            )
        )
        [table] = (tmp_path / "relate").glob("segments_*/*/segments.tsv")
        [expected] = (tmp_path / "qc").glob("segments_*/segments.tsv")
        assert table.read_bytes() == expected.read_bytes()
        assert len(read_table(table)) > 1
        summaries = [
            json.loads((p.parent / "summary.json").read_text("utf-8"))
            for p in (table, expected)
        ]
        for fact in summaries[0]["inputs"]:
            del fact["sample"]
        assert summaries[0] == summaries[1]
        assert summaries[0]["build"] == "hg38"
        assert summaries[0]["chromosome_lengths"] == CHROMOSOMES
        blocks = [
            gzip.decompress((p.parent / "blocks.tsv.gz").read_bytes())
            for p in (table, expected)
        ]
        assert blocks[0] == blocks[1]

    def test_skipped_pairs_say_why(self, family: Path, tmp_path: Path) -> None:
        panel = family / "panel.vcf"
        other_build = tmp_path / "grandma.vcf"
        other_build.write_text(
            (family / "grandma.vcf")
            .read_text("utf-8")
            .replace("248956422", "249250621"),
            encoding="utf-8",
        )
        first = relate(family, tmp_path / "sketch", family / "stranger.vcf")
        [sketch] = [Path(o.path) for o in first.outputs if o.role == "somalier_sketch"]

        # At the default 100 kb, no block holds enough of these sites.
        result = relate(
            family,
            tmp_path / "out",
            family / "joint.vcf",
            other_build,
            sketch,
            segments=True,
            segment_sites=panel,
        )

        pairs = read_pairs(tmp_path / "out")
        reasons = {pair: row["segments_skipped"] for pair, row in pairs.items()}
        assert "where 100 are needed" in reasons[frozenset(("parent", "child"))]
        assert (
            "grandma: Every VCF input and --segment-sites need the same"
            in reasons[frozenset(("parent", "grandma"))]
        )
        assert (
            "stranger: a .somalier sketch has too few sites"
            in reasons[frozenset(("child", "stranger"))]
        )
        both = reasons[frozenset(("grandma", "stranger"))]
        assert "grandma: " in both and "stranger: " in both
        assert all(
            row["segments"] == row["segments_file"] == "" for row in pairs.values()
        )
        # Relatedness is still reported, and no empty run folder is left.
        assert all(row["relatedness"] for row in pairs.values())
        assert list((tmp_path / "out").glob("segments_*")) == []
        [warning] = [w for w in result.warnings if w.code == "segments_skipped"]
        assert warning.details == {"skipped": 6, "pairs": 6}
        assert "Segments not compared for 1 pair: too few SNPs" in result.text
        assert "Segments not compared for 3 pairs: grandma: Every" in result.text


@needs_htslib
def test_a_failed_pair_leaves_no_partial_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("grandma", "aunt", "stranger")
    # Six matching blocks reach the default 6 Mb minimum; keep reference
    # calls so these inputs are recognized as all-sites VCFs.
    blocks = 6
    calls = ["0/0", "0/1"] * (blocks * len(CHROMOSOMES) * (BLOCK // STEP) // 2)
    genotypes = dict.fromkeys(names, calls)
    panel = _relate_segments.load_panel(
        write_vcf(tmp_path / "panel.vcf", None, genotypes, blocks=blocks)
    )
    work, outdir = tmp_path / "work", tmp_path / "out"
    work.mkdir()
    outdir.mkdir()
    items = []
    for name in names:
        vcf = write_vcf(tmp_path / f"{name}.vcf", [name], genotypes, blocks=blocks)
        items.append(
            SimpleNamespace(
                path=str(vcf),
                kind="vcf",
                header=vcf.read_text("utf-8").split("\nchr1\t")[0],
                names=[name],
                prefix="",
                coverage=[],
                prepared=None,
            )
        )
    samples = _relate_segments.read_samples(items, panel, work, reuse=False)
    params = api.QcSegmentsParams(
        input=Path("a"), input2=Path("b"), sites=panel.path, block_size=BLOCK
    )
    save = segments_command.save_comparison
    saved: list[Path] = []

    def fail_second(folder: Path, *args: Any, **kwargs: Any) -> object:
        if saved:
            raise OSError("disk full")
        saved.append(folder)
        return save(folder, *args, **kwargs)

    monkeypatch.setattr(segments_command, "save_comparison", fail_second)
    with pytest.raises(OSError, match="disk full"):
        _relate_segments.compare_pairs(
            list(combinations(samples, 2)), samples, panel, params, outdir
        )
    assert saved and list(outdir.iterdir()) == []


@needs_htslib
def test_2164_a_pair_with_no_shared_calls_is_skipped_at_any_block_size(
    family: Path, tmp_path: Path
) -> None:
    panel = _relate_segments.load_panel(family / "panel.vcf")
    first = np.zeros(len(panel.sites), dtype=np.uint8)
    first[::2] = 1
    second = 1 - first
    samples = {
        name: _relate_segments.SampleCalls(codes)
        for name, codes in (("a", first), ("b", second))
    }
    params = api.QcSegmentsParams(
        input=Path("a"),
        input2=Path("b"),
        sites=panel.path,
        block_size=BLOCK,
        min_snps=1,
        hard_match_snps=1,
    )
    [pair] = _relate_segments.compare_pairs(
        [("a", "b")], samples, panel, params, tmp_path
    )
    assert pair.saved is None
    assert "only 0 panel SNPs are called in both" in pair.skipped[0]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"segments": True}, "--segments needs --segment-sites"),
        ({"segment_sites": Path("p.vcf")}, "need --segments"),
        ({"segment_min_cm": 7.0}, "need --segments"),
    ],
)
def test_segment_options_are_checked_together(
    params: dict[str, Any], message: str
) -> None:
    with pytest.raises(UsageError, match=message):
        api.AncestryRelateParams(
            inputs=(Path("a.vcf"), Path("b.vcf")), **params
        ).preflight()
