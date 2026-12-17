"""Chip template markers and the pinned liftOver chains that place them.

The genome-wide targets themselves are built before release and ship with
reference bootstrap v1 (#2609); nothing here builds or downloads one."""

import gzip
import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from wgsextract_cli.core.microarray import targets as mt
from wgsextract_cli.core.utils import WGSExtractError


def _templates(root: Path) -> Path:
    body = root / "microarray" / "raw_file_templates" / "body"
    body.mkdir(parents=True)
    (body / "23andMe_V3.txt").write_text(
        "rs1\t1\t1000\t\nrs2\t2\t2000\t\nrs3\tX\t3000\t\n", encoding="utf-8"
    )
    # MyHeritage: quoted CSV; rs1's position again (one marker, first rsID kept).
    (body / "MyHeritage_V2.csv").write_text(
        '"rs9","1","1000"\n"rs4","MT","73"\n', encoding="utf-8"
    )
    # 23andMe's API list puts the rsID last.
    (body / "23andMe_SNPs_API.txt").write_text("chr7\t5000\trs5\n", encoding="utf-8")
    # FTDNA's Affymetrix export is NCBI36: only its lifted positions are targets.
    (body / "FTDNA_V1_Affy.csv").write_text("rs6,3,999999\n", encoding="utf-8")
    (root / _HG18_CHAIN_NAME).write_bytes(gzip.compress(_HG18_CHAIN.encode()))
    return root / "microarray"


# NCBI36 chr3:999000-1000000 sits 1000 bp later on GRCh37.
_HG18_CHAIN_NAME = "NCBI36_to_GRCh37.chain.gz"
_HG18_CHAIN = "chain 1000 chr3 2000000 + 999000 1000000 chr3 2000000 + 1000000 1001000 1\n1000\n\n"


def test_markers_are_the_union_of_the_grch37_templates(tmp_path):
    markers = mt.collect_template_markers([str(_templates(tmp_path))])
    assert markers == {
        ("chr1", 1000): "rs1",
        ("chr2", 2000): "rs2",
        ("chrX", 3000): "rs3",
        ("chrM", 73): "rs4",
        ("chr7", 5000): "rs5",
    }


def test_unplaced_export_markers_are_not_genotyping_targets(tmp_path):
    templates = _templates(tmp_path)
    (templates / "raw_file_templates/body/Ancestry_V2cd.txt").write_text(
        "rs77\t20\t0\nrs78\t20\t12345\n", encoding="utf-8"
    )
    markers = mt.collect_template_markers([str(templates)])
    assert ("chr20", 0) not in markers
    assert markers[("chr20", 12345)] == "rs78"


def test_issue_1329_target_keeps_corrections_scoped_to_their_template(
    tmp_path: Path,
) -> None:
    templates = _templates(tmp_path)
    body = templates / "raw_file_templates/body"
    (body / "23andMe_V4.txt").write_text("rs397507452\tMT\t7444\n", encoding="utf-8")
    (body / "Ancestry_V2cd.txt").write_text(
        "rs397507452\t26\t7444\nrsLater\tchrM\t7443\n", encoding="utf-8"
    )

    assert mt.collect_template_markers(
        [str(templates)], formats=["23andMe_V4", "Ancestry_V2cd"]
    ) == {("chrM", 7443): "rs397507452", ("chrM", 7444): "rs397507452"}


def test_placeholder_ids_yield_to_real_ids_or_get_their_own(tmp_path):
    templates = _templates(tmp_path)
    body = templates / "raw_file_templates/body"
    (body / "TellMeGen_V1.csv").write_text(
        ".\t5\t500\n.\t4\t4000\n.\t4\t4100\n", encoding="utf-8"
    )
    # Later in the template order than tellmeGen.
    (body / "MTHFR_V1.txt").write_text("rs50\t5\t500\n", encoding="utf-8")
    markers = mt.collect_template_markers([str(templates)])
    assert markers[("chr5", 500)] == "rs50"
    assert markers[("chr4", 4000)] == "chr4_4000"
    assert markers[("chr4", 4100)] == "chr4_4100"


def test_ncbi36_markers_are_lifted_to_grch37(tmp_path):
    templates = _templates(tmp_path)
    markers = mt.collect_template_markers(
        [str(templates)], {"NCBI36": str(tmp_path / _HG18_CHAIN_NAME)}
    )
    assert markers[("chr3", 1000999)] == "rs6"
    assert ("chr3", 999999) not in markers


def test_grch38_y_markers_are_lifted_to_grch37(tmp_path):
    templates = _templates(tmp_path)
    (templates / "raw_file_templates/body/FTDNA_V2Y.csv").write_text(
        "Z57\tY\t2500\n", encoding="utf-8"
    )
    # GRCh38 chrY:2000-3000 sits 500 bp later on GRCh37.
    chain = tmp_path / "GRCh38_to_GRCh37.chain"
    chain.write_text(
        "chain 1000 chrY 9000 + 2000 3000 chrY 9000 + 2500 3500 1\n1000\n\n",
        encoding="utf-8",
    )
    markers = mt.collect_template_markers(
        [str(templates)],
        {"NCBI36": str(tmp_path / _HG18_CHAIN_NAME), "GRCh38": str(chain)},
    )
    assert markers[("chrY", 3000)] == "Z57"
    # Without its chain, a GRCh38 template contributes nothing.
    assert ("chrY", 3000) not in mt.collect_template_markers([str(templates)])


def _forbid_downloads(monkeypatch: pytest.MonkeyPatch) -> None:
    from wgsextract_cli.core.ref_library import downloads

    monkeypatch.setattr(
        downloads, "download_file", lambda *_a, **_k: pytest.fail("download")
    )


def test_2609_a_missing_chain_points_to_the_bootstrap_and_fetches_nothing(
    tmp_path, monkeypatch
):
    _forbid_downloads(monkeypatch)
    with pytest.raises(WGSExtractError, match="GRCh38_to_GRCh37.*data get bootstrap"):
        mt.chain_to_grch37(str(tmp_path), "GRCh38")
    assert mt.lifted_chain(str(tmp_path), "NCBI36") is None
    assert not list(tmp_path.iterdir())


def test_2609_a_legacy_ucsc_chain_is_not_read(tmp_path, monkeypatch):
    _forbid_downloads(monkeypatch)
    (tmp_path / "hg38ToHg19.over.chain.gz").write_bytes(gzip.compress(b"ucsc"))
    with pytest.raises(WGSExtractError, match="GRCh38_to_GRCh37"):
        mt.chain_to_grch37(str(tmp_path), "GRCh38")


def test_the_pinned_chain_wins_over_an_earlier_same_named_copy(tmp_path, monkeypatch):
    # A FASTA folder searched first holds a different copy; the library's
    # pinned copy is the one that places the markers.
    data = gzip.compress(b"pinned")
    monkeypatch.setattr(
        mt,
        "HG19_TO_HG38_CHAIN",
        replace(mt.HG19_TO_HG38_CHAIN, sha256=hashlib.sha256(data).hexdigest()),
    )
    name = mt.HG19_TO_HG38_CHAIN.name
    fasta_dir, library = tmp_path / "fasta", tmp_path / "library"
    fasta_dir.mkdir()
    library.mkdir()
    (fasta_dir / name).write_bytes(gzip.compress(b"another release"))
    (library / name).write_bytes(data)
    assert mt.hg19_to_hg38_chain(str(library), [str(fasta_dir)]) == str(library / name)


def test_an_unpinned_chain_is_still_used_but_named_when_nothing_matches(
    tmp_path, caplog
):
    name = mt.HG19_TO_HG38_CHAIN.name
    (tmp_path / name).write_bytes(gzip.compress(b"another release"))
    with caplog.at_level("WARNING"):
        assert mt.hg19_to_hg38_chain(str(tmp_path)) == str(tmp_path / name)
    assert f"{tmp_path / name} is not the reference bootstrap's {name}" in (caplog.text)


@pytest.mark.parametrize("sub", ["", "downloads", "ref", "microarray"])
def test_chain_is_found_in_library_subdirectories(tmp_path, monkeypatch, sub):
    _forbid_downloads(monkeypatch)
    chain = tmp_path / sub / "GRCh38_to_GRCh37.chain.gz"
    chain.parent.mkdir(parents=True, exist_ok=True)
    chain.write_bytes(b"")
    assert mt.chain_to_grch37(str(tmp_path), "GRCh38") == str(chain)
