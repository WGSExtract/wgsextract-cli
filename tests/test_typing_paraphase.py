"""Paraphase boundary tests (#1285) with real indexed BAM/CRAM input."""

import csv
import json
import os
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import python_tool
from tests.fakes.pixi import FakePixi
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam
from tests.test_pharmcat import SNPS, _release, _vcf
from wgsextract_cli.api import HealthParalogsParams, health
from wgsextract_cli.core.results import CommandResult

pytestmark = [
    needs_tools("samtools"),
    pytest.mark.skipif(
        os.name == "nt", reason="No Paraphase Pixi environment on Windows"
    ),
]
SAMTOOLS = shutil.which("samtools")
BCFTOOLS = shutil.which("bcftools")
PHARMCAT_TOOLS = {tool: shutil.which(tool) for tool in ("bcftools", "bgzip", "tabix")}
# Selected fields of Paraphase 3.3.1's public GIAB HG002 Revio 48x trial.
HG002 = Path(__file__).with_name("fixtures") / "paraphase_hg002.json"
# Synthetic extensions to the recorded JSON shape, including v4's nested fields.
OUTSIDE_CASES = HG002.with_name("paraphase_outside_calls.json")

# Only the external caller is substituted. Use samtools to open the indexed
# alignment the wrapper actually supplied, and retain valid BAM/VCF outputs.
FAKE_ENGINE = """
import argparse, json, pathlib, shutil, subprocess

p = argparse.ArgumentParser()
p.add_argument("--version", action="version", version={version!r})
for flag in ("-b", "-r", "-o", "-p", "-t", "--genome", "-g", "--samtools", "--minimap2"):
    p.add_argument(flag)
a = p.parse_args()
samtools = a.samtools or {samtools!r}
subprocess.run(
    [samtools, "view", "-c", "-T", a.r, a.b, "chr1:1-300"], check=True,
)
out = pathlib.Path(a.o)
out.mkdir()
prefix = out / (a.p + ".paraphase")
reports = json.loads(pathlib.Path({fixture!r}).read_text())
if a.g:
    reports = {{gene: reports[gene] for gene in a.g.split(",")}}
pathlib.Path(str(prefix) + ".json").write_text(json.dumps(reports))
bam = pathlib.Path(str(prefix) + ".bam")
subprocess.run([samtools, "view", "-b", "-T", a.r, "-o", bam, a.b], check=True)
subprocess.run([samtools, "index", bam], check=True)
vcfs = out / (a.p + "_paraphase_vcfs")
vcfs.mkdir()
for gene in reports:
    header = "##fileformat=VCFv4.2\\n#CHROM\\tPOS\\tID\\tREF\\tALT\\tQUAL\\tFILTER\\tINFO\\n"
    if gene == "pms2":
        # Upstream expresses phase with one haploid sample column per haplotype.
        header = (
            '##fileformat=VCFv4.2\\n##contig=<ID=chr1,length=248956422>\\n'
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype per haplotype">\\n'
            '#CHROM\\tPOS\\tID\\tREF\\tALT\\tQUAL\\tFILTER\\tINFO\\tFORMAT'
            '\\tpms2_pms2hap1\\tpms2_pms2hap2\\tpms2_pms2clhap1\\n'
            'chr1\\t101\\t.\\tA\\tG\\t.\\tPASS\\t.\\tGT\\t0\\t1\\t0\\n'
            'chr1\\t102\\t.\\tA\\tC\\t.\\tPASS\\t.\\tGT\\t0\\t1\\t1\\n'
        )
    (vcfs / (a.p + "_" + gene + ".vcf")).write_text(header)
"""


@pytest.fixture
def paraphase_env(fake_pixi: FakePixi) -> Path:
    assert SAMTOOLS is not None
    (fake_pixi.host_bin / "samtools").symlink_to(SAMTOOLS)
    prefix = fake_pixi.env("paraphase", locked=("paraphase",))
    bindir = prefix / "bin"
    for tool in ("samtools", "minimap2"):
        (bindir / tool).symlink_to(SAMTOOLS)
    _paraphase_output(prefix, HG002)
    return prefix


def _paraphase_output(prefix: Path, fixture: Path) -> None:
    python_tool(
        prefix / "bin", "paraphase",
        FAKE_ENGINE.format(version="3.3.1", samtools=SAMTOOLS, fixture=str(fixture)),
    )  # fmt: skip


def _outside_case(prefix: Path, directory: Path, case: str) -> None:
    report = json.loads(OUTSIDE_CASES.read_text(encoding="utf-8"))[case]
    fixture = directory / "paraphase-input.json"
    fixture.write_text(json.dumps(report), encoding="utf-8")
    _paraphase_output(prefix, fixture)


def _alignment(
    folder: Path,
    platforms: tuple[str, ...],
    *,
    chr1_length: int = 248_956_422,
    decoy: bool = False,
    read_group: str | None = "rg0",
    chr1_md5: str | None = None,
) -> tuple[Path, Path]:
    # Only the tiny prefix of chr1 is read by this fixture. A sparse FASTA
    # lets its index declare the real assembly length without writing 249 MB.
    ref = folder / "reference with spaces.fa"
    with ref.open("wb") as stream:
        stream.write(b">chr1\n" + b"A" * 300)
        stream.truncate(6 + chr1_length)
    Path(f"{ref}.fai").write_text(
        f"chr1\t{chr1_length}\t6\t{chr1_length}\t{chr1_length}\n", encoding="utf-8"
    )
    header = ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{chr1_length}"]
    if chr1_md5:
        header[1] += f"\tM5:{chr1_md5}"
    if decoy:
        header.append("@SQ\tSN:MAP2K3_chr17_22578583_22605165\tLN:26582")
    for i, platform in enumerate(platforms):
        header.append(
            f"@RG\tID:rg{i}\tSM:example" + (f"\tPL:{platform}" if platform else "")
        )
    read = "read1\t0\tchr1\t101\t60\t50M\t*\t0\t0\t" + "A" * 50 + "\t" + "I" * 50
    if read_group is not None:
        read += f"\tRG:Z:{read_group}"
    bam = Path(sam_to_bam([*header, read], folder / "sample with spaces.bam"))
    return bam, ref


def _run(
    bam: Path,
    ref: Path,
    outdir: Path,
    *,
    genes: str = "SMN1,PMS2,STRC",
    executable: Path | None = None,
) -> CommandResult:
    return health.paralogs(
        HealthParalogsParams(
            input=bam, ref=ref, genes=genes, threads=1, outdir=outdir,
            pacbio_licensed_executable=executable,
        ),
        check=False,
    )  # fmt: skip


@pytest.mark.parametrize(("platform", "cram"), [("PACBIO", False), ("ONT", True)])
@needs_tools("bcftools")
def test_paraphase_preserves_gene_counts_null_strc_and_phased_alleles(
    paraphase_env: Path,
    tmp_path: Path,
    platform: str,
    cram: bool,
) -> None:
    """#1285: Null STRC CN is not a deletion, and VCFs retain phase by haplotype."""
    bam, ref = _alignment(tmp_path, (platform,), decoy=not cram)
    if cram:
        assert SAMTOOLS is not None
        src = bam
        bam = src.with_suffix(".cram")
        # A tiny CRAM with data embedded avoids hashing the chromosome fixture.
        subprocess.run(
            [SAMTOOLS, "view", "-C", "--output-fmt-option", "no_ref", "-o", bam, src],
            check=True,
        )
        subprocess.run([SAMTOOLS, "index", bam], check=True)
    result = _run(bam, ref, tmp_path / "output with spaces", genes="SMN1,PMS2,STRC,HBA")
    assert result.status == "ok", result.error
    artifacts = {f.role: Path(f.path) for f in result.outputs}
    calls = json.loads(artifacts["paraphase_calls_json"].read_text(encoding="utf-8"))
    schema = files("wgsextract_cli").joinpath(
        "assets/schemas/wgsextract.paraphase.1.schema.json"
    )
    Draft202012Validator(json.loads(schema.read_text(encoding="utf-8"))).validate(calls)
    by_gene = {c["gene"]: c for c in calls["loci"]}
    assert by_gene["smn1"]["call_status"] == "called"
    assert by_gene["smn1"]["gene_fields"] == {
        "smn1_cn": 2,
        "smn2_cn": 2,
        "smn_del78_cn": 0,
    }
    assert by_gene["pms2"]["total_cn"] == 4
    assert by_gene["pms2"]["gene_fields"]["gene_cn"] == 2
    assert by_gene["pms2"]["gene_copy_numbers"] == {"PMS2": 2}
    assert by_gene["strc"]["total_cn"] is None
    assert by_gene["strc"]["call_status"] == "no_call"
    assert by_gene["hba"]["gene_fields"] == {"genotype": "aa/aa", "sv_called": {}}
    with artifacts["paraphase_calls_tsv"].open(encoding="utf-8", newline="") as stream:
        rows = {r["gene"]: r for r in csv.DictReader(stream, delimiter="\t")}
    assert rows["strc"]["total_cn"] == ""
    assert rows["strc"]["call_status"] == "no_call"
    assert json.loads(rows["smn1"]["gene_fields"])["smn2_cn"] == 2
    assert (
        json.loads(artifacts["paraphase_raw_json"].read_text(encoding="utf-8"))["smn1"][
            "smn1_cn"
        ]
        == 2
    )
    assert artifacts["paraphase_bam_index"].is_file()
    vcfs = {
        Path(f.path).name.rsplit(".", 2)[-2]: Path(f.path)
        for f in result.outputs
        if f.role == "paraphase_vcf"
    }
    assert sorted(vcfs) == ["hba", "pms2", "smn1", "strc"]
    assert BCFTOOLS is not None
    observed = subprocess.check_output(
        [BCFTOOLS, "query", "-f", r"%POS[\t%SAMPLE=%GT]\n", vcfs["pms2"]],
        text=True,
        encoding="utf-8",
    )
    assert observed.splitlines() == [
        "101\tpms2_pms2hap1=0\tpms2_pms2hap2=1\tpms2_pms2clhap1=0",
        "102\tpms2_pms2hap1=0\tpms2_pms2hap2=1\tpms2_pms2clhap1=1",
    ]
    assert result.manifest is not None
    manifest = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    experimental = platform == "ONT"
    assert calls["platform"] == platform.lower()
    assert by_gene["smn1"]["experimental"] is experimental
    assert manifest["metrics"]["paraphase_experimental"] is experimental
    assert manifest["metrics"]["paraphase_engine_version"] == "3.3.1"
    assert manifest["metrics"]["paraphase_engine_license"] == "BSD-3-Clause-Clear"
    warning_codes = {warning["code"] for warning in manifest["warnings"]}
    assert ("paraphase_ont_experimental" in warning_codes) == experimental


@needs_htslib
def test_1883_paraphase_outside_call_reaches_pharmcat(
    paraphase_env: Path, fake_pixi: FakePixi, tmp_path: Path
) -> None:
    _outside_case(paraphase_env, tmp_path, "resolved")
    bam, ref = _alignment(tmp_path, ("PACBIO",))
    result = _run(bam, ref, tmp_path / "out", genes="CYP2D6,RCCX")
    assert result.status == "ok", result.error
    artifacts = {f.role: Path(f.path) for f in result.outputs}
    outside = artifacts["pharmcat_outside_call"]
    assert outside.name == f"{bam.stem}.cyp2d6.outside.tsv"
    expected = "CYP2D6\t*1x≥3/*4\n".encode()
    outside_rows = outside.read_bytes().splitlines(keepends=True)
    assert [row for row in outside_rows if not row.startswith(b"#")] == [expected]

    calls = json.loads(artifacts["paraphase_calls_json"].read_text(encoding="utf-8"))
    schema = files("wgsextract_cli").joinpath(
        "assets/schemas/wgsextract.paraphase.1.schema.json"
    )
    Draft202012Validator(json.loads(schema.read_text(encoding="utf-8"))).validate(calls)
    rccx = next(call for call in calls["loci"] if call["gene"] == "rccx")
    assert rccx["gene_copy_numbers"] == {"CYP21A2": 1, "CYP21A1P": 1}
    assert rccx["structural_events"] == [
        {"kind": "deletion_haplotype", "haplotype": "rccx_hap1"},
        {"kind": "fusion_deletion", "annotation": "deletion_P31L,G111Vfs", "allele": 1},
    ]
    with artifacts["paraphase_calls_tsv"].open(encoding="utf-8", newline="") as stream:
        rows = {r["gene"]: r for r in csv.DictReader(stream, delimiter="\t")}
    assert json.loads(rows["rccx"]["gene_fields"]) == rccx["gene_fields"]
    assert rccx["gene_fields"]["deletion_hap"] == ["rccx_hap1"]

    for tool, path in PHARMCAT_TOOLS.items():
        assert path is not None
        (fake_pixi.host_bin / tool).symlink_to(path)
    fake_pixi.env("pharmcat")
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "sample.vcf.gz", SNPS)
    pgx = tmp_path / "pgx"
    run_wgsextract(
        "health", "pgx", "--vcf-input", vcf, "--pharmcat-dir", str(release),
        "--outdir", str(pgx), "--outside-call", str(outside),
    )  # fmt: skip
    assert (pgx / "sample.outside.tsv").read_bytes() == expected
    genes = json.loads((pgx / "sample.phenotype.json").read_text(encoding="utf-8"))[
        "geneReports"
    ]
    assert "CYP2D6" in genes


@pytest.mark.parametrize(
    ("case", "platform"),
    [
        ("recorded", "PACBIO"),
        ("ambiguous", "PACBIO"),
        ("contradictory", "PACBIO"),
        ("family_cn_too_low", "PACBIO"),
        ("gene_cn_exceeds_family_cn", "PACBIO"),
        ("resolved", "ONT"),
    ],
)
def test_1883_paraphase_unusable_outside_call_is_omitted(
    paraphase_env: Path, tmp_path: Path, case: str, platform: str
) -> None:
    bam, ref = _alignment(tmp_path, (platform,))
    out = tmp_path / "out"
    if case == "ambiguous":
        _outside_case(paraphase_env, tmp_path, "resolved")
        previous = _run(bam, ref, out, genes="CYP2D6,RCCX")
        stale = next(f for f in previous.outputs if f.role == "pharmcat_outside_call")
        assert Path(stale.path).is_file()
    if case != "recorded":
        _outside_case(paraphase_env, tmp_path, case)
    genes = "CYP2D6,RCCX,SMN1" if case == "ambiguous" else "CYP2D6,RCCX"
    result = _run(bam, ref, out, genes=genes)
    assert result.status == "ok", result.error
    assert not list(out.glob("*.cyp2d6.outside.tsv"))
    assert not any(f.role == "pharmcat_outside_call" for f in result.outputs)
    warnings = {warning.code for warning in result.warnings}
    assert "paraphase_cyp2d6_outside_call_omitted" in warnings
    summary = next(f for f in result.outputs if f.role == "paraphase_calls_json")
    calls = json.loads(Path(summary.path).read_text(encoding="utf-8"))["loci"]
    cyp2d6 = next(call for call in calls if call["gene"] == "CYP2D6")
    rccx = next(call for call in calls if call["gene"] == "rccx")
    if platform == "ONT":
        assert cyp2d6["experimental"]
        assert "paraphase_ont_experimental" in warnings
    elif case == "recorded":
        assert rccx["gene_copy_numbers"] == {"CYP21A2": 2, "CYP21A1P": 2}
        assert not rccx.get("structural_events")
    elif case == "ambiguous":
        assert rccx["gene_copy_numbers"] == {"CYP21A2": 0, "CYP21A1P": None, "TNXB": 2}
        assert not rccx.get("structural_events")
        smn1 = next(call for call in calls if call["gene"] == "smn1")
        assert smn1["call_status"] == "called"
        assert smn1["gene_copy_numbers"] == {"SMN1": 2, "SMN2": 2}
    elif case == "contradictory":
        assert "gene_copy_numbers" not in rccx
        # A file at the requested path may belong to a PharmCAT run instead.
        outside = out / f"{bam.stem}.cyp2d6.outside.tsv"
        other = b"HLA-B\t\t*57:01 positive\n"
        outside.write_bytes(other)
        assert _run(bam, ref, out, genes="RCCX").status == "ok"
        _outside_case(paraphase_env, tmp_path, "resolved")
        rerun = _run(bam, ref, out, genes="CYP2D6")
        assert rerun.status == "ok", rerun.error
        assert not any(f.role == "pharmcat_outside_call" for f in rerun.outputs)
        assert outside.read_bytes() == other


@pytest.mark.parametrize("platforms", [("ONT",), ("PACBIO", "ONT"), ("PACBIO", ""), ()])
def test_pacbio_licensed_engine_is_not_even_probed_for_unqualified_read_groups(
    tmp_path: Path,
    platforms: tuple[str, ...],
) -> None:
    """#1285: the SLA is not for ONT, mixed input or a missing @RG PL."""
    bam, ref = _alignment(tmp_path, platforms)
    executed = tmp_path / "executed"
    executable = python_tool(
        tmp_path,
        "licensed",
        f"from pathlib import Path\nPath({str(executed)!r}).touch()\n",
    )
    result = _run(bam, ref, tmp_path / "out", executable=executable)
    assert result.exit_code == 2
    assert result.error is not None
    assert "PacBio Software License Agreement" in result.error.message
    assert "PL:PACBIO" in result.error.message
    assert not executed.exists()


def test_opt_in_records_licensed_engine_version(tmp_path: Path) -> None:
    """#1285: legitimate PacBio input can select the separate licensed engine."""
    bam, ref = _alignment(tmp_path, ("PACBIO", "PACBIO"))
    executable = python_tool(
        tmp_path, "licensed",
        FAKE_ENGINE.format(version="paraphase 4.1.0", samtools=SAMTOOLS, fixture=str(HG002)),
    )  # fmt: skip
    result = _run(bam, ref, tmp_path / "out", executable=executable)
    assert result.status == "ok", result.error
    assert result.metrics["paraphase_engine_version"] == "4.1.0"
    assert (
        result.metrics["paraphase_engine_license"]
        == "PacBio Software License Agreement"
    )


@pytest.mark.parametrize("read_group", [None, "not-declared"])
def test_pacbio_header_is_not_enough_when_read_group_is_unverified(
    tmp_path: Path,
    read_group: str | None,
) -> None:
    """#1285: a PacBio-only header does not make an unassigned read PacBio."""
    bam, ref = _alignment(tmp_path, ("PACBIO",), read_group=read_group)
    executed = tmp_path / "executed"
    executable = python_tool(
        tmp_path,
        "licensed",
        f"from pathlib import Path\nPath({str(executed)!r}).touch()\n",
    )
    result = _run(bam, ref, tmp_path / "out", executable=executable)
    assert result.exit_code == 2
    assert result.error is not None
    assert "lack a declared PL:PACBIO read group" in result.error.message
    assert not executed.exists()


def test_paraphase_refuses_same_length_reference_with_different_md5(
    paraphase_env: Path, tmp_path: Path
) -> None:
    """#1285: matching contig lengths alone do not ensure the bases match."""
    bam, ref = _alignment(tmp_path, ("PACBIO",), chr1_md5="a" * 32)
    ref.with_suffix(".dict").write_text(
        "@SQ\tSN:chr1\tLN:248956422\tM5:" + "b" * 32 + "\n", encoding="utf-8"
    )
    result = _run(bam, ref, tmp_path / "out")
    assert result.status == "failed"
    assert result.error is not None
    assert "chr1: sequence MD5 differs" in result.error.message


def test_missing_paraphase_environment_does_not_install(
    fake_pixi: FakePixi, tmp_path: Path
) -> None:
    """#1285: no implicit package install, or fallback to another Paraphase."""
    assert SAMTOOLS is not None
    (fake_pixi.host_bin / "samtools").symlink_to(SAMTOOLS)
    fake_pixi.env("paraphase", locked=("paraphase",), installed=False)
    bam, ref = _alignment(tmp_path, ("PACBIO",))
    result = _run(bam, ref, tmp_path / "out")
    assert result.exit_code == 3
    assert result.error is not None
    assert "pixi install --locked -e paraphase" in result.error.message
    assert not fake_pixi.installed("paraphase")


def test_paraphase_version_error_identifies_broken_executable(
    paraphase_env: Path, tmp_path: Path
) -> None:
    """A broken opt-in environment reports the executable's version error."""
    bam, ref = _alignment(tmp_path, ("PACBIO",))
    executable = python_tool(
        paraphase_env / "bin",
        "paraphase",
        "import sys\nsys.exit('Paraphase could not load a required library')\n",
    )
    result = _run(bam, ref, tmp_path / "out")
    assert result.status == "failed"
    assert result.error is not None
    assert str(executable) in result.error.message
    assert "--version exit 1" in result.error.message
    assert "required library" in result.error.message


def test_chm13_rejects_locus_not_in_pinned_catalog(
    paraphase_env: Path, tmp_path: Path
) -> None:
    """#1285: PMS2 isn't available on CHM13 in Paraphase 3.3.1."""
    bam, ref = _alignment(tmp_path, ("PACBIO",), chr1_length=248_387_328)
    result = _run(bam, ref, tmp_path / "out", genes="SMN1,PMS2")
    assert result.exit_code == 2
    assert result.error is not None
    assert "chm13" in result.error.message and "PMS2" in result.error.message
