from pathlib import Path

import pytest

from tests.htslib_helpers import bgzip_index, needs_tools
from tests.vcf_annotation_helpers import _vcf
from wgsextract_cli.commands.annotate import bigwig_scores
from wgsextract_cli.core.utils import WGSExtractError


@needs_tools("bcftools", "bgzip", "tabix")
def test_1925_bigwig_validates_the_contig_it_looks_up(tmp_path):
    pybigwig = pytest.importorskip("pyBigWig")
    track = str(tmp_path / "scores.bw")
    with pybigwig.open(track, "w") as destination:
        destination.addHeader([("chrM", 16571), ("chrMT", 16569)])
        destination.addEntries("chrMT", 0, values=[2.0], span=1, step=1)
    vcf = tmp_path / "mt.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=M,length=16571>\n##contig=<ID=chrMT,length=16569>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "M\t1\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    compressed = bgzip_index(vcf)
    with pytest.raises(WGSExtractError, match=r"M \(16,571 vs 16,569\)"):
        bigwig_scores.annotate_from_bigwig(
            compressed,
            track,
            "GERP",
            "GERP",
            "test score",
            str(tmp_path / "annotated.vcf.gz"),
            str(tmp_path),
        )


@needs_tools("bcftools", "bgzip", "tabix")
def test_bigwig_score_rows_exclude_breakends(tmp_path: Path) -> None:
    pybigwig = pytest.importorskip("pyBigWig")
    track = str(tmp_path / "scores.bw")
    with pybigwig.open(track, "w") as destination:
        destination.addHeader([("chr1", 32)])
        destination.addEntries("chr1", 0, values=[2.0] * 18, span=1, step=1)
    records, expected = [], []
    for index, alt in enumerate(
        ["A]chr2:20]", "A[chr2:20[", "]chr2:20]A", "[chr2:20[A", "A.", ".A"]
    ):
        first = 3 * index + 1
        records.extend(
            [
                f"{first} breakend A {alt} . PASS . GT 0/1",
                f"{first + 1} mixed A C,{alt} . PASS . GT 1/2",
                f"{first + 2} snv A T . PASS . GT 0/1",
            ]
        )
        expected.extend(
            [f"chr1\t{first + 1}\tA\tC\t2\n", f"chr1\t{first + 2}\tA\tT\t2\n"]
        )
    sample = _vcf(tmp_path / "sample.vcf.gz", records, contig="chr1", length=32)
    with pybigwig.open(track) as source:
        assert list(bigwig_scores._score_rows(sample, source, "GERP")) == expected


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize("use_numpy", [False, True])
def test_windowed_scores_match_exact_stats_across_gaps_and_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_numpy: bool
) -> None:
    pybigwig = pytest.importorskip("pyBigWig")
    if use_numpy and not pybigwig.numpy:
        pytest.skip("pyBigWig was compiled without NumPy support")
    monkeypatch.setattr(pybigwig, "numpy", int(use_numpy))
    path = str(tmp_path / "scores.bw")
    with pybigwig.open(path, "w") as destination:
        destination.addHeader([("1", 32), ("2", 16)])
        destination.addEntries(
            ["1"] * 6,
            [0, 1, 7, 8, 14, 29],
            ends=[1, 2, 8, 9, 15, 30],
            values=[-4.0, -2.0, 7.0, 1.0, -0.5, 3.0],
        )
        destination.addEntries("2", 4, values=[-7.0], span=1, step=1)
    sample = _vcf(
        tmp_path / "sample.vcf.gz",
        [
            "1 snv A C . PASS . GT 0/1",
            "2 gap ACGT A . PASS . GT 0/1",
            "6 block A <*> . PASS . GT 0/0",
            "8 boundary AA A . PASS . GT 0/1",
            "9 multi A C,T . PASS . GT 1/2",
            "12 sparse AAAA A . PASS . GT 0/1",
            f"13 long {'A' * 12} A . PASS . GT 0/1",
            "31 past_end AAA A . PASS . GT 0/1",
        ],
        contig="chr1",
        length=32,
    )
    monkeypatch.setattr(bigwig_scores, "_WINDOW_SIZE", 8)
    with pybigwig.open(path) as source:
        calls = []

        class Tracked:
            chroms = source.chroms

            def stats(self, *args, **kwargs):
                calls.append(("stats", args))
                return source.stats(*args, **kwargs)

            def values(self, *args, **kwargs):
                # Builds without NumPy accept positional arguments only.
                if not use_numpy and kwargs:
                    raise TypeError("values() takes no keyword arguments")
                calls.append(("values", args))
                return source.values(*args, **kwargs)

        actual = list(bigwig_scores._score_rows(sample, Tracked(), "GERP"))
        expected = []
        for pos, ref, alts in (
            (1, "A", ["C"]),
            (2, "ACGT", ["A"]),
            (8, "AA", ["A"]),
            (9, "A", ["C", "T"]),
            (12, "AAAA", ["A"]),
            (13, "A" * 12, ["A"]),
            (31, "AAA", ["A"]),
        ):
            score = source.stats(
                "1", pos - 1, min(pos - 1 + len(ref), 32), type="max", exact=True
            )[0]
            if score is not None:
                expected.extend(
                    f"chr1\t{pos}\t{ref}\t{alt}\t{score:.4g}\n" for alt in alts
                )
        assert actual == expected
        assert [args for method, args in calls if method == "stats"] == [
            ("1", 12, 20),
            ("1", 20, 24),
        ]
        assert len([method for method, _args in calls if method == "values"]) == 4
        window = bigwig_scores._ScoreWindow(source, source.chroms())
        assert window.maximum("1", 0, 1) == -4.0
        assert window.maximum("2", 4, 5) == -7.0
        assert window.maximum("1", 11, 31) == 3.0
        assert window.maximum("1", 15, 29) is None
        assert window.maximum("2", 0, 16) == -7.0
