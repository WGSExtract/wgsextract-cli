"""``health panel bed`` (#335): gene lists and presets to padded, merged BED targets."""

from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_tools
from wgsextract_cli import api
from wgsextract_cli.core import panel
from wgsextract_cli.core.panel_presets import PRESETS
from wgsextract_cli.core.ref_library.mitochondrial import pinned_sequences
from wgsextract_cli.core.utils import UsageError


def _bed(tmp_path: Path, **fields) -> tuple[api.Result, list[list[str]]]:
    result = api.health.panel_bed(api.HealthPanelBedParams(outdir=tmp_path, **fields))
    (output,) = [o for o in result.outputs if o.role == "panel_bed"]
    rows = [
        line.split("\t")
        for line in Path(output.path).read_text(encoding="utf-8").splitlines()
    ]
    return result, rows


def _fai(path: Path, build: str, rename=lambda name: name, **lengths: int) -> Path:
    contigs = dict(panel.load_annotations(build).contigs) | lengths
    Path(f"{path}.fai").write_text(
        "".join(f"{rename(c)}\t{n}\t0\t60\t61\n" for c, n in contigs.items()),
        encoding="utf-8",
    )
    path.touch()
    return path


def _region(rows: list[list[str]], gene: str) -> tuple[str, int, int]:
    row = next(r for r in rows if gene in r[3].split(","))
    return row[0], int(row[1]), int(row[2])


def test_pharmacogenes_are_padded_merged_and_clipped(tmp_path):
    result, rows = _bed(tmp_path, presets=("pharmacogenes",))
    # NCBI RefSeq GRCh38.p14: CYP2D6 is chr22:42,126,499-42,130,810.
    assert _region(rows, "CYP2D6") == ("chr22", 42_026_498, 42_230_810)
    # CYP3A4 and CYP3A5 are 100 kb apart: one region.
    assert _region(rows, "CYP3A4") == _region(rows, "CYP3A5")
    # MT-RNR1 plus 100 kb is all of chrM.
    assert _region(rows, "MT-RNR1") == ("chrM", 0, 16_569)
    assert all(len(r) == 4 for r in rows)
    assert result.metrics["targets"] == len(rows)
    assert result.metrics["loci"] == 25
    assert result.metrics["target_bases"] == sum(int(r[2]) - int(r[1]) for r in rows)
    assert 0 < result.metrics["genome_fraction"] < panel.RECOMMENDED_FRACTION


def test_no_padding_gives_the_gene_span_and_t2t_coordinates(tmp_path):
    _, rows = _bed(tmp_path, genes=("cyp2d6",), pad_kb=0, build="t2t")
    assert rows == [["chr22", "42605989", "42610301", "CYP2D6"]]


def test_1881_cli_keeps_overlapping_refseq_genes_separate_without_padding(
    tmp_path: Path,
) -> None:
    run_wgsextract(
        "health",
        "panel",
        "bed",
        "--genes",
        "CYP21A2,TNXB",
        "--no-merge",
        "-o",
        str(tmp_path),
    )
    (exact,) = tmp_path.glob("*_exact.bed")
    assert exact.read_text(encoding="utf-8").splitlines() == [
        "chr6\t32038414\t32041644\tCYP21A2",
        "chr6\t32041152\t32109338\tTNXB",
    ]
    _, merged = _bed(tmp_path, genes=("CYP21A2,TNXB",), pad_kb=0)
    assert merged == [["chr6", "32038414", "32109338", "CYP21A2,TNXB"]]


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"pad_kb": 100, "no_merge": True}, "--no-merge requires --pad-kb 0"),
        ({"control_pool": 1}, "--control-pool requires --no-merge"),
        ({"control_pool": 1, "no_merge": True}, "Panel targets overlap at chr6"),
    ],
)
def test_1881_refuses_incompatible_exact_bed_designs(
    tmp_path: Path, fields: dict[str, Any], message: str
) -> None:
    with pytest.raises((api.CommandFailed, UsageError), match=message):
        _bed(tmp_path, genes=("CYP21A2,TNXB",), **fields)
    assert not list(tmp_path.glob("*.bed"))


def test_1881_t2t_pool_excludes_pseudogenes_with_annotated_cds(tmp_path: Path) -> None:
    _, rows = _bed(
        tmp_path, genes=("HES4",), build="t2t", no_merge=True, control_pool=500, seed=1
    )
    annotations = panel.load_annotations("t2t")
    assert len(rows) == 501
    assert all(
        annotations.genes[symbol.upper()].biotype == "protein_coding"
        for _, _, _, symbol in rows
    )


@pytest.mark.parametrize("build", panel.BUILDS)
@pytest.mark.parametrize("preset", PRESETS)
def test_every_preset_resolves_in_every_build(preset, build):
    assert panel.preset_loci(preset, panel.load_annotations(build))


def test_contig_names_and_lengths_follow_the_ref(tmp_path):
    ref = _fai(
        tmp_path / "hs37d5.fa",
        "hg19",
        lambda c: "MT" if c == "chrM" else c.removeprefix("chr"),
    )
    result, rows = _bed(tmp_path, genes=("CYP2D6", "MT-RNR1"), ref=ref)
    assert result.metrics["build"] == "hg19"
    assert [r[0] for r in rows] == ["22", "MT"]


def test_ucsc_hg19_chrm_is_targeted_whole(tmp_path):
    ref = _fai(tmp_path / "ucsc.fa", "hg19", chrM=16_571)
    result, rows = _bed(tmp_path, genes=("MT-ND1",), pad_kb=0, ref=ref)
    assert rows == [["chrM", "0", "16571", "MT-ND1"]]
    assert [w.code for w in result.warnings] == ["panel_chrm_not_rcrs"]


@needs_tools("samtools")
@pytest.mark.parametrize("original", [True, False])
def test_t2t_mitochondrial_targets_follow_reference_sequence(tmp_path, original):
    ref = tmp_path / "t2t.fa"
    rcrs, chm13 = pinned_sequences()
    # The byte offsets in the index below assume single-byte line endings.
    ref.write_text(
        f">chrM\n{chm13 if original else rcrs}\n", encoding="ascii", newline="\n"
    )
    Path(f"{ref}.fai").write_text("chrM\t16569\t6\t16569\t16570\n", encoding="ascii")
    result, rows = _bed(tmp_path, genes=("MT-ND1",), pad_kb=0, ref=ref, build="t2t")
    span = (0, 16569) if original else (3306, 4262)
    assert _region(rows, "MT-ND1") == ("chrM", *span)
    assert [w.code for w in result.warnings] == (
        ["panel_chrm_not_rcrs"] if original else []
    )


def test_t2t_without_reference_does_not_assume_rcrs_coordinates(tmp_path):
    _, rows = _bed(tmp_path, genes=("MT-ND1",), pad_kb=0, build="t2t")
    assert _region(rows, "MT-ND1") == ("chrM", 0, 16569)


def test_ref_of_another_build_is_refused(tmp_path):
    ref = _fai(tmp_path / "hg38.fa", "hg38")
    with pytest.raises(api.CommandFailed, match="--ref is hg38, not --build t2t"):
        api.health.panel_bed(
            api.HealthPanelBedParams(
                genes=("CYP2D6",), build="t2t", ref=ref, outdir=tmp_path
            )
        )
    other = _fai(tmp_path / "other.fa", "hg38", chr7=1_000)
    with pytest.raises(api.CommandFailed, match="chr7 has other lengths"):
        api.health.panel_bed(
            api.HealthPanelBedParams(genes=("CYP2D6",), ref=other, outdir=tmp_path)
        )


def test_unknown_and_ambiguous_genes_are_all_reported(tmp_path):
    with pytest.raises(api.CommandFailed) as failed:
        api.health.panel_bed(
            api.HealthPanelBedParams(genes=("HLA,CYP2D66", "P450C2D"), outdir=tmp_path)
        )
    message = str(failed.value)
    assert "HLA: not a gene" in message and "HLA-A" in message
    assert "CYP2D66: not a gene" in message and "CYP2D6?" in message
    assert "P450C2D: an alias of several genes (CYP2D6, CYP2D7)" in message
    assert not list(tmp_path.glob("*.bed"))


def test_unique_alias_resolves_with_a_warning(tmp_path):
    gene_file = tmp_path / "genes.txt"
    gene_file.write_text("# my panel\nCYPIID6  # alias\n", encoding="utf-8")
    result, rows = _bed(tmp_path, gene_file=gene_file, pad_kb=0)
    assert [r[3] for r in rows] == ["CYP2D6"]
    (warning,) = result.warnings
    assert warning.code == "gene_alias" and warning.details["symbol"] == "CYP2D6"


def test_acmg_sf_preset_follows_the_reports_default_list(tmp_path):
    _, rows = _bed(tmp_path, presets=("acmg-sf",), pad_kb=0)
    genes = {r[3] for r in rows}
    # ACMG SF v3.3 has 84 genes; ABCD1, CYP27A1 and PLN are new since v3.2.
    assert len(genes) == 84 and {"ABCD1", "CYP27A1", "PLN"} <= genes


def test_large_panel_warns(tmp_path):
    result, _ = _bed(tmp_path, presets=("acmg-sf", "autoimmune"), pad_kb=2000)
    assert result.metrics["genome_fraction"] > panel.WARN_FRACTION
    assert [w.code for w in result.warnings] == ["panel_too_large"]


def test_cli_writes_the_bed_and_lists_presets(tmp_path, capsys):
    run_wgsextract("health", "panel", "bed", "--list-presets")
    listing = capsys.readouterr().out
    assert all(f"{name}:" in listing for name in PRESETS)
    assert not list(tmp_path.iterdir())
    run_wgsextract("health", "panel", "bed", "--preset", "hla", "-o", str(tmp_path))
    (bed,) = tmp_path.glob("panel_hla_hg38_pad100kb.bed")
    chrom, start, end, name = bed.read_text(encoding="utf-8").split()
    # The classical MHC, GABBR1 to KIFC1, on GRCh38.
    assert (chrom, name) == ("chr6", "MHC")
    assert int(start) == 29_602_238 - 1 - 100_000
    assert int(end) == 33_409_896 + 100_000


def test_ref_without_the_targeted_contigs_is_refused(tmp_path):
    hg38 = dict(panel.load_annotations("hg38").contigs)
    ref = tmp_path / "chr1only.fa"
    ref.touch()
    Path(f"{ref}.fai").write_text(
        f"chr1\t{hg38['chr1']}\t0\t60\t61\n", encoding="utf-8"
    )
    with pytest.raises(api.CommandFailed, match="none of the targeted contigs"):
        api.health.panel_bed(
            api.HealthPanelBedParams(genes=("CYP2D6",), ref=ref, outdir=tmp_path)
        )
    assert not list(tmp_path.glob("*.bed"))


def test_different_gene_lists_get_different_files(tmp_path):
    names = set()
    for genes in [("CYP2D6",), ("CYP2C19",), ("CYP2C9", "CYP2D6", "CYP2C19", "DPYD")]:
        result, _ = _bed(tmp_path, genes=genes)
        (output,) = [o for o in result.outputs if o.role == "panel_bed"]
        names.add(Path(output.path).name)
    assert len(names) == 3
    assert "panel_CYP2D6_hg38_pad100kb.bed" in names


def test_list_presets_reports_them_as_details(tmp_path):
    result = api.health.panel_bed(
        api.HealthPanelBedParams(list_presets=True, outdir=tmp_path)
    )
    presets = {p["name"]: p for p in result.details["presets"]}
    assert set(presets) == set(PRESETS)
    assert "CYP2D6" in presets["pharmacogenes"]["loci"]
    assert not list(tmp_path.iterdir())


def test_panel_annotations_and_bed_reject_hg18_with_usage_error(tmp_path):
    from wgsextract_cli.core.utils import UsageError

    with pytest.raises(UsageError, match="not available for build 'NCBI36'"):
        panel.load_annotations("hg18")

    ref = tmp_path / "hg18.fa"
    ref.touch()
    Path(f"{ref}.fai").write_text("chr1\t247249719\t0\t60\t61\n", encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="not available for build 'NCBI36'"):
        api.health.panel_bed(
            api.HealthPanelBedParams(genes=("CYP2D6",), ref=ref, outdir=tmp_path)
        )
    assert not list(tmp_path.glob("*.bed"))


@pytest.mark.parametrize(
    "record",
    [
        panel.Locus("chr1", 10, 20, "GENE"),
        panel.Gene("GENE", "1", "HGNC:1", "protein_coding", 10, "NM_1", "mane_select"),
    ],
)
def test_2977_compact_annotation_records_keep_serialization_and_equality(record):
    import pickle
    from dataclasses import asdict

    # Per-row instance dictionaries would restore tens of MiB across the tables.
    assert not hasattr(record, "__dict__")
    restored = pickle.loads(pickle.dumps(record))
    assert restored == record
    assert asdict(restored) == asdict(record)
    assert type(record)(**asdict(record)) == record
