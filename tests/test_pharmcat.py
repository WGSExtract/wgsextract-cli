import gzip
import hashlib
import json
import logging
import os
import sys
import tempfile
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.http_server import RangeServer
from tests.test_pharmcat_resources import reference_archive
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_bytes, fast_bgzip_index
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.commands.health import pharmcat, pharmcat_evidence
from wgsextract_cli.commands.health.pharmcat import (
    merge_outside_calls,
    prepare_input,
    summarize,
)
from wgsextract_cli.core import pharmcat_resources as resources
from wgsextract_cli.core import process_registry, runtime
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.pharmcat_resources import REFERENCE_FASTA
from wgsextract_cli.core.reference_evidence import State
from wgsextract_cli.core.utils import WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


def _is_real_pid(proc: Any) -> bool:
    pid = getattr(proc, "pid", None)
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _guard_fake_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filter out in-process fake processes (pid <= 0) before terminate_trees."""
    orig_pr_terminate = process_registry.terminate_trees
    orig_utils_terminate = core_utils.terminate_trees

    def _wrap(orig: Any) -> Any:
        def _filtered(processes: Sequence[Any]) -> None:
            real = [p for p in processes if _is_real_pid(p)]
            if real:
                orig(real)

        return _filtered

    monkeypatch.setattr(process_registry, "terminate_trees", _wrap(orig_pr_terminate))
    monkeypatch.setattr(core_utils, "terminate_trees", _wrap(orig_utils_terminate))


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _guard_fake_terminate_trees(monkeypatch)
    install_in_process_caller_fakes(monkeypatch)


@cache
def _cli_parser() -> tuple[Any, Any]:
    return build_parser(lazy=True)


def run_wgsextract(*argv: str) -> None:
    args, _ = parse_args(*_cli_parser(), list(argv))
    args.func(args)


def test_lowercase_definition_is_filled_only_once():
    site = ("chr1", 110)
    found = pharmcat_evidence.ReferenceObservations(
        states={site: State.CALLABLE_REFERENCE}, ploidy={site: 2}
    )
    report = pharmcat_evidence.EvidenceReport("alignment", {})
    output = []
    pharmcat_evidence._fill_definition_records(
        output,
        [["chr1", "110", ".", "a", alt] for alt in ("C", "G")],
        pharmcat_evidence._IndexedRecords([], {}, {}, set()),
        {site: "A"},
        found,
        report,
    )
    assert report.made_reference == len(output) == 1


def test_summary_lists_called_genes_and_preserves_unknown(tmp_path):
    phenotype = tmp_path / "s.phenotype.json"
    phenotype.write_text(
        json.dumps(
            {
                "geneReports": {
                    "CYP2C19": {
                        "recommendationDiplotypes": [
                            {
                                "allele1": {"name": "*17"},
                                "allele2": {"name": "*17"},
                                "phenotypes": ["Ultrarapid Metabolizer"],
                            }
                        ]
                    },
                    "CYP2D6": {
                        "recommendationDiplotypes": [
                            {
                                "allele1": {"name": "Unknown"},
                                "allele2": {"name": "Unknown"},
                            }
                        ]
                    },
                }
            }
        ), encoding="utf-8"
    )  # fmt: skip
    called, unknown = summarize(str(phenotype))
    assert (called.gene, called.diplotype, called.phenotype) == (
        "CYP2C19",
        "*17/*17",
        "Ultrarapid Metabolizer",
    )
    assert unknown.status == "no_call"
    assert unknown.alternatives == [{"diplotype": "Unknown/Unknown", "phenotype": "-", "lookup_keys": [], "activity_score": None}]  # fmt: skip


def test_843_haploid_pharmcat_summary_keeps_a_known_g6pd_call(tmp_path):
    phenotype = tmp_path / "haploid.phenotype.json"
    phenotype.write_text(
        json.dumps(
            {
                "geneReports": {
                    "G6PD": {
                        "recommendationDiplotypes": [
                            {
                                "allele1": {"name": "B"},
                                "allele2": None,
                                "phenotypes": ["Normal"],
                            }
                        ],
                    }
                }
            }
        ), encoding="utf-8"
    )  # fmt: skip
    (call,) = summarize(str(phenotype))
    assert call.status == "resolved"
    assert call.diplotype == "B"
    assert call.phenotype == "Normal"
    assert call.phenotype_consistent


def test_outside_calls_merge_and_reject_a_gene_called_twice(tmp_path):
    cyp2d6 = tmp_path / "s.cyp2d6.pharmcat.tsv"
    cyp2d6.write_text("CYP2D6\t*1/*2≥3\n", encoding="utf-8")
    hla = tmp_path / "s.hla.pharmcat.tsv"
    hla.write_text("# T1K\nHLA-A\t*02:01/*24:02\nHLA-B\t*07:02/*57:01", "utf-8")
    merged = tmp_path / "merged.tsv"

    merge_outside_calls([str(cyp2d6), str(hla)], str(merged))
    assert merged.read_text(encoding="utf-8") == (
        "CYP2D6\t*1/*2≥3\nHLA-A\t*02:01/*24:02\nHLA-B\t*07:02/*57:01\n"
    )
    with pytest.raises(WGSExtractError, match="CYP2D6 is called in both"):
        merge_outside_calls([str(cyp2d6), str(cyp2d6)], str(merged))


def test_an_outside_call_file_that_does_not_exist_is_named(tmp_path):
    with pytest.raises(WGSExtractError, match="Outside-call file not found"):
        merge_outside_calls([str(tmp_path / "nope.tsv")], str(tmp_path / "m.tsv"))
    assert not (tmp_path / "m.tsv").exists()


# --- the command, with a stand-in PharmCAT release --------------------------------

# Records how it was run, the VCF it was given and the outside calls beside its
# output, then writes the outputs the real pipeline does (or exits with the
# code in an `exit` file beside it).
FAKE_PIPELINE = """\
import json, shutil, sys
from pathlib import Path

here = Path(__file__).parent
args = sys.argv[1:]
out, bf = Path(args[args.index("-o") + 1]), args[args.index("-bf") + 1]
outside = out / f"{bf}.outside.tsv"
shutil.copy(args[0], here / "seen.vcf.gz")
(here / "run.json").write_text(json.dumps({
    "argv": args, "shadow_jar": Path("pharmcat.jar").is_file(),
    "outside": outside.read_text() if outside.exists() else None,
}))
if (here / "exit").exists():
    sys.exit(int((here / "exit").read_text()))
(out / f"{bf}.report.html").write_text("<html></html>")
if (here / "omit-phenotypes").exists():
    sys.exit(0)
genes = {"CYP2C19": {"callSource": "MATCHER", "recommendationDiplotypes": [{
    "allele1": {"name": "*1"}, "allele2": {"name": "*17"},
    "phenotypes": ["Rapid Metabolizer"], "lookupKey": ["Rapid Metabolizer"]}]}}
if outside.exists():
    for line in outside.read_text().splitlines():
        gene, genotype = line.split("\\t")[:2]
        a, b = genotype.split("/")
        genes[gene] = {"recommendationDiplotypes": [
            {"allele1": {"name": a}, "allele2": {"name": b}, "phenotypes": ["Outside call"]}]}
(out / f"{bf}.phenotype.json").write_text(json.dumps({"geneReports": genes}))
"""

REF_SEQS = {"chr1": "ACGT" * 100, "chr2": "TTGCA" * 80}


_RELEASE_TEMPLATE_CACHE: dict[tuple[str | None, str | None], dict[str, bytes]] = {}
_VCF_CACHE: dict[tuple[str, str | None, str | None], tuple[bytes, bytes]] = {}


def _append_positions(directory: Path, text: str) -> None:
    definitions = directory / "pharmcat_positions.vcf"
    with definitions.open("a", encoding="utf-8") as stream:
        stream.write(text)
    fast_bgzip_bytes(directory / "pharmcat_positions.vcf.bgz", definitions.read_bytes())


def _release(directory: Path) -> Path:
    """A PharmCAT release whose pipeline is FAKE_PIPELINE, with gene regions
    chr1:101-200 and chr2:11-50 and its GRCh38 reference already fetched."""
    directory.mkdir(parents=True)
    key = (get_tool_path("bgzip"), get_tool_path("samtools"))
    cached = _RELEASE_TEMPLATE_CACHE.get(key)
    if cached is None:
        with tempfile.TemporaryDirectory() as stage_name:
            stage = Path(stage_name)
            _append_positions(
                stage,
                "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=400>\n"
                "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
            )
            plain = stage / "reference.fna"
            ref_bgz = stage / REFERENCE_FASTA
            if _pysam is not None:
                plain.write_text(
                    "".join(f">{name}\n{seq}\n" for name, seq in REF_SEQS.items()),
                    encoding="utf-8",
                )
                _pysam.faidx(str(plain))
                fast_bgzip_bytes(ref_bgz, plain.read_bytes())
                _pysam.faidx(str(ref_bgz))
            else:
                write_fasta(plain, REF_SEQS)
                with open(ref_bgz, "wb") as f:
                    run_command(["bgzip", "-c", str(plain)], stdout=f)
                run_command(["samtools", "faidx", str(ref_bgz)])
            cached = {
                name: (stage / name).read_bytes()
                for name in (
                    "pharmcat_positions.vcf",
                    "pharmcat_positions.vcf.bgz",
                    "reference.fna",
                    "reference.fna.fai",
                    REFERENCE_FASTA,
                    f"{REFERENCE_FASTA}.fai",
                    f"{REFERENCE_FASTA}.gzi",
                )
            }
            _RELEASE_TEMPLATE_CACHE[key] = cached
    (directory / "pharmcat_pipeline").write_text(FAKE_PIPELINE, encoding="utf-8")
    (directory / "pharmcat.jar").write_text("", encoding="utf-8")
    (directory / "pharmcat_regions.bed").write_text(
        "chr1\t100\t200\tPX=CYP2C19\nchr2\t10\t50\tPX=DPYD\n", encoding="utf-8"
    )
    for name, payload in cached.items():
        (directory / name).write_bytes(payload)
    return directory


def _vcf(
    path: Path,
    body: str,
    build: str = "GRCh38",
    contig: str = "1",
    header: str = "",
    length: int | None = 400,
) -> str:
    """A bgzipped, indexed single-sample VCF on ``contig`` (body uses {c})."""
    text = (
        "##fileformat=VCFv4.2\n"
        f"##reference={build}\n"
        + header
        + f"##contig=<ID={contig}"
        + (f",length={length}" if length is not None else "")
        + ">\n"
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="d">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="e">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="a">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n"
        + body.format(c=contig)
    )
    key = (text, get_tool_path("bgzip"), get_tool_path("tabix"))
    cached = _VCF_CACHE.get(key)
    if cached is None:
        plain = path.with_suffix("")
        plain.write_text(text, encoding="utf-8")
        out = fast_bgzip_index(plain, path)
        _VCF_CACHE[key] = (
            Path(out).read_bytes(),
            Path(f"{out}.tbi").read_bytes(),
        )
        return out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(cached[0])
    Path(f"{path}.tbi").write_bytes(cached[1])
    return str(path)


def _base(pos: int) -> str:
    return REF_SEQS["chr1"][pos - 1]


def _view(vcf: str | Path, *options: str) -> list[str]:
    if str(vcf).endswith(".gz") and options in ((), ("-H",), ("-h",)):
        with gzip.open(vcf, "rt", encoding="utf-8") as stream:
            lines = stream.read().splitlines()
        if options == ("-H",):
            return [line for line in lines if not line.startswith("#")]
        if options == ("-h",):
            return [line for line in lines if line.startswith("#")]
        return lines
    out = run_command(["bcftools", "view", *options, str(vcf)], capture_output=True)
    return out.stdout.splitlines()


# A SNP inside chr1's gene region, and one outside every region.
SNPS = (
    f"{{c}}\t150\t.\t{_base(150)}\tT\t50\tPASS\tDP=20\tGT:AD\t0/1:10,10\n"
    f"{{c}}\t300\t.\t{_base(300)}\tT\t50\tPASS\tDP=20\tGT:AD\t1/1:0,20\n"
)


@pytest.fixture
def pharmcat_env(monkeypatch):
    """PharmCAT's Pixi environment, as the running Python."""
    monkeypatch.setattr(pharmcat, "pixi_env_tool", lambda _tool: sys.executable)


@needs_htslib
def test_pharmcat_runs_its_pipeline_on_the_gene_regions_in_its_names(
    tmp_path, pharmcat_env, monkeypatch, caplog
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "HG002.hard-filtered.vcf.gz", SNPS)
    out = tmp_path / "out"
    out.mkdir()
    (out / "pharmcat.jar").touch()
    caplog.set_level(logging.INFO)
    run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                   str(release), "--outdir", str(out), "--absent-to-ref")  # fmt: skip

    run = json.loads((release / "run.json").read_text(encoding="utf-8"))
    prepared = Path(run["argv"][0])
    assert prepared.name == "prepared.vcf.gz"
    assert prepared.parent.parent == out
    assert run["argv"][1:] == ["-o", str(prepared.parent / "outputs"), "-bf", "HG002.hard-filtered", "-reporterHtml",
                               "-reporterJson", "--absent-to-ref"]  # fmt: skip
    assert not run["shadow_jar"]
    assert run["outside"] is None
    # Only the region's SNP, renamed to chr1, without INFO and with only GT.
    assert _view(release / "seen.vcf.gz", "-H") == [
        f"chr1\t150\t.\t{_base(150)}\tT\t50\tPASS\t.\tGT\t0/1"
    ]
    assert sorted(p.name for p in out.iterdir()) == [
        "HG002.hard-filtered.confidence.tsv", "HG002.hard-filtered.phenotype.json",
        "HG002.hard-filtered.report.html", "pharmcat.jar",
    ]  # fmt: skip
    # The calls the diplotypes rest on, in gene regions only, with their support:
    # 20 reads, but no genotype quality to judge by.
    table = (out / "HG002.hard-filtered.confidence.tsv").read_text(encoding="utf-8").splitlines()  # fmt: skip
    rows = [line.split("\t") for line in table if not line.startswith("#")]
    columns = rows[0]
    assert [dict(zip(columns, row, strict=True)) for row in rows[1:]] == [
        {"chrom": "chr1", "pos": "150", "ref": _base(150), "alt": "T",
         "genotype": "0/1", "zygosity": "het", "confidence": "moderate",
         "reasons": "gq_unknown", "depth": "20", "genotype_quality": "",
         "alt_fraction": "0.500", "phase_set": "", "gene": "CYP2C19", "PGX_STATE": ""}
    ]  # fmt: skip
    assert "CYP2C19   *1/*17" in caplog.text and "Rapid Metabolizer" in caplog.text
    assert f"PharmCAT report: {out / 'HG002.hard-filtered.report.html'}" in caplog.text
    assert "pass them with --outside-call" in caplog.text


@needs_htslib
def test_732_rare_imputed_allele_remains_low_confidence_pgx_evidence(
    tmp_path, pharmcat_env, monkeypatch
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(
        tmp_path / "imputed.vcf.gz",
        f"{{c}}\t150\t.\t{_base(150)}\tT\t.\tPASS\tIMP;RAF=0.002\tGT\t0/1\n",
        header=(
            '##INFO=<ID=IMP,Number=0,Type=Flag,Description="Imputed">\n'
            '##INFO=<ID=RAF,Number=A,Type=Float,Description="Panel AF">\n'
        ),
    )
    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=Path(vcf), pharmcat_dir=release, outdir=tmp_path / "out"
        )
    )
    summary = next(
        entry for entry in result.details["confidence"] if entry["role"] == "pgx_calls"
    )
    assert summary["counts"]["low"] == 1
    (finding,) = summary["findings"]
    assert finding["confidence"] == "low"
    assert "imputed" in finding["reasons"]
    assert finding["gene"] == "CYP2C19"


@needs_htslib
def test_issue_622_windows_report_says_cyp2d6_not_called_with_spaced_paths(
    tmp_path, pharmcat_env, monkeypatch, caplog
):
    # Windows has no `health cyp2d6`, so without outside calls the run must say
    # CYP2D6 wasn't called; paths with spaces reach the pipeline intact.
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    release = _release(tmp_path / "Pharm CAT" / "release 3.4")
    vcf = _vcf(tmp_path / "my genome.vcf.gz", SNPS)
    out = tmp_path / "My Results"
    caplog.set_level(logging.INFO)
    result = api.health.pgx(
        api.HealthPgxParams(vcf_input=Path(vcf), pharmcat_dir=release, outdir=out)
    )
    assert (out / "my genome.phenotype.json").is_file()
    argv = json.loads((release / "run.json").read_text(encoding="utf-8"))["argv"]
    assert argv[1:3] == [
        "-o",
        str(Path(argv[0]).parent / "outputs"),
    ]
    assert "CYP2D6 not called" in caplog.text
    assert [w.details["gene"] for w in result.warnings if w.code == "no_call"] == [
        "CYP2D6"
    ]


@needs_htslib
def test_issue_622_windows_process_count_stays_within_61_on_many_cores(
    tmp_path, pharmcat_env, monkeypatch
):
    monkeypatch.setattr(runtime, "is_windows_host", lambda: True)
    monkeypatch.setattr(os, "cpu_count", lambda: 128)
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                   str(release))  # fmt: skip
    argv = json.loads((release / "run.json").read_text(encoding="utf-8"))["argv"]
    # contract: Python's ProcessPoolExecutor on Windows allows at most 61 workers.
    assert argv[argv.index("-cp") + 1] == "61"


@needs_htslib
def test_pharmcat_takes_an_uncompressed_vcf(tmp_path, pharmcat_env):
    release = _release(tmp_path / "pharmcat")
    plain = tmp_path / "s.vcf"
    plain.write_text("\n".join(_view(_vcf(tmp_path / "gz.vcf.gz", SNPS))) + "\n", encoding="utf-8")  # fmt: skip
    run_wgsextract("health", "pgx", "--vcf-input", str(plain), "--pharmcat-dir",
                   str(release))  # fmt: skip
    assert len(_view(release / "seen.vcf.gz", "-H")) == 1


@needs_htslib
def test_pharmcat_input_expands_gvcf_blocks_to_reference_positions(tmp_path):
    release = _release(tmp_path / "pharmcat")
    work = tmp_path / "work"
    work.mkdir()
    vcf = _vcf(
        tmp_path / "s.g.vcf.gz",
        f"chr1\t95\t.\t{_base(95)}\t<*>\t.\t.\tEND=103\tGT\t0/0\n"
        f"chr1\t104\t.\t{_base(104)}\tT,<*>\t50\t.\tDP=9\tGT:AD\t0/1:5,4,0\n",
        contig="chr1",
    )
    prepared = prepare_input(vcf, str(release), str(release / REFERENCE_FASTA),
                             str(work))  # fmt: skip
    rows = [line.split("\t") for line in _view(prepared, "-H")]
    assert [(r[1], r[3], r[4], r[9]) for r in rows] == [
        *((str(p), _base(p), ".", "./.") for p in range(101, 104)),
        ("104", _base(104), "T,<*>", "0/1"),
    ]


@needs_htslib
def test_pharmcat_input_from_a_gatk_gvcf_is_no_longer_a_gvcf(tmp_path):
    release = _release(tmp_path / "pharmcat")
    work = tmp_path / "work"
    work.mkdir()
    vcf = _vcf(
        tmp_path / "s.g.vcf.gz",
        f"chr1\t95\t.\t{_base(95)}\t<NON_REF>\t.\t.\tEND=120\tGT\t0/0\n",
        contig="chr1",
        header="##GVCFBlock0-20=minGQ=0(inclusive),maxGQ=20(exclusive)\n",
    )
    prepared = prepare_input(vcf, str(release), str(release / REFERENCE_FASTA),
                             str(work))  # fmt: skip
    assert not [line for line in _view(prepared, "-h") if "GVCFBlock" in line]


@needs_htslib
def test_pharmcat_merges_outside_calls_where_its_pipeline_looks(
    tmp_path, pharmcat_env, caplog
):
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    cyp2d6 = tmp_path / "s.cyp2d6.pharmcat.tsv"
    cyp2d6.write_text("CYP2D6\t*1/*4\n", encoding="utf-8")
    hla = tmp_path / "s.hla.pharmcat.tsv"
    hla.write_text("HLA-B\t*57:01/*07:02\n", encoding="utf-8")
    caplog.set_level(logging.INFO)
    run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                   str(release), "--outside-call", str(cyp2d6), "--outside-call",
                   str(hla))  # fmt: skip

    run = json.loads((release / "run.json").read_text(encoding="utf-8"))
    assert run["outside"] == "CYP2D6\t*1/*4\nHLA-B\t*57:01/*07:02\n"
    assert "--absent-to-ref" not in run["argv"]
    assert "pass them with --outside-call" not in caplog.text


@needs_htslib
def test_845_stale_outside_calls_do_not_change_rerun_phenotypes_or_provenance(
    tmp_path, pharmcat_env, caplog
):
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    outside = tmp_path / "calls.tsv"
    outside.write_text("CYP2D6\t*1/*1\n", encoding="utf-8")
    first = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=Path(vcf),
            pharmcat_dir=release,
            outdir=tmp_path,
            outside_call=(outside,),
        )
    )
    assert json.loads((release / "run.json").read_text(encoding="utf-8"))[
        "outside"
    ] == outside.read_text(encoding="utf-8")
    consumed = [f for f in first.inputs if f.role == "pharmcat_outside_call"]
    assert len(consumed) == 1 and consumed[0].fingerprint
    assert Path(consumed[0].path) == outside
    assert "CYP2D6" in {g["gene"] for g in first.details["pharmcat_genes"]}
    # A different input retaining the output basename must not inherit the call.
    _vcf(tmp_path / "s.vcf.gz", SNPS.replace("0/1", "1/1"))
    second = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=Path(vcf),
            pharmcat_dir=release,
            outdir=tmp_path,
        )
    )
    run = json.loads((release / "run.json").read_text(encoding="utf-8"))
    assert run["outside"] is None
    assert not [f for f in second.inputs if f.role == "pharmcat_outside_call"]
    assert not [f for f in second.outputs if f.role == "pharmcat_outside_calls"]
    assert second.metrics["pharmcat_genes_resolved"] == 1
    assert "CYP2D6" not in {g["gene"] for g in second.details["pharmcat_genes"]}


@needs_htslib
def test_845_missing_new_phenotypes_cannot_publish_a_stale_outside_call_result(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    previous = tmp_path / "s.phenotype.json"
    previous.write_text('{"geneReports":{"CYP2D6":{"old":true}}}', encoding="utf-8")
    old_report = tmp_path / "s.report.html"
    old_report.write_text("previous report", encoding="utf-8")
    (release / "omit-phenotypes").write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="readable phenotypes"):
        run_wgsextract(
            "health", "pgx", "--vcf-input", vcf, "--pharmcat-dir", str(release)
        )
    assert json.loads(previous.read_text(encoding="utf-8"))["geneReports"]["CYP2D6"]["old"]  # fmt: skip
    assert old_report.read_text(encoding="utf-8") == "previous report"
    assert not list(tmp_path.glob(".wgse_pharmcat_*"))


QUALITY_HEADER = (
    '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
    '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read depth">\n'
)


def _span_definition(release):
    (release / "pharmcat_regions.bed").write_text(
        "chr1\t100\t110\tPX=CYP2C19\n", encoding="utf-8"
    )
    _append_positions(
        release, f"chr1\t105\t.\t{_base(105)}{_base(106)}\t{_base(105)}\t.\tPASS\t.\n"
    )


@needs_htslib
def test_842_contig_without_length_retains_reference_calls_and_confidence_gene(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    vcf = _vcf(
        tmp_path / "no-length.vcf.gz",
        f"{{c}}\t100\t.\t{_base(100)}\t<NON_REF>\t.\tPASS\tEND=110\tGT:DP:GQ\t0/0:40:60\n",
        header=QUALITY_HEADER,
        length=None,
    )
    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=Path(vcf),
            pharmcat_dir=release,
            outdir=tmp_path / "out",
        )
    )
    multi = next(
        row.split("\t")
        for row in _view(release / "seen.vcf.gz", "-H")
        if len(row.split("\t")[3]) == 2
    )
    assert multi[0] == "chr1" and multi[9] == "0/0"
    summary = next(c for c in result.details["confidence"] if c["role"] == "pgx_calls")
    assert summary["findings"]
    assert all(f["gene"] == "CYP2C19" for f in summary["findings"])
    assert all(f["PGX_STATE"] == "reference" for f in summary["findings"])
    assert all(f["confidence"] == "high" for f in summary["findings"])


@needs_htslib
@pytest.mark.parametrize(
    ("fmt", "value", "extra", "reason", "depth"),
    [
        ("DP:GQ", "40:60", "", "no_call", 40),
        (
            "GT:DP:MIN_DP:GQ",
            "0/0:40:2:60",
            '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum block depth">\n',
            "low_depth",
            2,
        ),
    ],
)
def test_842_missing_genotype_and_minimum_block_depth_never_become_confident_reference(
    tmp_path, fmt, value, extra, reason, depth
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    vcf = _vcf(
        tmp_path / "weak-block.vcf.gz",
        f"{{c}}\t100\t.\t{_base(100)}\t<NON_REF>\t.\tPASS\tEND=110\t{fmt}\t{value}\n",
        header=QUALITY_HEADER + extra,
    )
    work = tmp_path / "work"
    work.mkdir()
    prepared = prepare_input(
        vcf, str(release), str(release / REFERENCE_FASTA), str(work)
    )
    assert all(row.split("\t")[9] == "./." for row in _view(prepared, "-H"))
    confidence = pharmcat.label_pgx_calls(vcf, str(work), api.HealthPgxParams())
    (multi,) = [f.manifest() for f in confidence.findings if len(f.ref) == 2]
    assert multi["confidence"] == "low"
    assert multi["depth"] == depth and multi["genotype_quality"] == 60
    assert reason in multi["reasons"]


@needs_htslib
def test_842_structural_reference_does_not_establish_sequence_confidence_in_end_span(
    tmp_path,
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    vcf = _vcf(
        tmp_path / "sv.vcf.gz",
        f"{{c}}\t101\t.\t{_base(101)}\t<DEL>\t.\tPASS\tEND=110\tGT:DP:GQ\t0/0:40:60\n",
        header=QUALITY_HEADER,
    )
    work = tmp_path / "work"
    work.mkdir()
    prepared = prepare_input(
        vcf, str(release), str(release / REFERENCE_FASTA), str(work)
    )
    assert not [r for r in _view(prepared, "-H") if len(r.split("\t")[3]) == 2]
    confidence = pharmcat.label_pgx_calls(vcf, str(work), api.HealthPgxParams())
    (finding,) = [f.manifest() for f in confidence.findings if f.pos == 105]
    assert finding["PGX_STATE"] == "absent"
    assert finding["confidence"] == "low"
    assert finding["depth"] is None and finding["genotype_quality"] is None


@needs_htslib
@pytest.mark.parametrize("no_call_first", [False, True])
def test_842_overlapping_no_call_keeps_worst_quality_for_single_and_multibase_definitions(
    tmp_path, no_call_first
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    _append_positions(release, f"chr1\t105\t.\t{_base(105)}\tT\t.\tPASS\t.\n")
    rows = [
        f"{{c}}\t105\t.\t{_base(105)}\t<NON_REF>\t.\tPASS\tEND=110\tGT:DP:GQ\t0/0:40:60\n",
        f"{{c}}\t105\t.\t{_base(105)}\tT\t.\tPASS\t.\tGT:DP:GQ\t./.:2:1\n",
    ]
    if no_call_first:
        rows.reverse()
    vcf = _vcf(tmp_path / "overlap.vcf.gz", "".join(rows), header=QUALITY_HEADER)
    work = tmp_path / "work"
    work.mkdir()
    prepared = prepare_input(
        vcf, str(release), str(release / REFERENCE_FASTA), str(work)
    )
    assert all(
        r.split("\t")[9] == "./."
        for r in _view(prepared, "-H")
        if r.split("\t")[1] == "105"
    )
    confidence = pharmcat.label_pgx_calls(vcf, str(work), api.HealthPgxParams())
    findings = [f.manifest() for f in confidence.findings if f.pos == 105]
    assert {len(f["ref"]) for f in findings} == {1, 2}
    for finding in findings:
        assert finding["confidence"] == "low"
        assert finding["PGX_STATE"] == "overlap_conflict"
        assert finding["genotype"] == "./."
        assert finding["depth"] == 2 and finding["genotype_quality"] == 1
        assert {"no_call", "low_depth", "low_gq", "reference_overlap"} <= set(
            finding["reasons"]
        )


@needs_htslib
def test_842_weak_reference_block_keeps_low_gq_in_user_confidence(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    vcf = _vcf(
        tmp_path / "weak.vcf.gz",
        f"{{c}}\t100\t.\t{_base(100)}\t<NON_REF>\t.\tPASS\tEND=110\tGT:DP:GQ\t0/0:30:2\n",
        header=QUALITY_HEADER,
    )
    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=Path(vcf),
            pharmcat_dir=release,
            outdir=tmp_path / "out",
        )
    )
    prepared = [row.split("\t") for row in _view(release / "seen.vcf.gz", "-H")]
    assert all(row[9] == "./." for row in prepared)
    summary = next(c for c in result.details["confidence"] if c["role"] == "pgx_calls")
    single = next(
        f for f in summary["findings"] if f["pos"] == 105 and len(f["ref"]) == 1
    )
    assert single["confidence"] == "low"
    assert single["genotype"] == "0/0"
    assert single["genotype_quality"] == 2
    assert "low_gq" in single["reasons"]
    assert single["PGX_STATE"] == "low_quality_reference"
    assert "low_gq" in (tmp_path / "out" / "weak.confidence.tsv").read_text(encoding="utf-8")  # fmt: skip


@needs_htslib
@pytest.mark.parametrize(
    ("body", "genotype", "state", "gq", "depth"),
    [
        ("100\t110\t0/0:40:60", "0/0", "reference", 60, 40),
        ("100\t105\t0/0:40:60|106\t110\t0/0:20:25", "0/0", "reference", 25, 20),
        ("100\t105\t0/0:40:60|107\t110\t0/0:40:60", "./.", "reference_gap", 60, 40),
        ("100\t110\t0/0:40:60|ALT", "./.", "overlap_conflict", 60, 40),
        ("100\t110\t0:10:60", "0", "reference", 60, 10),
        ("100\t110\t0/0:40:.", "./.", "low_quality_reference", None, 40),
        ("100\t110\t./.:40:60", "./.", "explicit_no_call", 60, 40),
        (
            "100\t105\t0/0:40:60|106\t110\t0/0:40:.",
            "./.",
            "low_quality_reference",
            None,
            40,
        ),
        ("100\t110\t0/0:.:60", "./.", "low_quality_reference", 60, None),
        (
            "100\t105\t0/0:40:60|105\t110\t0/0:40:60",
            "./.",
            "overlap_conflict",
            60,
            40,
        ),
        (
            "100\t105\t0/0:40:60|106\t110\t0:40:60",
            "./.",
            "overlap_conflict",
            60,
            40,
        ),
        ("100\t110\t0/0:.:.", "./.", "low_quality_reference", None, None),
        ("", "./.", "absent", None, None),
    ],
)
def test_842_missing_multibase_fill_requires_conflict_free_whole_span(
    tmp_path, body, genotype, state, gq, depth
):
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    lines = []
    for block in body.split("|") if body else []:
        if block == "ALT":
            lines.append(
                f"{{c}}\t106\t.\t{_base(106)}\tT\t50\tPASS\t.\tGT:DP:GQ\t0/1:40:60\n"
            )
        else:
            start, end, gt = block.split("\t")
            lines.append(
                f"{{c}}\t{start}\t.\t{_base(int(start))}\t<NON_REF>\t.\tPASS\tEND={end}\tGT:DP:GQ\t{gt}\n"
            )
    vcf = _vcf(tmp_path / "span.vcf.gz", "".join(lines), header=QUALITY_HEADER)
    work = tmp_path / "work"
    work.mkdir()
    prepared = prepare_input(
        vcf, str(release), str(release / REFERENCE_FASTA), str(work)
    )
    rows = [r.split("\t") for r in _view(prepared, "-H")]
    multi_rows = [r for r in rows if r[1] == "105" and len(r[3]) == 2]
    if state == "absent":
        assert not multi_rows
    else:
        (multi,) = multi_rows
        assert (multi[3], multi[4], multi[9]) == (
            _base(105) + _base(106),
            _base(105),
            genotype,
        )
    confidence = pharmcat.label_pgx_calls(vcf, str(work), api.HealthPgxParams())
    finding = next(
        f.manifest() for f in confidence.findings if f.pos == 105 and len(f.ref) == 2
    )
    assert finding["PGX_STATE"] == state
    assert finding["genotype_quality"] == gq and finding["depth"] == depth
    if genotype == "./.":
        assert finding["confidence"] == "low"
    else:
        assert finding["confidence"] in {"high", "moderate"}


@needs_htslib
def test_a_failed_pharmcat_run_is_an_error_and_leaves_no_work_files(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    (release / "exit").write_text("3", encoding="utf-8")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match=r"PharmCAT failed \(exit 3\)"):
        run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                       str(release), "--outdir", str(out))  # fmt: skip
    assert list(out.iterdir()) == []


@needs_htslib
def test_pharmcat_refuses_a_grch37_vcf(tmp_path, pharmcat_env):
    _release(tmp_path / "lib" / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS, build="GRCh37")
    with pytest.raises(WGSExtractError, match="needs a GRCh38 VCF; .* is hg19"):
        run_wgsextract("health", "pgx", "--vcf-input", vcf, "--ref",
                       str(tmp_path / "lib"))  # fmt: skip
    assert not (tmp_path / "lib" / "pharmcat" / "run.json").exists()


@needs_htslib
def test_pharmcat_refuses_a_grch37_vcf_without_a_reference_library(
    tmp_path, pharmcat_env
):
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS, build="GRCh37")
    with pytest.raises(WGSExtractError, match="needs a GRCh38 VCF"):
        run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                       str(release))  # fmt: skip


@needs_htslib
def test_pharmcat_without_its_environment_says_how_to_install_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pharmcat, "pixi_env_tool", lambda _tool: None)
    release = _release(tmp_path / "pharmcat")
    vcf = _vcf(tmp_path / "s.vcf.gz", SNPS)
    with pytest.raises(WGSExtractError, match="pixi install --locked -e pharmcat"):
        run_wgsextract("health", "pgx", "--vcf-input", vcf, "--pharmcat-dir",
                       str(release))  # fmt: skip


@needs_htslib
def test_1931_pharmcat_does_not_start_without_its_official_positions_file(
    tmp_path: Path, pharmcat_env: None
) -> None:
    release = _release(tmp_path / "pharmcat")
    (release / "pharmcat_positions.vcf.bgz").unlink()
    sample = Path(_vcf(tmp_path / "sample.vcf.gz", SNPS))
    result = api.health.pgx(
        api.HealthPgxParams(vcf_input=sample, pharmcat_dir=release), check=False
    )
    assert result.error and "pharmcat_positions.vcf.bgz" in result.error.message
    assert not (release / "run.json").exists()


@needs_htslib
def test_1052_pharmcat_reference_requires_consent_and_cached_runs_stay_offline(
    tmp_path, pharmcat_env, monkeypatch
):
    release = _release(tmp_path / "pharmcat")
    archive = reference_archive(
        {name: (release / name).read_bytes() for name in resources.REFERENCE_FILES}
    )
    for name in resources.REFERENCE_FILES:
        (release / name).unlink()
    monkeypatch.setattr(
        resources, "REFERENCE_SHA256", hashlib.sha256(archive).hexdigest()
    )
    sample = Path(_vcf(tmp_path / "sample.vcf.gz", SNPS))
    params = api.HealthPgxParams(
        vcf_input=sample, pharmcat_dir=release, outdir=tmp_path / "out"
    )
    refused = api.health.pgx(params, check=False)
    assert refused.exit_code == 3
    assert refused.error and "reference.fna.bgz" in refused.error.message
    assert "--download" in refused.error.message
    assert not (release / REFERENCE_FASTA).exists()

    with closing(RangeServer(archive)) as server:
        monkeypatch.setattr(resources, "REFERENCE_URL", server.url)
        permitted = api.health.pgx(replace(params, download=True), check=False)
    assert permitted.exit_code == 0, permitted.error
    assert (tmp_path / "out" / "sample.phenotype.json").is_file()
    cached = api.health.pgx(replace(params, outdir=tmp_path / "cached"), check=False)
    assert cached.exit_code == 0, cached.error
    assert (tmp_path / "cached" / "sample.phenotype.json").is_file()


@needs_htslib
def test_863_definition_partly_outside_the_gvcfs_region_is_not_reference(tmp_path):
    """Issue #863: a definition whose second base lies outside the region the
    caller assessed must not be made 0/0 from a block that runs past it."""
    from wgsextract_cli.core.reference_evidence import GQ, Provenance

    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    variants = _vcf(tmp_path / "variants.vcf.gz", "", contig="chr1")
    provenance = Provenance("deepvariant", "1", GQ, region="chr1:1-105").header()
    gvcf = _vcf(
        tmp_path / "caller.g.vcf.gz",
        "{c}\t100\t.\tA\t<*>\t.\tPASS\tEND=110\tGT:DP:MIN_DP:GQ\t0/0:40:40:60\n",
        contig="chr1",
        header=QUALITY_HEADER
        + '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum block depth">\n'
        + provenance
        + "\n",
    )
    work = tmp_path / "work"
    work.mkdir()
    prepared = prepare_input(
        variants, str(release), str(release / REFERENCE_FASTA), str(work), gvcf=gvcf
    )
    (row,) = [r.split("\t") for r in _view(prepared, "-H") if r.split("\t")[1] == "105"]
    assert row[9] == "./."
    evidence = (work / "evidence.vcf").read_text(encoding="utf-8")
    assert "PGX_STATE=not_assessed" in evidence


@needs_htslib
def test_a_depth_only_gvcf_given_directly_reads_its_blocks_as_reference_evidence(
    tmp_path, pharmcat_env, monkeypatch
):
    """PR 1060 review: call all --reference-evidence gvcf writes SNPs and
    indels only as bcftools' depth-only gVCF. Given to health pgx directly,
    its variants are the calls and its blocks the reference evidence, so a
    covered definition is reference, not a no-call for want of GQ."""
    from wgsextract_cli.core.reference_evidence import DEPTH_ONLY, Provenance

    monkeypatch.setattr(runtime, "is_windows_host", lambda: False)
    release = _release(tmp_path / "pharmcat")
    _span_definition(release)
    provenance = Provenance("bcftools", "1.21", DEPTH_ONLY).header()
    gvcf = _vcf(
        tmp_path / "bcftools.g.vcf.gz",
        # Blocks as bcftools writes them: INFO/MIN_DP is the depth floor.
        "{c}\t100\t.\tA\t<*>\t.\tPASS\tEND=104;MIN_DP=30\tGT:DP\t0/0:30\n"
        f"{{c}}\t103\t.\t{_base(103)}\tT,<*>\t50\tPASS\t.\tGT:DP\t0/1:30\n"
        "{c}\t105\t.\tA\t<*>\t.\tPASS\tEND=110;MIN_DP=30\tGT:DP\t0/0:30\n",
        contig="chr1",
        header='##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read depth">\n'
        '##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        + provenance
        + "\n",
    )
    run_wgsextract("health", "pgx", "--vcf-input", gvcf, "--pharmcat-dir",
                   str(release), "--outdir", str(tmp_path / "out"))  # fmt: skip

    rows = [r.split("\t") for r in _view(release / "seen.vcf.gz", "-H")]
    by_pos = {row[1]: row for row in rows}
    assert by_pos["103"][4] == "T" and by_pos["103"][9] == "0/1"
    assert by_pos["105"][9] == "0/0"
