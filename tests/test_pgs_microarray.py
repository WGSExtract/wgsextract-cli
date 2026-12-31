"""Focused tests for microarray PGS auto-imputation and imputed microarray export."""

from __future__ import annotations

import gzip
import shutil
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.commands.health import pgs as pgs_cmd
from wgsextract_cli.core.microarray.imputed_raw import export_imputed_microarray
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.utils import UsageError

FIXTURES = Path(__file__).parent / "fixtures" / "pgs"

pytestmark = [
    pytest.mark.skipif(
        not shutil.which("bcftools") or not shutil.which("bgzip"),
        reason="needs bcftools and bgzip",
    ),
]


def _make_imputed_vcf(dest: Path, sample: str = "chip_sample") -> Path:
    text = (
        "##fileformat=VCFv4.2\n"
        "##wgsextract_imputation=<Tool=Beagle,Version=5.5,Panel=1KG>\n"
        "##contig=<ID=chr1,length=248956422>\n"
        '##FILTER=<ID=ImpLowConf,Description="Low GP">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample}\n"
        "chr1\t10\trs10\tA\tG\t.\tPASS\t.\tGT\t0|1\n"
        "chr1\t20\trs20\tC\tT\t.\tPASS\t.\tGT\t1|1\n"
        "chr1\t30\trs30\tG\tA\t.\tImpLowConf\t.\tGT\t0|1\n"
    )
    with gzip.open(dest, "wt", encoding="utf-8", newline="\n") as out:
        out.write(text)
    return dest


def _write_chain(reflib: Path, name: str, body: str) -> Path:
    chain = reflib / name
    chain.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(chain, "wt", encoding="utf-8") as handle:
        handle.write(body)
    return chain


def _simple_chain(src: str, dst: str, shift: int) -> str:
    return (
        f"chain 100000 {src} 250000000 + {10000 if shift < 0 else 0} "
        f"{20000 if shift < 0 else 10000} {dst} 250000000 + "
        f"{0 if shift < 0 else 10000} {10000 if shift < 0 else 20000} 1\n"
        "10000\n\n"
    )


def test_pgs_microarray_reuses_existing_imputed_vcf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "chip_sample.txt"
    raw.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs10\t1\t10\tAG\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    outdir.mkdir()
    existing = _make_imputed_vcf(outdir / "chip_sample_imputed.vcf.gz")
    import json
    from dataclasses import asdict

    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import manifest_path_for

    manifest_file = manifest_path_for(existing)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    all_autosomes = ",".join(f"chr{i}" for i in range(1, 23))
    manifest_file.write_text(
        json.dumps(
            {
                "status": "ok",
                "metrics": {
                    "chromosomes": all_autosomes,
                    "min_gp": 0.95,
                    "min_info": None,
                },
                "inputs": [asdict(FileRecord.describe(raw, "raw_input"))],
                "outputs": [asdict(FileRecord.describe(existing, "imputed_variants"))],
            }
        ),
        encoding="utf-8",
    )

    def fail_if_called(*_args: object, **_kwargs: object) -> CommandResult:
        raise AssertionError(
            "api.call.impute must not be called when imputed VCF exists"
        )

    monkeypatch.setattr(pgs_cmd, "run_auto_impute", fail_if_called)

    result = api.health.pgs(
        api.HealthPgsParams(
            input=raw,
            build="GRCh38",
            scoring_file=FIXTURES / "additive.txt",
            outdir=outdir,
        )
    )
    assert result.status == "ok"
    assert result.details["imputed_from_microarray"] is True
    assert result.details["imputed_vcf"] == str(existing)
    assert "pgs_imputed_microarray" in {w.code for w in result.warnings}
    assert result.metrics["variants_matched"] >= 1


def test_pgs_microarray_auto_invokes_imputer_when_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = tmp_path / "chip_auto.txt"
    raw.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs10\t1\t10\tAG\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    outdir.mkdir()
    called_with: list[api.CallImputeParams] = []

    def fake_impute(params: api.CallImputeParams, **_kwargs: object) -> CommandResult:
        called_with.append(params)
        assert params.outdir is not None
        params.outdir.mkdir(parents=True, exist_ok=True)
        vcf = _make_imputed_vcf(params.outdir / "imputed.vcf.gz", sample="chip_auto")
        res = CommandResult(command="call impute", status="ok")
        res.add_output(str(vcf), "imputed_variants")
        return res

    monkeypatch.setattr(pgs_cmd, "run_auto_impute", fake_impute)

    result = api.health.pgs(
        api.HealthPgsParams(
            input=raw,
            build="GRCh38",
            scoring_file=FIXTURES / "additive.txt",
            outdir=outdir,
        )
    )
    assert result.status == "ok"
    assert len(called_with) == 1
    assert called_with[0].raw_input == raw
    assert called_with[0].emit_raw is False
    assert result.details["imputed_from_microarray"] is True
    assert "pgs_imputed_microarray" in {w.code for w in result.warnings}


def test_pgs_microarray_rejects_grch37_build(tmp_path: Path) -> None:
    raw = tmp_path / "chip_37.txt"
    raw.write_text(
        "# rsid\tchromosome\tposition\tgenotype\nrs10\t1\t10\tAG\n",
        encoding="utf-8",
    )
    result = api.health.pgs(
        api.HealthPgsParams(
            input=raw,
            build="GRCh37",
            scoring_file=FIXTURES / "additive.txt",
            outdir=tmp_path / "out",
        ),
        check=False,
    )
    assert result.exit_code != 0
    assert result.error is not None
    assert "GRCh38" in result.error.message


def test_call_impute_params_emit_raw_and_merge_original_validation(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "sample.bam"
    bam.write_bytes(b"")
    vcf = tmp_path / "sample.vcf.gz"
    vcf.write_bytes(b"")
    raw = tmp_path / "chip.txt"
    raw.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8")

    with pytest.raises(
        UsageError, match="--merge-original requires --raw-input or --vcf-input"
    ):
        api.CallImputeParams(input=bam, merge_original=True)
    with pytest.raises(
        UsageError, match="--emit-raw/--no-emit-raw requires --raw-input"
    ):
        api.CallImputeParams(vcf_input=vcf, emit_raw=False)
    with pytest.raises(UsageError, match="--merge-original cannot be combined"):
        api.CallImputeParams(raw_input=raw, emit_raw=False, merge_original=True)


def test_export_imputed_microarray_merges_original_x_y_mt(tmp_path: Path) -> None:
    raw = tmp_path / "sample_grch38.txt"
    raw.write_text(
        "# This data file generated by 23andMe\n"
        "# Reference build: GRCh38\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs10\t1\t10\tAA\n"
        "rsX1\tX\t1000\tAG\n"
        "rsY1\tY\t2000\tC\n"
        "rsM1\tMT\t300\tT\n",
        encoding="utf-8",
    )
    vcf = _make_imputed_vcf(tmp_path / "imputed.vcf.gz", sample="sample_grch38")
    outdir = tmp_path / "out"
    outdir.mkdir()
    work = tmp_path / "work"
    work.mkdir()

    exported = export_imputed_microarray(
        raw_input=raw,
        imputed_vcf=vcf,
        outdir=outdir,
        work=work,
        source_build="GRCh38",
        vendor="23andMe",
        reflib=None,
        merge_original=True,
    )
    assert exported.merged_original is True
    assert exported.output_build == "GRCh38"
    assert exported.output_path.is_file()
    text = exported.output_path.read_text(encoding="utf-8")
    # Original X, Y, MT restored + imputed rs20 added, LowConf rs30 excluded, original rs10 kept (priority)
    assert "rsX1\tX\t1000\t" in text
    assert "rsY1\tY\t2000\t" in text
    assert "rsM1\tMT\t300\t" in text
    assert "rs20\t1\t20\tTT" in text
    assert "rs30\t1\t30" not in text
    assert "rs10\t1\t10\tAA" in text


def test_pgs_microarray_rejects_subset_chromosome_imputation_reuse(
    tmp_path: Path,
) -> None:
    import json
    from dataclasses import asdict

    from wgsextract_cli.commands.health.pgs import _manifest_matches_raw_imputation
    from wgsextract_cli.core.result_files import FileRecord
    from wgsextract_cli.core.results import manifest_path_for

    raw = tmp_path / "chip_subset.txt"
    raw.write_text(
        "# This data file generated by 23andMe\n"
        "# rsid\tchromosome\tposition\tgenotype\n"
        "rs10\t1\t10\tAA\n",
        encoding="utf-8",
    )
    existing = _make_imputed_vcf(
        tmp_path / "chip_subset_imputed.vcf.gz", sample="chip_subset"
    )
    manifest_file = manifest_path_for(existing)
    manifest_file.parent.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps(
            {
                "status": "ok",
                "metrics": {"chromosomes": "chr20", "min_gp": 0.95, "min_info": None},
                "inputs": [asdict(FileRecord.describe(raw, "raw_input"))],
                "outputs": [asdict(FileRecord.describe(existing, "imputed_variants"))],
            }
        ),
        encoding="utf-8",
    )
    assert _manifest_matches_raw_imputation(existing, raw) is False
