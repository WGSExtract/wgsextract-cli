"""Gene map download, parsing, loading and deletion, with the UCSC download faked."""

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from wgsextract_cli.core import gene_map as gm
from wgsextract_cli.core.gene_map import (
    GENE_MAP_URLS,
    GeneMap,
    are_gene_maps_installed,
    delete_gene_maps,
    download_gene_maps,
    gene_map_exists,
)
from wgsextract_cli.core.gene_models import (
    read_transcripts,
    source_note,
    transcripts_path,
)


def _refgene_row(symbol, chrom, tx_start, tx_end):
    """A refGene.txt line: chrom, txStart, txEnd and name2 at columns 2, 4, 5, 12."""
    cols = ["0", "NM_1", chrom, "+", str(tx_start), str(tx_end), *["0"] * 6, symbol]
    return "\t".join([*cols, "cmpl", "cmpl", "0,\n"])


REFGENE = "".join(
    [
        _refgene_row("BRCA1", "chr17", 43044294, 43125364),
        _refgene_row("BRCA1", "chr17", 43044294, 43170245),  # longer isoform
        _refgene_row("Kcnq2", "chr20", 63400000, 63472677),
        _refgene_row("HLA-A", "chr6_GL000251v2_alt", 1000, 5000),
        _refgene_row("HLA-A", "chr6", 29941259, 29945884),
        _refgene_row("SHOX", "chrX", 624343, 659411),
        _refgene_row("SHOX", "chrY", 624343, 659411),  # PAR copy: first contig wins
        "too\tfew\tcolumns\n",
    ]
)


@pytest.fixture
def ucsc(monkeypatch):
    """Serve payloads[build] (bytes, or None to fail) as that build's refGene."""
    urls = {url: build for build, url in GENE_MAP_URLS.items()}
    payloads: dict[str, bytes | None] = {
        b: gzip.compress(REFGENE.encode()) for b in GENE_MAP_URLS
    }

    def download(url, dest, progress_callback=None, cancel_event=None, **_kwargs):
        data = payloads[urls[url]]
        if data is None:
            return False
        Path(dest).write_bytes(data)
        return True

    monkeypatch.setattr(gm, "download_file", download)
    return payloads


def _tsv(lib: Path, build: str) -> list[str]:
    return (
        (lib / "downloads" / f"genes_{build}.tsv")
        .read_text(encoding="utf-8")
        .splitlines()
    )


def test_1901_refgene_download_rejects_changed_upstream_without_replacing_map(
    tmp_path, monkeypatch
):
    original = gzip.compress(REFGENE.encode())
    with serving(None) as server:
        for build in GENE_MAP_URLS:
            name = f"{build}/refGene.txt.gz"
            server.files[name] = original
            monkeypatch.setitem(GENE_MAP_URLS, build, server.url_for(name))
        assert download_gene_maps(str(tmp_path))
        before = _tsv(tmp_path, "hg38")
        manifest = tmp_path / "downloads" / "refGene_hg38.txt.gz.download.json"
        assert (
            json.loads(manifest.read_text(encoding="utf-8"))["sha256"]
            == hashlib.sha256(original).hexdigest()
        )

        server.files["hg38/refGene.txt.gz"] = gzip.compress(
            _refgene_row("BRCA1", "chr17", 1, 200).encode()
        )
        assert not download_gene_maps(str(tmp_path))
        assert _tsv(tmp_path, "hg38") == before


def test_download_builds_sorted_merged_gene_maps(tmp_path, ucsc):
    assert not are_gene_maps_installed(str(tmp_path))
    assert download_gene_maps(str(tmp_path))
    assert are_gene_maps_installed(str(tmp_path))
    assert sorted(
        p.name for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"
    ) == [
        "genes_hg19.tsv",
        "genes_hg38.tsv",
        "transcripts_hg19.bed.gz",
        "transcripts_hg19.bed.gz.tbi",
        "transcripts_hg38.bed.gz",
        "transcripts_hg38.bed.gz.tbi",
    ]
    assert _tsv(tmp_path, "hg38")[0] == "symbol\tchrom\tstart\tend"
    assert [line.split("\t")[0] for line in _tsv(tmp_path, "hg38")[1:]] == [
        "BRCA1",
        "HLA-A",
        "KCNQ2",
        "SHOX",
    ]
    genes = GeneMap(str(tmp_path))
    assert genes.get_coords("brca1", "GRCh38").startswith("chr17:4304429")
    assert genes.get_coords("BRCA1", "hg38").endswith("-43170245")
    assert genes.get_coords("HLA-A", "hg38").startswith("chr6:")
    assert genes.get_coords("SHOX", "hg19").startswith("chrX:")


def _transcript_row(accession, symbol, chrom, exons, cds=(0, 0)):
    """A refGene.txt line with its exons and CDS (0-based, half-open)."""
    starts = "".join(f"{a}," for a, _ in exons)
    ends = "".join(f"{b}," for _, b in exons)
    cols = ["0", accession, chrom, "-", str(exons[0][0]), str(exons[-1][1]),
            str(cds[0]), str(cds[1]), str(len(exons)), starts, ends, "0", symbol]  # fmt: skip
    return "\t".join([*cols, "cmpl", "cmpl", "0,\n"])


@needs_htslib
def test_1166_download_keeps_indexed_transcript_models(tmp_path, ucsc):
    # The gene page and the viewer read exons from these, by region, offline.
    ucsc["hg38"] = gzip.compress(
        (
            _transcript_row(
                "NM_2", "BRCA1", "chr17", [(100, 200), (300, 450)], (150, 400)
            )
            + _transcript_row("NR_1", "BRCA1", "chr17", [(120, 200)])
            + _transcript_row("NM_9", "BRCA1", "chr17_KI270_alt", [(100, 200)])
            + _transcript_row("NM_3", "TP53", "chr17", [(5000, 5100)])
            + _refgene_row("BROKEN", "chr17", 10, 20)  # exons outside the span
        ).encode()
    )
    assert download_gene_maps(str(tmp_path))
    path = transcripts_path(str(tmp_path), "hg38")
    assert path is not None
    assert "refGene" in source_note(path)
    rows = [
        r
        for r in gzip.decompress(path.read_bytes()).decode().splitlines()
        if r[0] != "#"
    ]
    # contract: igv splits BED columns on any white space, so the name has none.
    assert [r.split("\t")[3] for r in rows][:2] == ["BRCA1|NM_2", "BRCA1|NR_1"]
    coding, noncoding = read_transcripts(path, "chr17", 0, 1000, "brca1")
    assert (coding.accession, coding.exons, coding.cds) == (
        "NM_2",
        ((100, 200), (300, 450)),
        (150, 400),
    )
    assert (noncoding.accession, noncoding.cds) == ("NR_1", None)
    assert read_transcripts(path, "chr17", 0, 1000, "TP53") == []
    assert [
        t.accession for t in read_transcripts(path, "chr17", 4000, 6000, "TP53")
    ] == ["NM_3"]


def test_gene_region_is_one_based(tmp_path, ucsc):
    ucsc["hg38"] = gzip.compress(_refgene_row("TINY", "chr1", 100, 200).encode())
    assert download_gene_maps(str(tmp_path))
    assert GeneMap(str(tmp_path)).get_coords("TINY", "hg38") == "chr1:101-200"


def test_one_failed_build_fails_the_download_but_keeps_the_other(tmp_path, ucsc):
    ucsc["hg19"] = None
    assert not download_gene_maps(str(tmp_path))
    assert gene_map_exists(str(tmp_path), "hg38")
    assert not gene_map_exists(str(tmp_path), "hg19")
    assert not are_gene_maps_installed(str(tmp_path))


def test_non_gzip_download_writes_no_gene_map(tmp_path, ucsc):
    ucsc["hg38"] = b"<html>404</html>"
    assert not download_gene_maps(str(tmp_path))
    assert not gene_map_exists(str(tmp_path), "hg38")
    assert gene_map_exists(str(tmp_path), "hg19")


def test_truncated_download_fails_cleanly(tmp_path, ucsc):
    whole = gzip.compress((REFGENE * 50).encode())
    ucsc["hg38"] = whole[: len(whole) // 2]
    assert not download_gene_maps(str(tmp_path))
    assert not gene_map_exists(str(tmp_path), "hg38")


class _CancelAfter:
    """A cancel event that reports set from its nth check on."""

    def __init__(self, n: int) -> None:
        self.checks, self.n = 0, n

    def is_set(self) -> bool:
        self.checks += 1
        return self.checks >= self.n


@pytest.mark.parametrize("n", [1, 2, 3])
def test_cancelled_download_writes_no_gene_map(tmp_path, ucsc, n):
    # Checks: before downloading, after downloading, then while parsing.
    assert not download_gene_maps(str(tmp_path), cancel_event=_CancelAfter(n))
    assert not list((tmp_path / "downloads").glob("genes_*.tsv"))
    if n == 2:
        assert not [
            p for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"
        ]


def test_delete_removes_both_maps(tmp_path, ucsc):
    assert not delete_gene_maps("")
    assert download_gene_maps(str(tmp_path))
    assert delete_gene_maps(str(tmp_path))
    assert not [p for p in (tmp_path / "downloads").iterdir() if p.suffix != ".guard"]
    assert delete_gene_maps(str(tmp_path))  # nothing to delete is still success


def test_delete_reports_a_map_it_cannot_remove(tmp_path):
    (tmp_path / "downloads" / "genes_hg38.tsv").mkdir(parents=True)
    (tmp_path / "downloads" / "genes_hg19.tsv").write_text(
        "symbol\tchrom\tstart\tend\n", encoding="utf-8"
    )
    assert not delete_gene_maps(str(tmp_path))
    assert not (tmp_path / "downloads" / "genes_hg19.tsv").exists()


def test_gene_map_falls_back_to_microarray_and_caches(tmp_path):
    micro = tmp_path / "microarray" / "genes_hg19.tsv"
    micro.parent.mkdir()
    micro.write_text(
        "symbol\tchrom\tstart\tend\nAPOE\t19\t45409011\t45412650\nNOEND\t19\t5\t\n",
        encoding="utf-8",
    )
    assert gene_map_exists(str(tmp_path), "GRCh37")
    assert not gene_map_exists(str(tmp_path), "T2Tv20")
    assert not gene_map_exists(None)
    genes = GeneMap(str(tmp_path))
    assert genes.get_coords("apoe", "hg19") == "19:45409011-45412650"
    assert genes.get_coords("NOEND", "hg19") is None
    micro.unlink()
    assert genes.load("hg19")  # served from memory
    assert genes.get_coords("APOE", "hg19") == "19:45409011-45412650"
    assert genes.get_coords("APOE", "hg38") is None  # no hg38 map anywhere


def test_malformed_gene_map_loads_nothing(tmp_path, caplog):
    tsv = tmp_path / "downloads" / "genes_hg38.tsv"
    tsv.parent.mkdir()
    tsv.write_text(
        "symbol\tchrom\tstart\tend\nBRCA1\tchr17\tforty\t43125364\n", encoding="utf-8"
    )
    assert GeneMap(str(tmp_path)).get_coords("BRCA1", "hg38") is None
    assert "Failed to load gene map" in caplog.text
