"""Vendor raw-data files written from a CombinedKit, and the hg38->hg19 liftover.

Templates here mirror the layout and quirks of the reference library's real ones
(`data get bootstrap`): AncestryDNA numbers chrX/Y/PAR/MT as 23/24/25/26, 23andMe's
API list is chrom, position, rsID, CSV bodies are quoted, and multi-part chips
are split into numbered bodies.
"""

import gzip
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.microarray_helpers import kit_text, microarray_params
from wgsextract_cli.commands.microarray import make as microarray
from wgsextract_cli.core.microarray.coordinates import project_coordinates
from wgsextract_cli.core.microarray.templates import (
    convert_to_vendor_format,
    liftover_hg38_to_hg19,
)
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import UsageError, WGSExtractError

KIT = [
    ("rs1", "1", "1000", "AC"),
    ("rs2", "1", "2000", "CT"),
    ("rs3", "1", "3000", "GT"),
    ("rsNo", "1", "4000", "--"),
    ("rsX", "X", "5000", "GG"),
    ("rsPAR", "X", "60100", "AG"),
    ("rsY", "Y", "6000", "TT"),
    ("rsMT", "MT", "7000", "CC"),
]


def _kit(path: Path, rows=KIT) -> str:
    path.write_text(
        "# RSID\tCHROM\tPOS\tRESULT\n" + "".join("\t".join(r) + "\n" for r in rows),
        encoding="utf-8",
    )
    return str(path)


def _templates(root: Path, name: str, head: str, *bodies: str) -> Path:
    """raw_file_templates/{head,body} for one format; several bodies are parts."""
    templates = root / "raw_file_templates"
    (templates / "head").mkdir(parents=True, exist_ok=True)
    (templates / "body").mkdir(exist_ok=True)
    stem, suffix = name.rsplit(".", 1)
    (templates / "head" / name).write_text(head, encoding="utf-8", newline="")
    for i, body in enumerate(bodies, 1):
        part = f"_{i}" if len(bodies) > 1 else ""
        (templates / "body" / f"{stem}{part}.{suffix}").write_text(
            body, encoding="utf-8", newline=""
        )
    return root


def _convert(tmp_path: Path, fmt: str, suffix: str, head: str, *bodies: str) -> str:
    root = _templates(tmp_path / "lib", f"{fmt}{suffix}", head, *bodies)
    out = tmp_path / f"out{suffix}"
    convert_to_vendor_format(fmt, _kit(tmp_path / "kit.txt"), str(out), str(root))
    return out.read_bytes().decode()


def test_23andme_writes_the_header_then_the_template_markers_in_order(tmp_path):
    head = "# 23andMe header\n# rsid\tchromosome\tposition\tgenotype\n"
    body = (
        "rsMT\tMT\t7000\t\r\nrs2\t1\t2000\t\r\nrsGone\t1\t9999\t\r\nrsY\tY\t6000\t\r\n"
    )

    out = _convert(tmp_path, "23andMe_V3", ".txt", head, body)

    # 23andMe writes MT and Y calls as one letter.
    assert out == head + (
        "rsMT\tMT\t7000\tC\nrs2\t1\t2000\tCT\nrsGone\t1\t9999\t--\nrsY\tY\t6000\tT\n"
    )


@pytest.fixture
def correction_assets(tmp_path, monkeypatch) -> Path:
    from wgsextract_cli.core.microarray import templates as microarray_utils

    assets = tmp_path / "assets"
    assets.mkdir()
    # Filesystem boundary: use an isolated package-resource directory.
    monkeypatch.setattr(
        microarray_utils, "CORRECTIONS_TABLE", assets / "corrections.tsv"
    )
    return assets


def test_issue_1043_correction_edits_take_effect_in_the_same_api_process(
    tmp_path, correction_assets
):
    corrections = correction_assets / "corrections.tsv"
    corrections.write_text("23andMe_V3\trs1\t1\t1000\t1000\n", encoding="utf-8")
    root = _templates(tmp_path / "lib", "23andMe_V3.txt", "# kit\n", "rs1\t1\t1000\n")
    source = _kit(
        tmp_path / "kit.txt", [("rs1", "1", "1000", "AA"), ("rs2", "1", "2000", "CC")]
    )
    out = tmp_path / "out.txt"
    convert_to_vendor_format("23andMe_V3", source, str(out), str(root))
    assert out.read_text(encoding="utf-8").splitlines()[-1] == "rs1\t1\t1000\tAA"
    corrections.write_text("23andMe_V3\trs1\t1\t1000\t2000\n", encoding="utf-8")
    convert_to_vendor_format("23andMe_V3", source, str(out), str(root))
    assert out.read_text(encoding="utf-8").splitlines()[-1] == "rs1\t1\t2000\tCC"


def test_same_size_correction_edits_take_effect_with_unchanged_mtime(
    tmp_path, correction_assets
):
    from wgsextract_cli.core.microarray import templates as microarray_utils

    body = tmp_path / "23andMe_V3.txt"
    body.write_bytes(b"rs1\t1\t1000\n")
    corrections = correction_assets / "corrections.tsv"
    corrections.write_bytes(b"23andMe_V3\trs1\t1\t1000\t2000\r\n")
    pinned_time_ns = 1_700_000_000_000_000_000
    os.utime(corrections, ns=(pinned_time_ns, pinned_time_ns))
    before = corrections.stat()
    assert list(microarray_utils.template_rows("23andMe_V3", str(body))) == [
        ("rs1", "1", "2000")
    ]

    corrections.write_bytes(b"23andMe_V3\trs1\t1\t1000\t3000\r\n")
    os.utime(corrections, ns=(pinned_time_ns, pinned_time_ns))
    after = corrections.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert list(microarray_utils.template_rows("23andMe_V3", str(body))) == [
        ("rs1", "1", "3000")
    ]


def test_ancestry_splits_alleles_into_columns_and_writes_no_calls_as_zero(tmp_path):
    out = _convert(
        tmp_path,
        "Ancestry_V2",
        ".txt",
        "rsid\tchromosome\tposition\tallele1\tallele2\r\n",
        "rs1\t1\t1000\r\nrsNo\t1\t4000\r\nrsGone\t1\t1\r\n",
        *[""] * 4,
    )

    assert out.splitlines()[1:] == [
        "rs1\t1\t1000\tA\tC",
        "rsNo\t1\t4000\t0\t0",
        "rsGone\t1\t1\t0\t0",
    ]


def test_ancestry_numbers_sex_chromosomes_and_mt(tmp_path):
    out = _convert(
        tmp_path,
        "Ancestry_V2",
        ".txt",
        "rsid\tchromosome\tposition\tallele1\tallele2\r\n",
        "rs1\t1\t1000\r\n",
        "rsX\t23\t5000\r\n",
        "rsY\t24\t6000\r\n",
        "rsPAR\t25\t60100\r\n",
        "rsMT\t26\t7000\r\n",
    )

    assert out.splitlines()[1:] == [
        "rs1\t1\t1000\tA\tC",
        "rsX\t23\t5000\tG\tG",
        "rsY\t24\t6000\tT\tT",
        "rsPAR\t25\t60100\tA\tG",
        "rsMT\t26\t7000\tC\tC",
    ]


def test_multi_part_bodies_are_written_in_part_order(tmp_path):
    out = _convert(
        tmp_path,
        "FTDNA_V3",
        ".csv",
        "RSID,CHROMOSOME,POSITION,RESULT\r\n",
        "rs1,1,1000,\r\n",
        "rsMT,MT,7000,\r\n",
        "rsX,X,5000,\r\n",
    )

    # FTDNA v3 is unquoted.
    assert out.splitlines() == [
        "RSID,CHROMOSOME,POSITION,RESULT",
        "rs1,1,1000,AC",
        "rsMT,MT,7000,CC",
        "rsX,X,5000,GG",
    ]


def test_ftdna_v2_quotes_every_field(tmp_path):
    out = _convert(
        tmp_path,
        "FTDNA_V2",
        ".csv",
        "RSID,CHROMOSOME,POSITION,RESULT\n",
        '"rs1","1","1000",\n"rsNo","1","4000",\n',
    )

    assert out == (
        'RSID,CHROMOSOME,POSITION,RESULT\n"rs1","1","1000","AC"\n"rsNo","1","4000","--"\n'
    )


def test_myheritage_v1_writes_ct_and_gt_reversed_and_v2_does_not(tmp_path):
    body = '"rs1","1","1000",\n"rs2","1","2000",\n"rs3","1","3000",\n'
    v1 = _convert(tmp_path / "v1", "MyHeritage_V1", ".csv", "RSID\n", body)
    v2 = _convert(tmp_path / "v2", "MyHeritage_V2", ".csv", "RSID\n", body)

    assert v1.splitlines()[1:] == [
        '"rs1","1","1000","AC"',
        '"rs2","1","2000","TC"',
        '"rs3","1","3000","TG"',
    ]
    assert v2.splitlines()[1:] == [
        '"rs1","1","1000","AC"',
        '"rs2","1","2000","CT"',
        '"rs3","1","3000","GT"',
    ]


def test_myheritage_v3_keeps_myheritage_quoting_and_allele_order(tmp_path):
    out = _convert(
        tmp_path,
        "MyHeritage_V3",
        ".csv",
        "RSID,CHROMOSOME,POSITION,RESULT\r\n",
        "rs2\t1\t2000\nrs3\t1\t3000\nrsGone\t1\t9999\n",
    )
    assert out == (
        "RSID,CHROMOSOME,POSITION,RESULT\r\n"
        '"rs2","1","2000","CT"\r\n'
        '"rs3","1","3000","GT"\r\n'
        '"rsGone","1","9999","--"\r\n'
    )


def test_ancestry_v2cd_layout_writes_its_numbered_sex_chromosomes(tmp_path):
    out = _convert(
        tmp_path,
        "Ancestry_V2cd",
        ".txt",
        "rsid\tchromosome\tposition\tallele1\tallele2\n",
        "rsX\t23\t5000\nrsY\t24\t6000\nrsMT\t26\t7000\nrsGone\t1\t9999\n",
    )
    assert out.splitlines()[1:] == [
        "rsX\t23\t5000\tG\tG",
        "rsY\t24\t6000\tT\tT",
        "rsMT\t26\t7000\tC\tC",
        "rsGone\t1\t9999\t0\t0",
    ]


def test_living_dna_is_tab_separated_with_double_dash_no_calls(tmp_path):
    out = _convert(
        tmp_path,
        "LDNA_V2",
        ".txt",
        "# rsid\tchromosome\tposition\tgenotype\r\n",
        "rsX\tX\t5000\t\r\nrsNo\t1\t4000\t\r\n",
    )

    assert out.splitlines()[1:] == ["rsX\tX\t5000\tGG", "rsNo\t1\t4000\t--"]


def test_23andme_api_reads_its_chrom_position_rsid_template(tmp_path):
    out = _convert(
        tmp_path,
        "23andMe_SNPs_API",
        ".txt",
        "# rsid\tchromosome\tposition\tgenotype\n",
        "chr1\t1000\trs1\nchrX\t5000\trsX\n",
    )

    assert out.splitlines()[1:] == ["rs1\t1\t1000\tAC", "rsX\tX\t5000\tGG"]


def test_an_unknown_format_is_refused_even_with_a_template_of_that_name(tmp_path):
    # #351 security review: the name is part of the template and output paths.
    with pytest.raises(WGSExtractError, match="Unknown microarray format"):
        _convert(tmp_path, "Custom_V1", ".txt", "", "rs3\t1\t3000\n")

    assert not (tmp_path / "out.txt").exists()


def test_a_corrupt_body_leaves_no_partial_vendor_file(tmp_path):
    root = _templates(tmp_path / "lib", "23andMe_V3.txt", "# head\n", "")
    body = root / "raw_file_templates" / "body"
    (body / "23andMe_V3.txt").unlink()
    (body / "23andMe_V3.txt.gz").write_bytes(gzip.compress(b"rs1\t1\t1000\n")[:-12])
    out = tmp_path / "out.txt"

    with pytest.raises(EOFError):
        convert_to_vendor_format(
            "23andMe_V3", _kit(tmp_path / "kit.txt"), str(out), str(root)
        )

    assert sorted(p.name for p in tmp_path.iterdir()) == ["kit.txt", "lib"]


def _convert_outputs(tmp_path: Path, formats: str, build: str | None = "hg19"):
    lib_root = tmp_path / "lib"
    _templates(
        lib_root, "23andMe_V5.txt", "# h\n", "rs1\t1\t1000\n", "rsMT\tMT\t7000\n"
    )
    _templates(lib_root, "FTDNA_V2.csv", "H\n", '"rs1","1","1000",\n')
    ref = lib_root / "ref.fa"
    ref.touch()
    outdir = tmp_path / "out"
    outdir.mkdir()
    microarray._convert_microarray_outputs(
        params=microarray_params(formats=formats),
        outdir=str(outdir),
        base_name="sample",
        lib=SimpleNamespace(root=str(lib_root), build=build, liftover_chain=None),
        combined_kit_txt=_kit(outdir / "sample_CombinedKit.txt"),
        ref_fasta=str(ref),
        start_total=0.0,
    )
    return outdir


def test_vendor_files_are_named_after_the_input_and_template(tmp_path):
    outdir = _convert_outputs(tmp_path, "all,23andMe-V5,ftdna_v2")

    assert sorted(p.name for p in outdir.iterdir()) == [
        "sample_23andMe_V5.zip",
        "sample_CombinedKit.txt",
        "sample_FTDNA_V2.zip",
    ]
    assert kit_text(outdir / "sample_23andMe_V5.zip") == (
        "# h\nrs1\t1\t1000\tAC\nrsMT\tMT\t7000\tC\n"
    )


def test_all_writes_only_the_combined_kit(tmp_path):
    outdir = _convert_outputs(tmp_path, "all")

    assert [p.name for p in outdir.iterdir()] == ["sample_CombinedKit.txt"]


def test_an_unknown_format_is_refused_by_name(tmp_path):
    with pytest.raises(UsageError, match="Unknown microarray format 'nonsense_v9'"):
        _convert_outputs(tmp_path, "nonsense_v9")


def test_t2t_input_is_refused(tmp_path):
    with pytest.raises(WGSExtractError, match="T2T"):
        _convert_outputs(tmp_path, "23andme_v5", build="T2Tv20")


# --- hg38 -> hg19 liftover ---------------------------------------------------


def _chain(path: Path, *chains: str) -> str:
    """A UCSC chain file (hg38 = target, hg19 = query)."""
    path.write_text("\n\n".join(chains) + "\n", encoding="utf-8")
    return str(path)


def _lift(tmp_path: Path, rows, chain: str, **kwargs) -> list[list[str]]:
    src = tmp_path / "kit_hg38.txt"
    src.write_text("".join("\t".join(r) + "\n" for r in rows), encoding="utf-8")
    out = tmp_path / "kit_hg19.txt"
    liftover_hg38_to_hg19(str(src), str(out), chain, **kwargs)
    return [line.split("\t") for line in out.read_text(encoding="utf-8").splitlines()]


# hg38 chr1 [0,1000) -> hg19 chr1 [100,1100); hg38 chr1 [2000,3000) -> hg19
# chr1 [5000,6000) (0-based, half-open); chr2 maps onto an alt contig.
TWO_BLOCKS = (
    "chain 1 chr1 10000 + 0 3000 chr1 10000 + 100 6000 1\n1000 1000 3900\n1000",
    "chain 1 chr2 10000 + 0 1000 chr2_alt 10000 + 0 1000 2\n1000",
    "chain 1 chrX 10000 + 0 1000 chrX 10000 + 0 1000 3\n1000",
)


def test_liftover_sorts_by_chromosome_and_drops_alt_contigs(tmp_path):
    rows = [
        ("rsX", "X", "10", "GG"),
        ("rsB", "1", "2500", "CT"),
        ("rsAlt", "2", "10", "AA"),
        ("rsA", "1", "500", "AC"),
        ("rsGap", "1", "1500", "TT"),
    ]

    lifted = _lift(tmp_path, rows, _chain(tmp_path / "c.chain", *TWO_BLOCKS))

    assert lifted == [
        ["rsA", "1", "600", "AC"],
        ["rsB", "1", "5500", "CT"],
        ["rsX", "X", "10", "GG"],
    ]


def test_liftover_without_a_header_uses_the_23andme_v3_head(tmp_path):
    root = _templates(tmp_path / "lib", "23andMe_V3.txt", "# v3 head\n", "")

    lifted = _lift(
        tmp_path,
        [("rsA", "1", "500", "AC")],
        _chain(tmp_path / "c.chain", *TWO_BLOCKS),
        templates_dir=str(root),
    )

    assert lifted == [["# v3 head"], ["rsA", "1", "600", "AC"]]


def test_liftover_missing_chain_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        _lift(tmp_path, [], str(tmp_path / "missing.chain"))


def test_liftover_maps_block_edges_one_based(tmp_path):
    rows = [("rsLast", "1", "1000", "AC"), ("rsBefore", "1", "2000", "CT")]

    lifted = _lift(tmp_path, rows, _chain(tmp_path / "c.chain", *TWO_BLOCKS))

    # hg38 1-based 1000 is 0-based 999, the first block's last base; 2000 is
    # 0-based 1999, in the gap.
    assert lifted == [["rsLast", "1", "1100", "AC"]]


@pytest.mark.parametrize("chrom", ["MT", "M", "chrM", "chrMT"])
def test_issue_1042_hg38_mt_keeps_rcrs_coordinates_and_gap_sites(tmp_path, chrom):
    chain = _chain(
        tmp_path / "c.chain",
        "chain 1 chrM 16569 + 0 1000 chrM 16571 + 2 1002 1\n1000",
    )

    lifted = _lift(
        tmp_path,
        [("rsMT", chrom, "500", "CC"), ("rsGap", chrom, "1200", "AA")],
        chain,
    )

    assert lifted == [
        ["rsMT", "MT", "500", "CC"],
        ["rsGap", "MT", "1200", "AA"],
    ]


def test_issue_1042_public_mt_markers_survive_real_chain_cold_and_warm(tmp_path):
    # The chrM entry of reference bootstrap v1's GRCh38_to_GRCh37.chain.gz
    # (Ensembl, contigs renamed chrN), SHA256 of the whole chain:
    # 2e56b1b7812c4f0de03220735e4a4e5cfba5247c5c74aa8495ff2605983071c9.
    chain = str(Path(__file__).parent / "fixtures" / "GRCh38_to_GRCh37.chrM.chain")
    rows = [("rs2853515", "MT", "73", "GG"), ("rs3937033", "MT", "16519", "CC")]
    root = _templates(
        tmp_path / "lib",
        "23andMe_V3.txt",
        "# public markers\n",
        "rs2853515\tMT\t73\nrs3937033\tMT\t16519\n",
    )
    for _ in range(2):
        lifted = _lift(tmp_path, rows, chain, reflib_dir=str(root))
        assert lifted == [list(row) for row in rows]
        kit = _kit(tmp_path / "kit.txt", lifted)
        out = tmp_path / "vendor.txt"
        convert_to_vendor_format("23andMe_V3", kit, str(out), str(root))
        assert out.read_text(encoding="utf-8").splitlines()[1:] == [
            "rs2853515\tMT\t73\tG",
            "rs3937033\tMT\t16519\tC",
        ]


@pytest.mark.parametrize("cached", [False, True])
def test_issue_1042_invalid_rcrs_coordinates_are_not_exported(tmp_path, cached):
    chain = _chain(tmp_path / "c.chain", *TWO_BLOCKS)
    rows = [("bad", "MT", str(position), "AA") for position in (-1, 0, 16570)] + [
        ("last", "MT", "16569", "CC")
    ]
    for _ in range(2):
        assert _lift(
            tmp_path,
            rows,
            chain,
            reflib_dir=str(tmp_path / "cache") if cached else None,
        ) == [["last", "MT", "16569", "CC"]]


def test_liftover_complements_genotypes_in_inverted_regions(tmp_path):
    chain = _chain(
        tmp_path / "c.chain",
        "chain 1 chr1 10000 + 0 1000 chr1 10000 - 0 1000 1\n1000",
    )

    lifted = _lift(tmp_path, [("rsInv", "1", "1", "AC")], chain)

    # hg38 chr1:1 is the last base of hg19's reverse-strand block: chr1:10000.
    # AC complements to TG, written in alphabetical order.
    assert lifted == [["rsInv", "1", "10000", "GT"]]


# hg38 chr1:101 has two chain placements (hg19 chr1:201 and chr1:301); chr1:1001
# one; chr2:1 lies on an inverted block (hg19 chr2:1000); chr3:5 and chr3:105
# both land on hg19 chr3:505; chr5:1 lands on chr1:301, one of chr1:101's.
MULTI_MAPPING = (
    "chain 100 chr1 10000 + 100 110 chr1 10000 + 200 210 1\n10",
    "chain 90 chr1 10000 + 100 110 chr1 10000 + 300 310 2\n10",
    "chain 80 chr1 10000 + 1000 1010 chr1 10000 + 5000 5010 3\n10",
    "chain 70 chr2 10000 + 0 10 chr2 1000 - 0 10 4\n10",
    "chain 60 chr3 10000 + 0 10 chr3 10000 + 500 510 5\n10",
    "chain 50 chr3 10000 + 100 110 chr3 10000 + 500 510 6\n10",
    "chain 40 chr5 10000 + 0 10 chr1 10000 + 300 310 7\n10",
)


def test_issue_853_multiply_placed_sites_are_no_calls_not_first_hit(tmp_path):
    """Issue 853: a site with two chain hits was exported at the first one."""
    lib_root = _templates(
        tmp_path / "lib",
        "23andMe_V5.txt",
        "# h\n",
        "rsAmb\t1\t201\nrsAmbAlt\t1\t301\nrsUniq\t1\t5001\n",
        "rsInv\t2\t1000\nrsCol\t3\t505\nrsGone\t1\t9000\n",
    )
    (lib_root / "ref.fa").touch()
    outdir = tmp_path / "out"
    outdir.mkdir()
    kit = [
        ("rsAmb", "1", "101", "AC"),
        ("rsUniq", "1", "1001", "AG"),
        ("rsInv", "2", "1", "AC"),
        ("rsCol1", "3", "5", "AA"),
        ("rsCol2", "3", "105", "GG"),
        ("rsGone", "1", "9000", "CT"),
        ("rsShare", "5", "1", "TT"),
    ]
    result = CommandResult(command="microarray")
    with collecting(result):
        microarray._convert_microarray_outputs(
            params=microarray_params(formats="23andme_v5"),
            outdir=str(outdir),
            base_name="sample",
            lib=SimpleNamespace(
                root=str(lib_root),
                build="hg38",
                liftover_chain=_chain(tmp_path / "c.chain", *MULTI_MAPPING),
            ),
            combined_kit_txt=_kit(outdir / "sample_CombinedKit.txt", kit),
            ref_fasta=str(lib_root / "ref.fa"),
            start_total=0.0,
        )

    assert kit_text(outdir / "sample_23andMe_V5.zip") == (
        "# h\nrsAmb\t1\t201\t--\nrsAmbAlt\t1\t301\t--\nrsUniq\t1\t5001\tAG\n"
        "rsInv\t2\t1000\tGT\nrsCol\t3\t505\t--\nrsGone\t1\t9000\t--\n"
    )
    assert {k: v for k, v in result.metrics.items() if k.startswith("liftover_")} == {
        "liftover_lifted": 2,
        "liftover_unmapped": 1,
        "liftover_alt_contig": 0,
        "liftover_ambiguous": 1,
        "liftover_collision": 3,
    }
    [warning] = [w for w in result.warnings if w.code == "liftover_ambiguous"]
    assert warning.details == {"ambiguous": 1, "collision": 3}


def test_issue_853_cached_projection_keeps_rejection_counts(tmp_path):
    chain = _chain(tmp_path / "c.chain", *MULTI_MAPPING)
    sites = [("chr1", 101), ("chr1", 1001), ("chr3", 5), ("chr3", 105)]
    library = str(tmp_path / "library")

    cold_rows, cold = project_coordinates(sites, chain, library)
    warm_rows, warm = project_coordinates(sites, chain, library)

    assert list(warm_rows) == list(cold_rows)
    assert warm == cold
    assert (cold.lifted, cold.ambiguous, cold.collision) == (1, 1, 2)


# --- 23andMe haploid calls, line endings, template fixes ----------------------


def _x_kit(path: Path, het_every: int) -> str:
    """A kit with 200 non-PAR chrX calls (every het_every-th heterozygous), a
    PAR call, and an MT call."""
    rows = [
        (f"rsX{i}", "X", str(3_000_000 + i), "AG" if i % het_every == 0 else "GG")
        for i in range(200)
    ]
    rows += [("rsPAR", "X", "60100", "CC"), ("rsMT", "MT", "7000", "TT")]
    return _kit(path, rows)


def _convert_x_kit(tmp_path: Path, het_every: int) -> dict[str, str]:
    body = "rsX1\tX\t3000001\nrsX2\tX\t3000002\nrsPAR\tX\t60100\nrsMT\tMT\t7000\n"
    root = _templates(tmp_path / "lib", "23andMe_V3.txt", "# h\n", body)
    out = tmp_path / "out.txt"
    kit = _x_kit(tmp_path / "kit.txt", het_every)
    convert_to_vendor_format("23andMe_V3", kit, str(out), str(root))
    return dict(
        line.split("\t")[::3]
        for line in out.read_text(encoding="utf-8").splitlines()[1:]
    )


def test_23andme_writes_a_mans_x_outside_the_pars_as_one_letter(tmp_path):
    calls = _convert_x_kit(tmp_path, het_every=1000)

    assert calls == {"rsX1": "G", "rsX2": "G", "rsPAR": "CC", "rsMT": "T"}


def test_23andme_keeps_a_womans_x_diploid(tmp_path):
    calls = _convert_x_kit(tmp_path, het_every=3)

    assert calls == {"rsX1": "GG", "rsX2": "GG", "rsPAR": "CC", "rsMT": "T"}


def test_body_line_endings_follow_the_head(tmp_path):
    out = _convert(tmp_path, "23andMe_V3", ".txt", "# h\r\n", "rs1\t1\t1000\n")

    assert out == "# h\r\nrs1\t1\t1000\tAC\r\n"


def test_vendor_xy_chromosome_is_the_x_par(tmp_path):
    out = _convert(
        tmp_path,
        "MyHeritage_V2",
        ".csv",
        "RSID,CHROMOSOME,POSITION,RESULT\n",
        '"rsPAR","XY","60100"\n',
    )

    assert out.splitlines()[1] == '"rsPAR","XY","60100","AG"'


def test_template_corrections_move_yoruba_mt_positions_to_the_rcrs(tmp_path):
    root = _templates(
        tmp_path / "lib", "23andMe_V4.txt", "# h\n", "rs397507452\tMT\t7444\n"
    )
    kit = _kit(tmp_path / "kit.txt", [("i1", "MT", "7443", "AA")])
    out = tmp_path / "out.txt"

    convert_to_vendor_format("23andMe_V4", kit, str(out), str(root))

    assert out.read_text(encoding="utf-8") == "# h\nrs397507452\tMT\t7443\tA\n"


def test_ftdna_v1_finds_calls_at_its_markers_lifted_positions(tmp_path):
    root = _templates(
        tmp_path / "lib",
        "FTDNA_V1_Affy.csv",
        "RSID,CHROMOSOME,POSITION,RESULT\n",
        "rsA,1,500\nrsB,1,1500\n",
    )
    # NCBI36 chr1 [0,1000) is GRCh37 chr1 [100,1100); 1500 is unmapped.
    chain = _chain(
        tmp_path / "hg18ToHg19.chain",
        "chain 1 chr1 10000 + 0 1000 chr1 10000 + 100 1100 1\n1000",
    )
    kit = _kit(tmp_path / "kit.txt", [("rsOther", "1", "600", "CT")])
    out = tmp_path / "out.csv"

    convert_to_vendor_format("FTDNA_V1_Affy", kit, str(out), str(root), chain)

    assert out.read_text(encoding="utf-8").splitlines()[1:] == [
        "rsA,1,500,CT",
        "rsB,1,1500,--",
    ]


def test_ftdna_v1_complements_calls_in_regions_inverted_since_ncbi36(tmp_path):
    root = _templates(
        tmp_path / "lib",
        "FTDNA_V1_Affy.csv",
        "RSID,CHROMOSOME,POSITION,RESULT\n",
        "rsInv,1,1\n",
    )
    # NCBI36 chr1:1 is the last base of GRCh37's reverse-strand block: chr1:10000.
    chain = _chain(
        tmp_path / "hg18ToHg19.chain",
        "chain 1 chr1 10000 + 0 1000 chr1 10000 - 0 1000 1\n1000",
    )
    kit = _kit(tmp_path / "kit.txt", [("rsInv", "1", "10000", "AC")])
    out = tmp_path / "out.csv"

    convert_to_vendor_format("FTDNA_V1_Affy", kit, str(out), str(root), chain)

    assert out.read_text(encoding="utf-8").splitlines()[1:] == ["rsInv,1,1,GT"]


def test_ftdna_y_files_find_calls_at_their_grch38_markers_lifted(tmp_path):
    root = _templates(
        tmp_path / "lib",
        "FTDNA_V2Y.csv",
        "RSID,CHROMOSOME,POSITION,RESULT\n",
        "Z57,Y,500\nCTS2,Y,1500\n",
    )
    # GRCh38 chrY [0,1000) is GRCh37 chrY [2000,3000); 1500 is unmapped.
    chain = _chain(
        tmp_path / "hg38ToHg19.chain",
        "chain 1 chrY 10000 + 0 1000 chrY 10000 + 2000 3000 1\n1000",
    )
    kit = _kit(tmp_path / "kit.txt", [("rsY", "Y", "2500", "GG")])
    out = tmp_path / "out.csv"

    convert_to_vendor_format("FTDNA_V2Y", kit, str(out), str(root), chain)

    # Written at the file's own GRCh38 positions, with FTDNA's doubled calls.
    assert out.read_text(encoding="utf-8").splitlines()[1:] == [
        "Z57,Y,500,GG",
        "CTS2,Y,1500,--",
    ]


def test_selfdecode_is_written_on_grch38_in_the_vendors_layout(tmp_path):
    import re

    from wgsextract_cli.core.microarray.formats import get_template_format
    from wgsextract_cli.core.microarray.templates import _PACKAGED_TEMPLATES

    # SelfDecode delivers GRCh38 only: there is no GRCh37 SelfDecode format.
    assert get_template_format("SelfDecode_V1") == {
        "suffix": ".txt",
        "parts": 1,
        "build": "GRCh38",
    }
    head = (_PACKAGED_TEMPLATES / "head" / "SelfDecode_V1.txt").read_text(
        encoding="utf-8"
    )
    root = _templates(
        tmp_path / "lib",
        "SelfDecode_V1.txt",
        head,
        "rs1\t1\t500\nrsPar\tX\t2700500\nrsY\tY\t3000\n"
        "MTReverseHPR\tMT\t325\nrsGone\t1\t5000\n",
    )
    # GRCh38 -> GRCh37: chr1 [0,1000) -> [100,1100); chrX's PAR1 block moves
    # 100 kb; chrY is unchanged. No chrM chain: the rCRS MT is not lifted.
    chain = _chain(
        tmp_path / "hg38ToHg19.chain",
        "chain 1 chr1 10000 + 0 1000 chr1 10000 + 100 1100 1\n1000",
        "chain 1 chrX 200000000 + 2700000 2701000 chrX 200000000 + "
        "2600000 2601000 2\n1000",
        "chain 1 chrY 10000 + 0 10000 chrY 10000 + 0 10000 3\n10000",
    )
    rows = [
        ("rs1", "1", "600", "AG"),
        ("rsPar", "X", "2600500", "CC"),
        ("rsY", "Y", "3000", "GG"),
        ("rsMT", "MT", "325", "TT"),
    ]
    # Enough homozygous X calls outside the PARs make the kit male.
    rows += [(f"x{i}", "X", str(10_000_000 + i), "CC") for i in range(200)]
    out = tmp_path / "out.txt"

    convert_to_vendor_format(
        "SelfDecode_V1", _kit(tmp_path / "kit.txt", rows), str(out), str(root), chain
    )

    data = out.read_bytes().decode()
    assert "\r" not in data
    lines = data.splitlines()
    assert lines[:5] == [
        "# Pipeline Version: 2.00",
        "# Source: SelfDecode",
        "# Assembly: GRCh38",
        "# Chromosomes: 1-22, X, Y, MT",
        "# SNPs: 5",
    ]
    assert lines[5] == "# Sex: M"
    assert re.fullmatch(r"# Date created: [A-Z][a-z]+ \d{1,2}, \d{4}", lines[6])
    # GRCh38 positions; a man's whole X, Y and MT as one letter, PARs included.
    assert lines[7:] == [
        "# rsid\tchromosome\tposition\tgenotype",
        "rs1\t1\t500\tAG",
        "rsPar\tX\t2700500\tC",
        "rsY\tY\t3000\tG",
        "MTReverseHPR\tMT\t325\tT",
        "rsGone\t1\t5000\t--",
    ]
    assert not Path(str(out) + ".tmp.body").exists()


def test_selfdecode_head_names_the_kits_sex_count_and_date():
    from datetime import date

    from wgsextract_cli.core.microarray.templates import _fill_head

    head = "# SNPs: {snps}\n# Sex: {sex}\n# Date created: {date}\n"
    assert _fill_head(head, 686779, False, date(2023, 7, 14)) == (
        "# SNPs: 686779\n# Sex: F\n# Date created: July 14, 2023\n"
    )


def test_packaged_selfdecode_template_is_on_grch38():
    from itertools import islice

    from wgsextract_cli.core.microarray.templates import (
        _PACKAGED_TEMPLATES,
        template_rows,
    )

    body = _PACKAGED_TEMPLATES / "body" / "SelfDecode_V1.txt.gz"
    head_rows = islice(template_rows("SelfDecode_V1", str(body)), 20)
    rows = {marker: (chrom, pos) for marker, chrom, pos in head_rows}
    # rs3131972 is at 752,721 on GRCh37.
    assert rows["rs3131972"] == ("1", "817341")


@pytest.mark.parametrize(
    ("name", "suffix", "expected"),
    [
        # SelfDecode writes a man's X, Y and MT as one letter, like 23andMe.
        ("SelfDecode_V1", ".txt", ["rsX\tX\t5000000\tA", "rsY\tY\t3000000\tG"]),
        # Genera only Y and MT.
        ("Genera_V1", ".csv", ["rsX,X,5000000,AA", "rsY,Y,3000000,G"]),
    ],
)
def test_single_letter_haploid_calls_follow_the_vendor(
    tmp_path, name, suffix, expected
):
    root = _templates(
        tmp_path / "lib", name + suffix, "", "rsX\tX\t5000000\nrsY\tY\t3000000\n"
    )
    rows = [("rsX", "X", "5000000", "AA"), ("rsY", "Y", "3000000", "GG")]
    # Enough homozygous X calls outside the PARs make the kit male.
    rows += [(f"x{i}", "X", str(10_000_000 + i), "CC") for i in range(200)]
    out = tmp_path / ("out" + suffix)

    convert_to_vendor_format(
        name, _kit(tmp_path / "kit.txt", rows), str(out), str(root)
    )

    assert out.read_text(encoding="utf-8").splitlines() == expected


def test_a_delta_templates_bases_are_among_its_freshness_inputs():
    from wgsextract_cli.core.microarray.templates import (
        _PACKAGED_TEMPLATES,
        template_resource_paths,
    )

    names = [
        path.name
        for path in template_resource_paths(
            str(_PACKAGED_TEMPLATES.parent), "meuDNA_V2"
        )
    ]
    assert "meuDNA_V2.csv.delta.gz" in names
    # meuDNA_V2 is stored against Genera_V1, itself against MyHeritage_V3.
    assert "Genera_V1.csv.delta.gz" in names
    assert "MyHeritage_V3.csv.gz" in names


def test_delta_template_resolves_base_in_reference_library_bootstrap(tmp_path):
    from wgsextract_cli.core.microarray.templates import template_resource_paths

    templates = tmp_path / "microarray/raw_file_templates"
    body = templates / "body"
    head = templates / "head"
    body.mkdir(parents=True)
    head.mkdir(parents=True)
    (head / "Ancestry_V2ab.txt").write_text(
        "rsid\tchromosome\tposition\tallele1\tallele2\n", encoding="utf-8"
    )
    with gzip.open(body / "Ancestry_V2cd.txt.gz", "wt", encoding="utf-8") as handle:
        handle.write("rsLocalBase\t1\t100\nrsSkipped\t1\t150\n")
    with gzip.open(
        body / "Ancestry_V2ab.txt.delta.gz", "wt", encoding="utf-8"
    ) as handle:
        handle.write("#base\tAncestry_V2cd\n=1\n+rsLocalDelta\t1\t200\n")

    out = tmp_path / "out.txt"
    kit = _kit(
        tmp_path / "kit.txt",
        [("rsLocalBase", "1", "100", "AG"), ("rsLocalDelta", "1", "200", "CT")],
    )
    convert_to_vendor_format("Ancestry_V2ab", kit, str(out), str(tmp_path))

    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "rsid\tchromosome\tposition\tallele1\tallele2",
        "rsLocalBase\t1\t100\tA\tG",
        "rsLocalDelta\t1\t200\tC\tT",
    ]
    assert body / "Ancestry_V2cd.txt.gz" in template_resource_paths(
        str(tmp_path), "Ancestry_V2ab"
    )


def test_an_older_librarys_grch37_selfdecode_body_yields_to_the_packaged_one(
    tmp_path, monkeypatch
):
    import hashlib

    from wgsextract_cli.core.microarray import formats
    from wgsextract_cli.core.microarray.templates import (
        _PACKAGED_TEMPLATES,
        _resolve_templates_for_format,
    )

    old = tmp_path / "lib/microarray/raw_file_templates/body/SelfDecode_V1.txt.gz"
    old.parent.mkdir(parents=True)
    with gzip.open(old, "wt", encoding="utf-8") as handle:
        handle.write("rs3131972\t1\t752721\n")
    data = old.read_bytes()
    # Stands in for the GRCh37 body a v0.4 bootstrap installs.
    monkeypatch.setitem(
        formats._SUPERSEDED_BODIES,
        ("SelfDecode_V1", ".txt.gz"),
        frozenset({(len(data), hashlib.sha256(data).hexdigest())}),
    )
    roots = [str(tmp_path / "lib/microarray"), str(_PACKAGED_TEMPLATES.parent)]
    root, bodies = _resolve_templates_for_format(
        roots, "SelfDecode_V1", formats.get_template_format("SelfDecode_V1")
    )
    assert Path(root) == _PACKAGED_TEMPLATES
    # A library body that is not the known GRCh37 one still comes first.
    old.write_bytes(data + b"\n")
    root, _ = _resolve_templates_for_format(
        roots, "SelfDecode_V1", formats.get_template_format("SelfDecode_V1")
    )
    assert Path(root) == tmp_path / "lib/microarray/raw_file_templates"
