"""`health acmg` (issue 629: opt-in, research-only ACMG classes from fastVEP) with
the real fastVEP and bcftools on a one-gene genome (tests/fixtures/vep_rs).
The input is `annotate vep --engine vep-rs` output for that gene
(tests/fixtures/acmg/in_vep.vcf), and the databases are built by
`fastvep sa-build` from tiny source files in tests/fixtures/acmg. Skipped
without fastVEP (`pixi install -e fastvep`), except the opt-in refusal."""

import gc
import gzip
import json
import os
import shutil
import stat
import warnings
from concurrent.futures import ThreadPoolExecutor
from io import IOBase
from pathlib import Path

import pytest

from tests.acmg_test_helpers import fastvep_bin_dir, put_fastvep_on_path
from tests.fake_tool_launchers import python_tool
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import bgzip_index, needs_htslib, needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes, fast_bgzip_index_text
from wgsextract_cli import api
from wgsextract_cli.api.health import HealthAcmgParams
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

FIXTURES = Path(__file__).parent / "fixtures" / "acmg"
GENE = Path(__file__).parent / "fixtures" / "vep_rs"
needs_fastvep = needs_tools("fastvep")
pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

# Source file and fastVEP source name of each of the eight databases.
SOURCES = {
    "clinvar": "clinvar.vcf",
    "clinvar_protein": "variant_summary.txt",
    "gnomad": "gnomad.vcf",
    "gnomad_genes": "constraint.tsv",
    "omim": "clingen.tsv",
    "revel": "revel.csv",
    "spliceai": "spliceai.vcf",
    "phylop": "phylop.wigFix",
}


_BASE_SA: Path | None = None
_BASE_INPUTS: Path | None = None


@pytest.fixture(autouse=True)
def _fastvep_on_path(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not request.node.name.startswith(
        "test_1215_acmg_index_failure_does_not_publish_vcf"
    ):
        install_fast_htslib_queries(monkeypatch)
    if request.node.name == "test_issue_629_packaged_fastvep_classifies_through_cli":
        return
    put_fastvep_on_path(monkeypatch)


def _direct_fastvep() -> str:
    bin_dir = fastvep_bin_dir()
    if bin_dir:
        found = shutil.which("fastvep", path=bin_dir)
        if found:
            return found
    return get_tool_path("fastvep") or "fastvep"


def _build_source(
    fastvep: str,
    sa: Path,
    source: str,
    src: Path,
    assembly: str = "GRCh38",
) -> None:
    run_command(
        [fastvep, "sa-build", "--source", source, "-i", str(src),
         "-o", str(sa / source), "--assembly", assembly, "--no-progress"],
        capture_output=True,
    )  # fmt: skip


def _build_all_sources(fastvep: str, sa: Path) -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(_build_source, fastvep, sa, source, FIXTURES / name)
            for source, name in SOURCES.items()
        ]
        for future in futures:
            future.result()


@pytest.fixture(scope="module", autouse=True)
def _module_acmg_templates(tmp_path_factory: pytest.TempPathFactory):
    global _BASE_SA, _BASE_INPUTS
    base = tmp_path_factory.mktemp("acmg-base")
    inputs_dir = base / "inputs"
    inputs_dir.mkdir()
    for name in ("genome.fa", "genes.gff3"):
        shutil.copy(GENE / name, inputs_dir / name)
    fast_bgzip_index_text(
        inputs_dir / "in_vep.vcf.gz",
        (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8"),
    )
    _BASE_INPUTS = inputs_dir

    if get_tool_path("fastvep"):
        fastvep = _direct_fastvep()
        if os.environ.get("PYTEST_XDIST_WORKER"):
            shared_root = tmp_path_factory.getbasetemp().parent / "_acmg_vcf_base_sa"
            marker = shared_root / ".complete"
            if not marker.is_file():
                with build_lock(str(shared_root) + ".lock"):
                    if not marker.is_file():
                        staging = shared_root.with_name(shared_root.name + ".staging")
                        shutil.rmtree(staging, ignore_errors=True)
                        shutil.rmtree(shared_root, ignore_errors=True)
                        (staging / "sa").mkdir(parents=True)
                        try:
                            _build_all_sources(fastvep, staging / "sa")
                            (staging / ".complete").touch()
                            staging.rename(shared_root)
                        except BaseException:
                            shutil.rmtree(staging, ignore_errors=True)
                            raise
            _BASE_SA = shared_root / "sa"
        else:
            sa = base / "sa"
            sa.mkdir()
            _build_all_sources(fastvep, sa)
            _BASE_SA = sa
    try:
        yield
    finally:
        _BASE_SA = None
        _BASE_INPUTS = None


def _sa_dir(
    tmp_path: Path,
    skip: str | tuple[str, ...] = (),
    gnomad_contig: str = "1",
    assembly: str = "GRCh38",
    repeatmasker: bool = False,
) -> Path:
    sa = tmp_path / "sa"
    skips = (skip,) if isinstance(skip, str) else skip
    fastvep = get_tool_path("fastvep") or "fastvep"
    if _BASE_SA is not None and assembly == "GRCh38":
        shutil.copytree(_BASE_SA, sa)
        for skipped in skips:
            for existing in sa.glob(f"{skipped}.*"):
                existing.unlink()
        if gnomad_contig != "1" and "gnomad" not in skips:
            for existing in sa.glob("gnomad.*"):
                existing.unlink()
            src = tmp_path / SOURCES["gnomad"]
            text = (FIXTURES / SOURCES["gnomad"]).read_text(encoding="utf-8")
            src.write_text(
                text.replace("\n1\t", f"\n{gnomad_contig}\t"), encoding="utf-8"
            )
            _build_source(fastvep, sa, "gnomad", src, assembly)
        if repeatmasker:
            bed = tmp_path / "repeats.bed"
            bed.write_text("1\t1100\t1200\tAluY\n", encoding="utf-8")
            run_command(
                [fastvep, "sa-build", "--source", "custom_bed", "--name", "repeatmasker",
                 "-i", str(bed), "-o", str(sa / "repeatmasker"), "--no-progress"],
                capture_output=True,
            )  # fmt: skip
        return sa

    sa.mkdir()
    if repeatmasker:
        bed = tmp_path / "repeats.bed"
        bed.write_text("1\t1100\t1200\tAluY\n", encoding="utf-8")
        run_command(
            [fastvep, "sa-build", "--source", "custom_bed", "--name", "repeatmasker",
             "-i", str(bed), "-o", str(sa / "repeatmasker"), "--no-progress"],
            capture_output=True,
        )  # fmt: skip
    for source, name in SOURCES.items():
        if source in skips:
            continue
        src = FIXTURES / name
        if source == "gnomad" and gnomad_contig != "1":
            src = tmp_path / name
            text = (FIXTURES / name).read_text(encoding="utf-8")
            src.write_text(
                text.replace("\n1\t", f"\n{gnomad_contig}\t"), encoding="utf-8"
            )
        _build_source(fastvep, sa, source, src, assembly)
    return sa


def _inputs(tmp_path: Path, vcf_text: str | None = None) -> dict[str, Path]:
    if vcf_text is None and _BASE_INPUTS is not None:
        for name in ("genome.fa", "genes.gff3", "in_vep.vcf.gz", "in_vep.vcf.gz.tbi"):
            shutil.copyfile(_BASE_INPUTS / name, tmp_path / name)
        return {
            "input": tmp_path / "in_vep.vcf.gz",
            "ref": tmp_path / "genome.fa",
            "gff3": tmp_path / "genes.gff3",
        }
    for name in ("genome.fa", "genes.gff3"):
        shutil.copy(GENE / name, tmp_path / name)
    return {
        "input": Path(
            fast_bgzip_index_text(
                tmp_path / "in_vep.vcf.gz",
                vcf_text or (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8"),
            )
        ),
        "ref": tmp_path / "genome.fa",
        "gff3": tmp_path / "genes.gff3",
    }


def _params(
    tmp_path: Path, sa: Path, site_data: str = "auto", out: str = "out", **inputs: Path
) -> HealthAcmgParams:
    return HealthAcmgParams(
        research_acmg=True,
        sa_dir=sa,
        outdir=tmp_path / out,
        site_data=site_data,
        **inputs,
    )


def _acmg(vcf: Path) -> dict[int, dict[str, str]]:
    """Each record's ACMG_* INFO values, by position."""
    out = {}
    with gzip.open(vcf, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith("#"):
                continue
            cols = line.rstrip("\n").split("\t")
            info = dict(kv.partition("=")[::2] for kv in cols[7].split(";"))
            out[int(cols[1])] = {k: v for k, v in info.items() if k.startswith("ACMG")}
    return out


@needs_fastvep
def test_acmg_classes_go_into_the_vep_rs_vcf_with_the_disclaimer(tmp_path):
    inputs = _inputs(tmp_path)
    vcf = tmp_path / "out" / "acmg_annotated.vcf.gz"
    vcf.parent.mkdir()
    shutil.copy2(inputs["input"], vcf)
    vcf.chmod(0o600)
    old_index = vcf.with_suffix(".csi")
    run_command(["tabix", "-C", "-p", "vcf", str(vcf)])
    Path(f"{vcf}.csi").rename(old_index)

    result = api.health.acmg(_params(tmp_path, _sa_dir(tmp_path), **inputs))

    # #1215: the old alternate index must not shadow the new VCF's index.
    assert not old_index.exists()
    if os.name != "nt":
        assert stat.S_IMODE(Path(f"{vcf}.tbi").stat().st_mode) & 0o077 == 0
    indexed_records = run_command(
        [
            "bcftools",
            "query",
            "-r",
            "1:1017-1017",
            "-f",
            "%INFO/ACMG_CLASS\n",
            str(vcf),
        ],
        capture_output=True,
    )
    assert indexed_records.stdout.strip() == "LP"
    acmg = _acmg(vcf)
    # TINY1 Gln3Ter in a constrained, ClinGen-definitive gene, absent from gnomAD.
    assert acmg[1017]["ACMG_CLASS"] == "LP"
    assert {"PVS1", "PM2_Supporting"} <= set(acmg[1017]["ACMG_CRITERIA"].split("&"))
    assert acmg[1017]["ACMG_TRANSCRIPT"] == "ENST00000000001"
    # gnomAD AF 0.3: stand-alone benign.
    assert acmg[1150] == {
        "ACMG_CLASS": "B",
        "ACMG_CRITERIA": "BA1",
        "ACMG_TRANSCRIPT": "ENST00000000001",
    }
    # One value per ALT of a multi-allelic record.
    assert len(acmg[2500]["ACMG_CLASS"].split(",")) == 2
    with gzip.open(vcf, "rt", encoding="utf-8") as f:
        text = f.read()
    assert "Research use only; not a diagnosis" in text
    assert "CSQ=T|stop_gained" in text  # vep-rs's consequences stay

    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["disclaimer"].startswith("Research use only; not a diagnosis")
    assert summary["classes"]["LP"] >= 1 and summary["classes"]["B"] == 1
    assert summary["transcript_choice"].get("other_transcript", 0) == 0
    assert summary["sources_not_used"] == ["repeatmasker"]
    assert "BP3" in summary["criteria_not_evaluated"]
    assert summary["gnomad_region_flags_not_evaluated"] == {
        "lcr": ["1"],
        "segdup": ["1"],
    }
    assert (
        result.details["gnomad_region_flags_not_evaluated"]
        == summary["gnomad_region_flags_not_evaluated"]
    )
    assert 'GnomadRegionFlagsNotEvaluated="lcr:1;segdup:1"' in text
    assert "ACMG_GNOMAD_REGION=" not in text
    assert {"acmg_bp3_not_evaluated", "acmg_gnomad_region_flags_not_evaluated"} <= {
        w.code for w in result.warnings
    }
    assert {o.role for o in result.outputs} >= {"annotated_vcf", "acmg_summary"}
    assert "acmg_research_only" in {w.code for w in result.warnings}
    assert result.metrics["acmg_b"] == 1


@needs_fastvep
def test_1630_lowercase_alleles_keep_multiallelic_acmg_classes(tmp_path):
    text = (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8")
    # The VEP fixture has no ALLELE_NUM, so transcript selection uses CSQ allele text.
    edited = text.replace("\tA\tC,G\t", "\ta\tc,g\t")
    inputs = _inputs(tmp_path, edited)
    sa = _sa_dir(tmp_path)

    result = api.health.acmg(_params(tmp_path, sa, **inputs))

    (output,) = (o for o in result.outputs if o.role == "annotated_vcf")
    classes = _acmg(Path(output.path))[2500]
    assert all(c != "." for c in classes["ACMG_CLASS"].split(","))
    assert classes["ACMG_TRANSCRIPT"] == "ENST00000000001,ENST00000000001"
    (summary,) = (o for o in result.outputs if o.role == "acmg_summary")
    choices = json.loads(Path(summary.path).read_text(encoding="utf-8"))[
        "transcript_choice"
    ]
    assert choices.get("other_transcript", 0) == 0


@needs_fastvep
@pytest.mark.parametrize("previous_output", [False, True])
def test_1215_acmg_index_failure_does_not_publish_vcf(
    tmp_path, monkeypatch, previous_output
):
    inputs = _inputs(tmp_path)
    params = _params(tmp_path, _sa_dir(tmp_path), **inputs)
    vcf = tmp_path / "out" / "acmg_annotated.vcf.gz"
    index = Path(f"{vcf}.tbi")
    if previous_output:
        vcf.parent.mkdir()
        shutil.copy2(inputs["input"], vcf)
        shutil.copy2(Path(f"{inputs['input']}.tbi"), index)
        previous = (vcf.read_bytes(), index.read_bytes())

    tabix = get_tool_path("tabix")
    assert tabix is not None
    real_tabix = _tool_command_parts(tabix)
    fake = python_tool(
        tmp_path / "bin",
        "tabix",
        f"""import subprocess
import sys
if "-p" in sys.argv[1:]:
    sys.exit("simulated indexing failure")
sys.exit(subprocess.call([*{real_tabix!r}, *sys.argv[1:]]))
""",
    )
    with monkeypatch.context() as env:
        env.setenv("PATH", str(fake.parent), prepend=os.pathsep)
        clear_tool_caches()
        try:
            result = api.health.acmg(params, check=False)
        finally:
            clear_tool_caches()

    assert result.exit_code == 1
    assert result.error is not None
    assert "simulated indexing failure" in result.error.message
    if previous_output:
        assert (vcf.read_bytes(), index.read_bytes()) == previous
    else:
        assert not vcf.exists()
        assert not index.exists()
    assert not Path(f"{vcf}.csi").exists()


@needs_fastvep
def test_acmg_falls_back_to_fastveps_transcript_and_counts_it(tmp_path):
    # vep-rs picked a transcript fastVEP's GFF3 doesn't have.
    text = (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8")
    edited = text.replace(
        "|Transcript|ENST00000000001|", "|Transcript|ENST00000000099|"
    )
    inputs = _inputs(tmp_path, edited)

    api.health.acmg(_params(tmp_path, _sa_dir(tmp_path), **inputs))

    acmg = _acmg(tmp_path / "out" / "acmg_annotated.vcf.gz")
    assert acmg[1017]["ACMG_TRANSCRIPT"] == "ENST00000000001"
    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["transcript_choice"]["other_transcript"] >= 3


@needs_fastvep
def test_issue_629_packaged_fastvep_classifies_through_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _inputs(tmp_path)
    sa = _sa_dir(tmp_path)
    outdir = tmp_path / "cli-out"
    main(
        ["health", "acmg", "--vcf-input", str(inputs["input"]),
         "--research-acmg", "--ref", str(inputs["ref"]),
         "--gff3", str(inputs["gff3"]), "--sa-dir", str(sa),
         "--outdir", str(outdir), "--threads", "2", "--json"]
    )  # fmt: skip
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["exit_code"] == 0
    assert "acmg_research_only" in {warning["code"] for warning in manifest["warnings"]}
    annotated = outdir / "acmg_annotated.vcf.gz"
    assert _acmg(annotated)[1017]["ACMG_CLASS"] == "LP"
    assert _acmg(annotated)[1150]["ACMG_CLASS"] == "B"
    assert Path(str(annotated) + ".tbi").is_file()


def test_acmg_refuses_without_the_research_opt_in(tmp_path, capsys):
    inputs = _inputs(tmp_path)
    with pytest.raises(SystemExit) as exited:
        main(
            ["health", "acmg", "--vcf-input", str(inputs["input"]),
             "--sa-dir", str(tmp_path), "--outdir", str(tmp_path / "out"), "--json"]
        )  # fmt: skip
    assert exited.value.code == 2
    result = json.loads(capsys.readouterr().out)
    assert "--research-acmg" in result["error"]["message"]
    assert not (tmp_path / "out").exists()


@needs_fastvep
@pytest.mark.parametrize(
    ("sa_args", "named"),
    [
        ({"skip": "revel"}, "REVEL"),
        ({"gnomad_contig": "2"}, "gnomAD"),
    ],
)
def test_acmg_refuses_databases_missing_a_source(tmp_path, sa_args, named):
    sa = _sa_dir(tmp_path, **sa_args)
    params = _params(tmp_path, sa, site_data="library", **_inputs(tmp_path))
    result = api.health.acmg(params, check=False)
    assert result.exit_code == 1
    assert result.error is not None and named in result.error.message
    assert not (tmp_path / "out" / "acmg_annotated.vcf.gz").exists()


@needs_fastvep
def test_acmg_refuses_a_vcf_without_vep_annotation(tmp_path):
    plain = (
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t1017\t.\tC\tT\t50\tPASS\t.\n"
    )
    params = _params(tmp_path, tmp_path, **_inputs(tmp_path, plain))
    result = api.health.acmg(params, check=False)
    assert result.error is not None and "annotate vep" in result.error.message


@needs_fastvep
def test_acmg_reports_fastveps_own_error_when_it_cannot_start(tmp_path):
    # Review of #629: a GFF3 fastVEP can't read was reported as "no ACMG column".
    inputs = _inputs(tmp_path)
    inputs["gff3"].write_text("##gff-version 3\nthis is not gff\n", encoding="utf-8")
    params = _params(tmp_path, _sa_dir(tmp_path), **inputs)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        result = api.health.acmg(params, check=False)
        gc.collect()
    # #1473: stopping before setup completes must still close both stderr pipes.
    # #1517: collection can also finalize sockets left by other tests in this worker.
    assert not [
        w.message
        for w in caught
        if issubclass(w.category, ResourceWarning) and isinstance(w.source, IOBase)
    ]
    assert result.error is not None
    assert "fastVEP failed before reading the input" in result.error.message


def test_api_acmg_refuses_without_the_opt_in_before_making_the_outdir(tmp_path):
    # Review of #988: the API made the output folder before refusing.
    params = HealthAcmgParams(
        input=tmp_path / "in.vcf.gz", sa_dir=tmp_path, outdir=tmp_path / "out"
    )
    result = api.health.acmg(params, check=False)
    assert result.exit_code == 2
    assert result.error is not None and "--research-acmg" in result.error.message
    assert not (tmp_path / "out").exists()


def test_acmg_declares_the_gff3_folder_fastvep_writes_its_cache_in(tmp_path):
    # Review of #988: two server jobs could write the same transcript cache.
    given = HealthAcmgParams(gff3=tmp_path / "given" / "genes.gff3")
    assert tmp_path / "given" in set(given.write_folders())
    settings["acmg_gff3"] = str(tmp_path / "configured" / "genes.gff3")
    assert tmp_path / "configured" in set(HealthAcmgParams().write_folders())


@needs_fastvep
def test_acmg_refuses_a_chromosome_the_gnomad_database_lacks(tmp_path):
    # Review of #988: fastVEP's warning covers only autosomes and X, so a chrY
    # record was classified without gnomAD.
    text = (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8")
    text = text.replace(
        "##contig=<ID=1,length=248956422>\n",
        "##contig=<ID=1,length=248956422>\n##contig=<ID=Y,length=57227415>\n",
    )
    text += "Y\t2781480\t.\tC\tT\t50\tPASS\t.\tGT\t0/1\n"
    sa = _sa_dir(tmp_path)
    params = _params(tmp_path, sa, site_data="library", **_inputs(tmp_path, text))
    result = api.health.acmg(params, check=False)
    assert result.exit_code == 1
    assert result.error is not None
    assert "gnomAD database holds nothing of Y" in result.error.message
    assert not (tmp_path / "out" / "acmg_annotated.vcf.gz").exists()


@needs_fastvep
def test_acmg_leaves_chrm_unclassified_when_gnomad_lacks_it(tmp_path):
    # Code review of the #988 fix: refusing every contig gnomAD lacks refused
    # whole-genome VCFs for their chrM, alt and decoy records.
    text = (FIXTURES / "in_vep.vcf").read_text(encoding="utf-8")
    text = text.replace(
        "##contig=<ID=1,length=248956422>\n",
        "##contig=<ID=1,length=248956422>\n##contig=<ID=MT,length=16569>\n",
    )
    text += "MT\t7000\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n"
    sa = _sa_dir(tmp_path)

    result = api.health.acmg(_params(tmp_path, sa, **_inputs(tmp_path, text)))

    acmg = _acmg(tmp_path / "out" / "acmg_annotated.vcf.gz")
    assert acmg[7000] == {}
    assert acmg[1150]["ACMG_CLASS"] == "B"
    assert "acmg_contigs_not_classified" in {w.code for w in result.warnings}
    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["contigs_not_classified"] == ["MT"]


@needs_fastvep
def test_acmg_refuses_databases_of_another_assembly(tmp_path):
    # Review of #988: a whole GRCh37 set passed, as fastVEP only warns when
    # the databases disagree with each other.
    sa = _sa_dir(tmp_path, assembly="GRCh37")
    result = api.health.acmg(_params(tmp_path, sa, **_inputs(tmp_path)), check=False)
    assert result.exit_code == 1
    assert result.error is not None
    assert "gnomad.osa2 is built for GRCh37" in result.error.message
    assert not (tmp_path / "out" / "acmg_annotated.vcf.gz").exists()


@needs_fastvep
@pytest.mark.parametrize("explicit_outdir", [True, False])
def test_acmg_refuses_to_overwrite_an_input_named_like_its_output(
    tmp_path, explicit_outdir
):
    # Review of #988: the classified VCF replaced an input of the same name.
    inputs = _inputs(tmp_path)
    # Force a real collision, including the default for inputs already in WGSEv6/.
    destination = tmp_path if explicit_outdir else tmp_path / "WGSEv6"
    destination.mkdir(exist_ok=True)
    named = destination / "acmg_annotated.vcf.gz"
    inputs["input"].rename(named)
    Path(f"{inputs['input']}.tbi").rename(f"{named}.tbi")
    before = named.read_bytes()
    params = HealthAcmgParams(
        research_acmg=True,
        sa_dir=_sa_dir(tmp_path),
        input=named,
        ref=inputs["ref"],
        gff3=inputs["gff3"],
        outdir=destination if explicit_outdir else None,
    )
    result = api.health.acmg(params, check=False)
    assert result.error is not None and "would overwrite" in result.error.message
    assert named.read_bytes() == before


@needs_fastvep
def test_1087_acmg_default_output_preserves_same_named_lab_input(tmp_path):
    inputs = _inputs(tmp_path)
    named = tmp_path / "acmg_annotated.vcf.gz"
    inputs["input"].rename(named)
    Path(f"{inputs['input']}.tbi").rename(f"{named}.tbi")
    before = named.read_bytes()

    result = api.health.acmg(
        HealthAcmgParams(
            research_acmg=True,
            sa_dir=_sa_dir(tmp_path),
            input=named,
            ref=inputs["ref"],
            gff3=inputs["gff3"],
        )
    )

    annotated = Path(next(o.path for o in result.outputs if o.role == "annotated_vcf"))
    assert annotated == tmp_path / "WGSEv6" / named.name
    assert any(info.get("ACMG_CLASS") for info in _acmg(annotated).values())
    assert named.read_bytes() == before


@needs_fastvep
def test_acmg_replaces_the_classes_of_an_earlier_run(tmp_path):
    # Review of #988: classifying an acmg_annotated.vcf.gz again appended a
    # second ACMG_CLASS, and a record left unclassified kept its old one.
    first = tmp_path / "first"
    first.mkdir()
    sa = _sa_dir(first)
    api.health.acmg(_params(first, sa, **_inputs(first)))
    with gzip.open(
        first / "out" / "acmg_annotated.vcf.gz", "rt", encoding="utf-8"
    ) as f:
        text = f.read()
    # A stale call on a reference-only record, which fastVEP leaves unclassified.
    text += "1\t2900\t.\tA\t.\t50\tPASS\tACMG_CLASS=P;ACMG_TRANSCRIPT=OLD\tGT\t0/0\n"

    api.health.acmg(_params(tmp_path, sa, **_inputs(tmp_path, text)))

    with gzip.open(
        tmp_path / "out" / "acmg_annotated.vcf.gz", "rt", encoding="utf-8"
    ) as f:
        lines = f.read().splitlines()
    assert sum(line.startswith("##INFO=<ID=ACMG_CLASS,") for line in lines) == 1
    assert sum(line.startswith("##WGSE_ACMG=") for line in lines) == 1
    acmg = _acmg(tmp_path / "out" / "acmg_annotated.vcf.gz")
    assert acmg[1150]["ACMG_CLASS"] == "B"
    assert acmg[2900] == {}
    records = [line for line in lines if not line.startswith("#")]
    assert all(line.count("ACMG_CLASS=") <= 1 for line in records)


@needs_fastvep
def test_acmg_summary_counts_repeatmasker_and_bp3_when_loaded(tmp_path):
    # Review of #988: a loaded RepeatMasker track was reported unused, BP3
    # never evaluated, and the .osi left out of the database inventory.
    sa = _sa_dir(tmp_path, repeatmasker=True)
    api.health.acmg(_params(tmp_path, sa, **_inputs(tmp_path)))
    summary = json.loads(
        (tmp_path / "out" / "acmg_summary.json").read_text(encoding="utf-8")
    )
    assert summary["sources_not_used"] == []
    assert "BP3" not in summary["criteria_not_evaluated"]
    assert "repeatmasker.osi" in {f["file"] for f in summary["databases"]["files"]}


@needs_fastvep
def test_acmg_reports_fastveps_error_when_it_stops_partway(tmp_path, monkeypatch):
    # Review of #988: fastVEP stopping while bcftools still fed it was
    # reported as "bcftools failed reading the input" (bcftools's SIGPIPE).
    from wgsextract_cli.core import process_registry
    from wgsextract_cli.core.process_registry import is_sigpipe

    header = "".join(
        line
        for line in (FIXTURES / "in_vep.vcf")
        .read_text(encoding="utf-8")
        .splitlines(keepends=True)
        if line.startswith("#")
    ).replace("#CHROM", '##INFO=<ID=NOTE,Number=1,Type=String,Description="">\n#CHROM')
    # Past fastVEP's first batches (1024 records/batch), with >1 MB uncompressed
    # left for bcftools to write so fastVEP exiting early triggers SIGPIPE.
    body = b"".join(
        f"1\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n".encode()
        for pos in range(1, 35_000)
    ).replace(
        b"\t2500\t.\tA\tG\t50\tPASS\t.", b"\t2500\t.\tA\tG\t50\tPASS\tNOTE=caf\xe9"
    )
    inputs = _inputs(tmp_path)
    raw = header.encode() + body
    if _pysam is not None:
        target = tmp_path / "latin1.vcf.gz"
        fast_bgzip_bytes(target, raw)
        _pysam.tabix_index(str(target), preset="vcf", force=True)
        inputs["input"] = target
    else:
        plain = tmp_path / "latin1.vcf"
        plain.write_bytes(raw)
        inputs["input"] = Path(bgzip_index(plain))

    strip_procs = []
    real_spawn = process_registry.ProcessRegistry.spawn

    def observe_spawn(self, key, command, **kwargs):
        proc = real_spawn(self, key, command, **kwargs)
        cmd = [str(part) for part in command]
        if len(cmd) >= 2 and Path(cmd[0]).stem == "bcftools" and cmd[1] == "annotate":
            strip_procs.append(proc)
        return proc

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", observe_spawn)
    result = api.health.acmg(
        _params(tmp_path, _sa_dir(tmp_path), **inputs), check=False
    )
    assert strip_procs, "expected upstream bcftools annotate process"
    strip_rc = strip_procs[-1].returncode
    assert strip_rc is not None and strip_rc != 0
    if os.name != "nt":
        assert is_sigpipe(strip_rc), (
            f"expected upstream bcftools SIGPIPE, got {strip_rc}"
        )
    assert result.error is not None
    assert result.error.message.startswith("fastVEP failed: ")
    assert "UTF-8" in result.error.message


def test_2639_acmg_strip_command_handles_colon_contigs_with_regions_file(
    tmp_path: Path,
) -> None:
    """#2639: when skipping uncovered contigs, fastVEP's bcftools input uses a
    regions file rather than -r so contig names with ':' (e.g. HLA-*) work."""
    from wgsextract_cli.commands.health import acmg

    vcf = fast_bgzip_index_text(
        tmp_path / "hla.vcf.gz",
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        "##contig=<ID=HLA-A*01:01:01:01,length=1000>\n"
        "##contig=<ID=MT,length=16569>\n"
        '##INFO=<ID=CSQ,Number=.,Type=String,Description="CSQ">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t10\t.\tA\tG\t.\tPASS\tCSQ=x\n"
        "HLA-A*01:01:01:01\t20\t.\tA\tG\t.\tPASS\tCSQ=y\n"
        "MT\t30\t.\tA\tG\t.\tPASS\tCSQ=z\n",
    )
    command = acmg._strip_csq_command(
        vcf, ["chr1", "HLA-A*01:01:01:01"], ["MT"], str(tmp_path)
    )
    assert "-R" in command and "-r" not in command
    out = run_command(command, capture_output=True).stdout
    rows = [line.split("\t") for line in out.splitlines() if not line.startswith("#")]
    assert [(row[0], row[1], row[7]) for row in rows] == [
        ("chr1", "10", "."),
        ("HLA-A*01:01:01:01", "20", "."),
    ]


def test_fastvep_setup_wait_is_bounded_and_reaps_children(monkeypatch):
    import os
    import sys
    import threading

    from wgsextract_cli.commands.health import _acmg_fastvep as pipeline

    processes = []
    real_popen = pipeline.popen

    def capture(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(pipeline, "popen", capture)

    def release_stalled_children():
        for process in processes:
            if process.poll() is None:
                process.kill()

    watchdog = threading.Timer(5, release_stalled_children)
    watchdog.start()
    command = [sys.executable, "-c", "import time; time.sleep(60)"]
    try:
        with pytest.raises(
            pipeline.WGSExtractError,
            match=r"setup timed out after 0\.1 seconds.*database.*memory",
        ):
            pipeline._FastVep(command, command, dict(os.environ), setup_timeout=0.1)
        assert len(processes) == 2
        assert all(process.poll() is not None for process in processes)
        assert all(process.stderr.closed for process in processes)
    finally:
        watchdog.cancel()
        watchdog.join()
        release_stalled_children()
        for process in processes:
            process.wait(timeout=5)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()


def test_fastvep_default_allows_setup_beyond_five_minutes(monkeypatch):
    import os
    import sys
    from types import SimpleNamespace

    from wgsextract_cli.commands.health import _acmg_fastvep as pipeline

    # Advance only the setup clock; the real child emits readiness after the
    # parent's first timed wait, standing in for a slow database load.
    ticks = iter([0.0])
    monkeypatch.setattr(
        pipeline, "time", SimpleNamespace(monotonic=lambda: next(ticks, 301.0))
    )
    strip = [sys.executable, "-c", "import time; time.sleep(60)"]
    command = [
        sys.executable,
        "-c",
        "import time; time.sleep(0.2); print('Using --pick order test', flush=True, file=__import__('sys').stderr); time.sleep(60)",
    ]
    process = pipeline._FastVep(command, strip, dict(os.environ))
    try:
        process.require_ready()
        assert process.ready
    finally:
        process.close()
