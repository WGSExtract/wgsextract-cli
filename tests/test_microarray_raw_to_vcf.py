"""Tests for microarray raw-data to imputation-panel VCF conversion (PROD-8)."""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.commands.call import imputation as imputation_cmd
from wgsextract_cli.core import imputation_panel
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.errors import DownloadRequired
from wgsextract_cli.core.imputation_panel import ChromosomePanel
from wgsextract_cli.core.microarray.raw_to_vcf import convert_raw_to_panel_vcf
from wgsextract_cli.core.tool_catalog import imputation_host_supported
from wgsextract_cli.core.utils import MissingDependencyError, UsageError, run_command

needs_htslib = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bcftools", "bgzip", "tabix")),
    reason="requires bcftools, bgzip, tabix",
)

_CHAIN_SIZE = 1_000_000


def _chain(*blocks: tuple[str, int, str, str, int, int]) -> str:
    """UCSC chain text; each block is (source chrom, source start, target chrom,
    target strand, target start, length), 0-based."""
    parts = []
    for num, (t_chrom, t_start, q_chrom, q_strand, q_start, length) in enumerate(
        blocks, 1
    ):
        parts.append(
            f"chain 1000 {t_chrom} {_CHAIN_SIZE} + {t_start} {t_start + length} "
            f"{q_chrom} {_CHAIN_SIZE} {q_strand} {q_start} {q_start + length} {num}\n"
            f"{length}\n\n"
        )
    return "".join(parts)


def _write_chain(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(gzip.compress(text.encode("utf-8")))
    return path


def _make_panel_with_records(
    tmp_path: Path, records: list[tuple[int, str, str, str]]
) -> ChromosomePanel:
    plain = tmp_path / "panel.chr20.vcf"
    lines = [
        "##fileformat=VCFv4.2\n",
        "##contig=<ID=chr20,length=64444167>\n",
        '##INFO=<ID=AC,Number=A,Type=Integer,Description="Allele count">\n',
        '##INFO=<ID=AN,Number=1,Type=Integer,Description="Total alleles">\n',
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tREF1\n",
    ]
    for pos, var_id, ref, alt in records:
        lines.append(
            f"chr20\t{pos}\t{var_id}\t{ref}\t{alt}\t.\tPASS\tAC=1;AN=2\tGT\t0|1\n"
        )
    plain.write_text("".join(lines), encoding="utf-8")
    run_command(["bgzip", "-f", str(plain)])
    gz = tmp_path / "panel.chr20.vcf.gz"
    run_command(["tabix", "-p", "vcf", str(gz)])
    return ChromosomePanel(
        chrom="chr20",
        panel=gz,
        gmap=tmp_path / "gmap.txt",
        plink_map=tmp_path / "plink.map",
        chunks=[],
    )


def _install_mock_panel(
    reflib: Path, records: list[tuple[int, str, str, str]]
) -> ChromosomePanel:
    base = reflib / imputation_panel.FOLDER / imputation_panel.PANEL_ID / "chr20"
    base.mkdir(parents=True, exist_ok=True)
    panel = _make_panel_with_records(base, records)
    panel.panel.replace(base / "panel.vcf.gz")
    Path(f"{panel.panel}.tbi").replace(base / "panel.vcf.gz.tbi")
    (base / "map.gmap.gz").write_bytes(gzip.compress(b"pos chr cM\n1000 20 0.1\n"))
    (base / "map.plink").write_text("chr20\t.\t0.1\t1000\n", encoding="utf-8")
    (base / "bins").mkdir(exist_ok=True)
    (base / "bins" / "0.bin").write_bytes(b"stub")
    marker = {
        "layout": imputation_panel.LAYOUT_VERSION,
        "panel": imputation_panel.PANEL_LABEL,
        "panel_sha256": imputation_panel._PANEL["chr20"][1],
        "map_sha256": imputation_panel._MAPS["chr20"],
        "glimpse": "2.0.1",
        "chunks": [["chr20:1-1000000", "chr20:1-1000000", "bins/0.bin"]],
    }
    (base / ".installed.json").write_text(json.dumps(marker), encoding="utf-8")
    return imputation_panel.require("chr20", str(reflib), None)


def _make_panel(tmp_path: Path) -> ChromosomePanel:
    plain = tmp_path / "panel.chr20.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr20,length=64444167>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tREF1\n"
        "chr20\t1000\trs1\tA\tG\t.\tPASS\t.\tGT\t0|1\n"
        "chr20\t2000\trs2\tC\tT\t.\tPASS\t.\tGT\t0|1\n"
        "chr20\t3000\trs3\tA\tT\t.\tPASS\t.\tGT\t0|1\n"
        "chr20\t4000\trs4\tA\tC\t.\tPASS\t.\tGT\t0|1\n",
        encoding="utf-8",
    )
    run_command(["bgzip", "-f", str(plain)])
    gz = tmp_path / "panel.chr20.vcf.gz"
    run_command(["tabix", "-p", "vcf", str(gz)])
    return ChromosomePanel(
        chrom="chr20",
        panel=gz,
        gmap=tmp_path / "gmap.txt",
        plink_map=tmp_path / "plink.map",
        chunks=[],
    )


@needs_htslib
def test_convert_raw_to_panel_vcf_conforms_alleles_and_reports_drops(
    tmp_path: Path,
) -> None:
    panel = _make_panel(tmp_path)
    raw = tmp_path / "sample_23andme.txt"
    raw.write_text(
        "# This data file generated by 23andMe\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t20\t1000\tAG\n"  # direct match -> 0/1
        "rs2\t20\t2000\tAA\n"  # opposite strand of C/T (A->T) -> flipped 1/1
        "rs3\t20\t3000\tAT\n"  # palindromic A/T -> strand_ambiguous
        "rs4\t20\t4000\tAG\n"  # neither {A,C} nor complement {T,G} -> allele_mismatch
        "rs5\t20\t5000\tAA\n"  # not_in_panel
        "rs6\t20\t1000\tAA\n"  # duplicate of chr20:1000
        "rs7\t20\t6000\t--\n"  # no_call
        "rs8\t20\t7000\tII\n"  # indel_code
        "rs9\tX\t10000\tAA\n"  # non_autosomal
        "rs10\t1\t9000\tGG\n",  # outside_requested_chromosomes
        encoding="utf-8",
    )

    out_vcf = tmp_path / "converted.vcf.gz"
    report = convert_raw_to_panel_vcf(raw, [panel], out_vcf, build="hg38")

    assert report.source_build == "hg38"
    assert report.sample == "sample_23andme"
    assert report.kept_sites == 2
    assert report.strand_flipped == 1
    assert report.dropped["strand_ambiguous"] == 1
    assert report.dropped["allele_mismatch"] == 1
    assert report.dropped["not_in_panel"] == 1
    assert report.dropped["duplicate"] == 1
    assert report.dropped["no_call"] == 1
    assert report.dropped["indel_code"] == 1
    assert report.dropped["non_autosomal"] == 1
    assert report.dropped["outside_requested_chromosomes"] == 1
    assert out_vcf.is_file()
    assert Path(f"{out_vcf}.tbi").is_file()

    records = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%CHROM\t%POS\t%ID\t%REF\t%ALT\t[%GT]\n",
            str(out_vcf),
        ],
        capture_output=True,
    ).stdout.splitlines()
    assert records == [
        "chr20\t1000\trs1\tA\tG\t0/1",
        "chr20\t2000\trs2\tC\tT\t1/1",
    ]


def test_call_impute_params_raw_input_and_build_validation(tmp_path: Path) -> None:
    raw = tmp_path / "chip.txt"
    params = api.CallImputeParams(raw_input=raw, build="hg19")
    assert params.raw_input == raw
    assert params.build == "hg19"

    with pytest.raises(UsageError, match="--build requires --raw-input"):
        api.CallImputeParams(vcf_input=tmp_path / "a.vcf.gz", build="hg19")

    with pytest.raises(UsageError, match="exactly one of --input"):
        api.CallImputeParams(raw_input=raw, vcf_input=tmp_path / "a.vcf.gz")


@needs_htslib
@pytest.mark.parametrize(
    "allele_order",
    [
        [("A", "G"), ("A", "C")],
        [("A", "C"), ("A", "G")],
    ],
)
def test_multiallelic_split_panel_site_never_corrupts_genotype(
    tmp_path: Path, allele_order: list[tuple[str, str]]
) -> None:
    """Split multiallelic panel positions (A/G + A/C in either order) must be
    dropped instead of letting GG complement into CC against the last record."""
    records = [
        (1000, f"rs_multi_{idx}", ref, alt)
        for idx, (ref, alt) in enumerate(allele_order, 1)
    ]
    records.append((2000, "rs_keep", "A", "G"))
    panel = _make_panel_with_records(tmp_path, records)

    raw = tmp_path / "sample.txt"
    raw.write_text(
        "# Reference build: GRCh38\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs_multi\t20\t1000\tGG\n"
        "rs_keep\t20\t2000\tAG\n",
        encoding="utf-8",
    )

    out_vcf = tmp_path / "converted.vcf.gz"
    report = convert_raw_to_panel_vcf(raw, [panel], out_vcf)

    assert report.kept_sites == 1
    assert report.strand_flipped == 0
    assert report.dropped["multiallelic_panel_site"] == 1
    written = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%CHROM\t%POS\t%ID\t%REF\t%ALT\t[%GT]\n",
            str(out_vcf),
        ],
        capture_output=True,
    ).stdout.splitlines()
    assert written == ["chr20\t2000\trs_keep\tA\tG\t0/1"]


@needs_htslib
def test_assumed_source_build_requires_explicit_build_flag(tmp_path: Path) -> None:
    """Unrecognized files whose build is only assumed must fail cleanly unless
    the caller passes --build, avoiding accidental GRCh37->GRCh38 liftover."""
    panel = _make_panel(tmp_path)
    raw = tmp_path / "no_header_chip.txt"
    raw.write_text(
        "rsid\tchromosome\tposition\tgenotype\nrs1\t20\t1000\tAG\n",
        encoding="utf-8",
    )

    with pytest.raises(UsageError, match="--build"):
        convert_raw_to_panel_vcf(raw, [panel], tmp_path / "out.vcf.gz")

    # An explicit declared build in the file header succeeds without --build.
    declared = tmp_path / "declared_grch38.txt"
    declared.write_text(
        "# Reference build: GRCh38\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs1\t20\t1000\tAG\n",
        encoding="utf-8",
    )
    report = convert_raw_to_panel_vcf(declared, [panel], tmp_path / "ok.vcf.gz")
    assert report.source_build == "hg38"
    assert report.kept_sites == 1


@needs_htslib
@pytest.mark.parametrize("ambiguous_first", [True, False])
def test_liftover_reserves_ambiguous_destinations_and_complements_inversions(
    tmp_path: Path, ambiguous_first: bool
) -> None:
    """Ambiguous markers must reserve all candidate destination coordinates so
    no second marker survives on a collided target; inverted segments must
    complement genotypes."""
    lib = tmp_path / "reflib"
    chain_text = _chain(
        ("chr20", 1000, "chr20", "+", 11000, 1000),  # 1501 -> 11501 (forward)
        ("chr20", 3000, "chr20", "-", 100000, 1000),  # 3501 -> 899500 (inverted)
        ("chr20", 5000, "chr5", "+", 5000, 1000),  # 5501 -> chr5 (dropped)
        ("chr20", 7000, "chr20", "+", 20000, 100),  # 7051 -> 20051 (collision)
        ("chr20", 8000, "chr20", "+", 20000, 100),  # 8051 -> 20051 (collision)
        ("chr20", 9000, "chr20", "+", 30000, 100),  # 9051 -> 30051 and 40051
        ("chr20", 9000, "chr20", "+", 40000, 100),
        ("chr20", 10000, "chr20", "+", 30000, 100),  # 10051 -> 30051 (blocked!)
    )
    _write_chain(lib, "GRCh37_to_GRCh38.chain.gz", chain_text)

    panel = _make_panel_with_records(
        tmp_path,
        [
            (11501, "rs_fwd", "A", "G"),
            (20051, "rs_col", "A", "G"),
            (30051, "rs_ambig_target", "A", "G"),
            (40051, "rs_ambig_alt", "A", "G"),
            (899500, "rs_inv", "C", "T"),
        ],
    )

    ambig_lines = (
        ["rs_ambig\t20\t9051\tAG\n", "rs_blocked\t20\t10051\tAA\n"]
        if ambiguous_first
        else ["rs_blocked\t20\t10051\tAA\n", "rs_ambig\t20\t9051\tAG\n"]
    )
    raw = tmp_path / "hg19_sample.txt"
    raw.write_text(
        "# Reference build: GRCh37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs_fwd\t20\t1501\tAG\n"
        "rs_inv\t20\t3501\tAG\n"  # inverted -> TC -> matches C/T as 0/1
        "rs_other\t20\t5501\tAA\n"
        "rs_col1\t20\t7051\tAA\n"
        "rs_col2\t20\t8051\tGG\n" + "".join(ambig_lines),
        encoding="utf-8",
    )

    out_vcf = tmp_path / "lifted.vcf.gz"
    report = convert_raw_to_panel_vcf(raw, [panel], out_vcf, reflib=str(lib))

    assert report.source_build == "hg19"
    assert report.kept_sites == 2
    assert report.liftover_inverted == 1
    assert report.dropped["liftover_dropped"] == 5
    written = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%CHROM\t%POS\t%ID\t%REF\t%ALT\t[%GT]\n",
            str(out_vcf),
        ],
        capture_output=True,
    ).stdout.splitlines()
    assert written == [
        "chr20\t11501\trs_fwd\tA\tG\t0/1",
        "chr20\t899500\trs_inv\tC\tT\t0/1",
    ]


@needs_htslib
@pytest.mark.skipif(
    not imputation_host_supported(), reason="requires a supported imputation host"
)
def test_raw_input_without_ref_uses_configured_default_reference_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running call impute --raw-input without --ref must resolve the configured
    reference library so liftover chains are discovered alongside panels."""
    reflib = tmp_path / "default_reflib"
    _install_mock_panel(reflib, [(11501, "rs_fwd", "A", "G")])
    _write_chain(
        reflib,
        "GRCh37_to_GRCh38.chain.gz",
        _chain(("chr20", 1000, "chr20", "+", 11000, 1000)),
    )
    monkeypatch.setitem(settings, "reference_library", str(reflib))

    raw = tmp_path / "hg19_raw.txt"
    raw.write_text(
        "# Reference build: GRCh37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs_fwd\t20\t1501\tAG\n",
        encoding="utf-8",
    )
    captured_converted: list[str] = []
    real_run_command = imputation_cmd.run_command

    def fake_beagle_run(cmd, **kwargs):
        if cmd and str(cmd[0]) == "fake-beagle":
            gt_path = next(
                str(c) for c in cmd if str(c).startswith("gt=")
            ).removeprefix("gt=")
            out_prefix = next(
                str(c) for c in cmd if str(c).startswith("out=")
            ).removeprefix("out=")
            rows = real_run_command(
                [
                    "bcftools",
                    "query",
                    "-f",
                    "%CHROM\t%POS\t%REF\t%ALT\t[%GT]\n",
                    gt_path,
                ],
                capture_output=True,
            ).stdout.splitlines()
            captured_converted.extend(rows)
            plain_out = Path(f"{out_prefix}.vcf")
            plain_out.write_text(
                "##fileformat=VCFv4.2\n"
                "##contig=<ID=chr20,length=64444167>\n"
                '##INFO=<ID=IMP,Number=0,Type=Flag,Description="Imputed">\n'
                '##INFO=<ID=DR2,Number=1,Type=Float,Description="Dosage R2">\n'
                '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
                '##FORMAT=<ID=GP,Number=G,Type=Float,Description="Genotype Prob">\n'
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\thg19_raw\n"
                "chr20\t11501\trs_fwd\tA\tG\t.\tPASS\tDR2=1.0\tGT:GP\t0|1:0,1,0\n",
                encoding="utf-8",
            )
            real_run_command(["bgzip", "-f", str(plain_out)])
            return None
        return real_run_command(cmd, **kwargs)

    monkeypatch.setattr(imputation_cmd, "pixi_env_prefix", lambda _env: tmp_path)
    monkeypatch.setattr(
        imputation_cmd, "beagle_command", lambda _prefix: ["fake-beagle"]
    )
    monkeypatch.setattr(imputation_cmd, "run_command", fake_beagle_run)

    outdir = tmp_path / "out"
    result = api.call.impute(
        api.CallImputeParams(
            raw_input=raw,
            chromosomes="chr20",
            outdir=outdir,
        )
    )

    assert result.status == "ok"
    assert captured_converted == ["chr20\t11501\tA\tG\t0/1"]
    assert (outdir / "imputed.vcf.gz").is_file()


@needs_htslib
@pytest.mark.skipif(
    not imputation_host_supported(), reason="requires a supported imputation host"
)
def test_missing_liftover_chain_exits_with_missing_prerequisite_code_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing liftover chains must raise DownloadRequired / MissingDependencyError
    and exit with code 3 through the CLI/API error contract."""
    reflib = tmp_path / "reflib_no_chain"
    panel = _install_mock_panel(reflib, [(11501, "rs_fwd", "A", "G")])
    monkeypatch.setitem(settings, "reference_library", str(reflib))

    raw = tmp_path / "hg19_raw.txt"
    raw.write_text(
        "# Reference build: GRCh37\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs_fwd\t20\t1501\tAG\n",
        encoding="utf-8",
    )

    with pytest.raises(DownloadRequired) as exc_info:
        convert_raw_to_panel_vcf(
            raw, [panel], tmp_path / "out.vcf.gz", reflib=str(reflib)
        )
    assert isinstance(exc_info.value, MissingDependencyError)

    result = api.call.impute(
        api.CallImputeParams(
            raw_input=raw,
            chromosomes="chr20",
            ref=reflib,
            outdir=tmp_path / "cli_out",
        ),
        check=False,
    )
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "public_data_missing"
