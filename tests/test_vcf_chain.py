"""Targeted annotation chains and step resume (issue #1291)."""

import csv
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_cli
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools, reference_for_vcf
from tests.test_vcf_annotations import (
    REVEL_HEADER,
    SAMPLE_ROWS,
    _query,
    _sample,
    _tsv,
    _vcf,
)
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import (
    cached_lazy_parser,
    fast_bgzip_index_text,
    fast_tabix_tsv,
    run_cli_in_process,
)
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.commands.annotate import chain as chain_mod
from wgsextract_cli.commands.ref.needs import check_command
from wgsextract_cli.core import stop
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.workspace_activity import WORKSPACE_LEASE_ARGUMENT

pytestmark = needs_tools("samtools", "bcftools", "bgzip", "tabix")
ChainCase = tuple[list[str], Path, str]

_PARSING_CACHE = threading.local()


def _session_cache_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    root = base / "vcf-chain-session"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _read_vcf_body(path: Path) -> str:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return "".join(line for line in stream if not line.startswith("#"))


def _read_vcf_header(path: Path) -> str:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        lines: list[str] = []
        for line in stream:
            if not line.startswith("#"):
                break
            lines.append(line)
        return "".join(lines)


def _run_main_in_process(
    args: list[str], *, admitted_by: str | None = None
) -> tuple[int, str, str]:
    return run_cli_in_process(args, admitted_by=admitted_by)


@pytest.fixture(scope="module")
def _chain_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = _session_cache_root(tmp_path_factory) / "xdg-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


@pytest.fixture(autouse=True)
def _in_process_chain_children(
    monkeypatch: pytest.MonkeyPatch, _chain_xdg_cache: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_chain_xdg_cache))
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    real_build = cli_parser.build_parser

    def _build_parser(*, lazy: bool = False):
        if lazy and not getattr(_PARSING_CACHE, "active", False):
            _PARSING_CACHE.active = True
            try:
                return cached_lazy_parser()
            finally:
                _PARSING_CACHE.active = False
        return real_build(lazy=lazy)

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)

    def run_step_command(command: list[str], **kwargs: Any) -> Any:
        if command[:3] == [sys.executable, "-m", "wgsextract_cli.main"]:
            tokens = list(command[3:])
            admitted_by = None
            if tokens and tokens[0].startswith(WORKSPACE_LEASE_ARGUMENT):
                admitted_by = tokens.pop(0)[len(WORKSPACE_LEASE_ARGUMENT) :]
            code, out, err = _run_main_in_process(tokens, admitted_by=admitted_by)
            if code != 0 and kwargs.get("check", True):
                raise subprocess.CalledProcessError(
                    code, command, output=out, stderr=err
                )
            return subprocess.CompletedProcess(command, code, out, err)
        return run_command(command, **kwargs)

    monkeypatch.setattr(chain_mod, "run_command", run_step_command)


def _run_chain_cli(args: list[str]) -> tuple[int, str, str]:
    return _run_main_in_process(args)


def _tool(name: str) -> str:
    path = get_tool_path(name)
    assert path is not None
    return path


@pytest.fixture(scope="module")
def chain_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    slot = _session_cache_root(tmp_path_factory) / "chain-inputs"
    sentinel = slot / "complete"
    if not sentinel.is_file():
        with build_lock(str(slot) + ".lock"):
            if not sentinel.is_file():
                staging = slot.with_name(f".{slot.name}.staging")
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(slot, ignore_errors=True)
                staging.mkdir(parents=True)
                sample = _sample(
                    staging,
                    ["45 shifted AA A . PASS . GT 0/1", *SAMPLE_ROWS],
                    length=1000,
                )
                with gzip.open(sample, "rt", encoding="utf-8") as f:
                    content = f.read()
                content = content.replace(
                    "##contig=<ID=chr1,length=1000>\n",
                    "##contig=<ID=chr1,length=1000>\n##contig=<ID=chr2,length=1000>\n",
                )
                fast_bgzip_index_text(
                    Path(sample),
                    content + "chr2\t100\tofftarget\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
                )
                reference_for_vcf(staging / "ref" / "hg38.fa.gz", sample)
                _vcf(
                    staging / "clinvar.vcf.gz",
                    ["100 c1 C T . . CLNSIG=Pathogenic;CLNDN=X GT 0/1"],
                    contig="1",
                    length=1000,
                    info=("CLNSIG", "CLNDN"),
                )
                fast_tabix_tsv(
                    staging / "revel_shared.tsv.gz",
                    f"{REVEL_HEADER}\n1\t100\t100\tC\tT\t0.9\n",
                )
                _vcf(
                    staging / "gnomad.vcf.gz",
                    ["100 . C T . . AF=0.01 GT 0/1"],
                    contig="1",
                    length=1000,
                    info=("AF",),
                )
                (staging / "complete").write_text("ok\n", encoding="utf-8")
                os.replace(staging, slot)
    return slot


def _build_chain_case(
    tmp_path: Path, chain_inputs: Path, *, shared_revel: bool = False
) -> ChainCase:
    # Resume cases rewrite the input VCF and index; copy only the writable sample
    # while sharing read-only reference and annotation files so normalized
    # resource caches hit across tests.
    shutil.copytree(chain_inputs / "in", tmp_path / "in", dirs_exist_ok=True)
    sample = str(tmp_path / "in" / "sample.vcf.gz")
    ref = chain_inputs / "ref" / "hg38.fa.gz"
    clinvar = str(chain_inputs / "clinvar.vcf.gz")
    revel = (
        chain_inputs / "revel_shared.tsv.gz"
        if shared_revel
        else tmp_path / "revel.tsv.gz"
    )
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + "cpu_threads = 1\n"
        + f"clinvar_vcf_path = {json.dumps(clinvar)}\n"
        + f"revel_tsv_path = {json.dumps(str(revel))}\n",
        encoding="utf-8",
    )
    args = ["--json", "--config", str(config), "--ref", str(ref),
            "annotate", "chain", "--input", sample]  # fmt: skip
    return args, revel, sample


@pytest.fixture
def chain_case(tmp_path: Path, chain_inputs: Path) -> ChainCase:
    return _build_chain_case(tmp_path, chain_inputs, shared_revel=False)


@pytest.fixture
def shared_revel_chain_case(tmp_path: Path, chain_inputs: Path) -> ChainCase:
    return _build_chain_case(tmp_path, chain_inputs, shared_revel=True)


@pytest.fixture(scope="module")
def revel_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    slot = _session_cache_root(tmp_path_factory) / "revel-inputs"
    sentinel = slot / "complete"
    if not sentinel.is_file():
        with build_lock(str(slot) + ".lock"):
            if not sentinel.is_file():
                staging = slot.with_name(f".{slot.name}.staging")
                shutil.rmtree(staging, ignore_errors=True)
                shutil.rmtree(slot, ignore_errors=True)
                staging.mkdir(parents=True)
                fast_tabix_tsv(
                    staging / "revel.tsv.gz",
                    f"{REVEL_HEADER}\n1\t100\t100\tA\tG\t0.9\n2\t100\t100\tA\tG\t0.8\n",
                )
                (staging / "complete").write_text("ok\n", encoding="utf-8")
                os.replace(staging, slot)
    return slot


@pytest.fixture
def revel_chain(tmp_path: Path, revel_inputs: Path) -> list[str]:
    revel = revel_inputs / "revel.tsv.gz"
    config = tmp_path / "revel.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"revel_tsv_path = {json.dumps(str(revel))}\n",
        encoding="utf-8",
    )
    return [
        "--json", "--config", str(config), "--ref", str(tmp_path),
        "annotate", "chain", "--annotations", "revel", "--threads", "1",
    ]  # fmt: skip


def test_1291_targeted_chain_matches_full_chain_then_slice(
    tmp_path: Path, shared_revel_chain_case: ChainCase
) -> None:
    args, _, _ = shared_revel_chain_case
    full = tmp_path / "full"
    code, _, errors = _run_chain_cli([*args, "--annotations", "clinvar,revel",
                                      "--outdir", str(full)])  # fmt: skip
    assert code == 0, errors
    sorted_bed = tmp_path / "sorted.bed"
    sorted_bed.write_text(
        "chr1\t0\t1\nchr1\t99\t100\nchr1\t303\t310\n", encoding="utf-8"
    )
    full_slice = subprocess.check_output(
        [_tool("bcftools"), "view", "-H", "-T", str(sorted_bed),
         "--targets-overlap", "1", str(full / "chain_annotated.vcf.gz")], text=True, encoding="utf-8"
    )  # fmt: skip
    assert [r.split("\t")[2] for r in full_slice.splitlines()] == [
        "shifted",
        "snv",
        "block",
    ]

    bed = tmp_path / "unsorted.bed.gz"
    with gzip.open(bed, "wt", encoding="utf-8") as f:
        f.write("1\t309\t310\nchr1\t99\t100\nchr1\t304\t307\n1\t0\t1\n1\t303\t306\n")
    for flag, value, threads in (
        ("--region", "1:1,1:100,1:304-310", "2"),
        ("--bed", str(bed), "auto"),
    ):
        out = tmp_path / flag.removeprefix("--")
        code, stdout, errors = _run_chain_cli([
            *args, "--annotations", "clinvar,revel", "--outdir", str(out),
            "--threads", threads, "--keep-intermediates", flag, value,
        ])  # fmt: skip
        assert code == 0, (stdout, errors)
        result = json.loads(stdout)
        assert result["details"]["scope"][flag.removeprefix("--")] == value
        (selected,) = (out / "chain_select").glob("*.vcf.gz")
        assert _query(selected, "%CHROM\n") == ["chr1"] * 5
        target = out / "chain_annotated.vcf.gz"
        assert _read_vcf_body(target) == full_slice
        for child in ("clinvar", "revel"):
            (manifest,) = out.glob(f"chain_step_*_{child}/manifests/*.manifest.json")
            expected = None if threads == "auto" else int(threads)
            assert (
                json.loads(manifest.read_text(encoding="utf-8"))["provenance"][
                    "params"
                ]["threads"]
                == expected
            )

    (retained,) = (out / "chain_trim").glob("*.vcf.gz")
    before = retained.read_bytes()
    code, _, errors = _run_chain_cli([
        *args[:-1], str(retained), "--annotations", "clinvar,revel",
        "--outdir", str(out), "--bed", str(bed),
    ])  # fmt: skip
    assert code != 0
    assert "another --outdir" in errors
    assert retained.read_bytes() == before


def test_1475_empty_scope_warns_and_writes_an_indexed_vcf_and_table(
    tmp_path: Path, shared_revel_chain_case: ChainCase
) -> None:
    args, _, _ = shared_revel_chain_case
    out = tmp_path / "empty"
    code, stdout, errors = _run_chain_cli([
        *args, "--annotations", "clinvar,revel", "--outdir", str(out),
        "--region", "chr1:800-900", "--to-table",
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    result = json.loads(stdout)
    roles = {item["role"]: Path(item["path"]) for item in result["outputs"]}
    assert _query(roles["annotated_vcf"]) == []
    assert "no_variants" in {warning["code"] for warning in result["warnings"]}
    assert Path(str(roles["annotated_vcf"]) + ".tbi").is_file()
    assert (
        "clinvar_significance"
        in roles["variant_table"].read_text(encoding="utf-8").splitlines()[0]
    )
    assert roles["variant_database"].is_file()


@pytest.mark.parametrize("selection", ("missing", "explicit", "workspace"))
def test_1900_chain_projects_only_the_table_sample(tmp_path, revel_chain, selection):
    source = tmp_path / "input" / "joint.vcf"
    source.parent.mkdir()
    name = "^child,other"
    source.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##INFO=<ID=AC,Number=A,Type=Integer,Description="Cohort ALT count">\n'
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tmother\t{name}\n"
        "chr1\t100\tchild\tA\tG\t50\tPASS\tAC=1\tGT\t0/0\t0/1\n"
        "chr1\t120\tmother\tA\tC\t50\tPASS\tAC=1\tGT\t0/1\t0/0\n",
        encoding="utf-8",
    )
    out = tmp_path / "chain"
    extra = []
    if selection == "explicit":
        extra = ["--sample", name]
    elif selection == "workspace":
        (source.parent / "genome-config.toml").write_text(
            f'vcf_sample = "{name}"\n', encoding="utf-8"
        )
    code, stdout, stderr = _run_chain_cli([
        *revel_chain, "--input", str(source), "--outdir", str(out), "--to-table",
        *extra,
    ])  # fmt: skip
    if selection == "missing":
        assert code == 2 and "--sample" in stderr
        assert not (out / "chain_annotated.vcf.gz").exists()
        return
    assert code == 0, (stdout, stderr)
    files = {f["role"]: Path(f["path"]) for f in json.loads(stdout)["outputs"]}
    assert _query(files["annotated_vcf"], "%ID:%INFO/AC:[%SAMPLE,]\n") == [
        f"child:1:mother,{name},",
        f"mother:1:mother,{name},",
    ]
    with files["variant_table"].open(encoding="utf-8") as stream:
        assert [row["pos"] for row in csv.DictReader(stream, delimiter="\t")] == ["100"]


def test_1475_duplicate_annotators_are_refused(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, _, _ = chain_case
    out = tmp_path / "duplicate"
    code, _, errors = _run_chain_cli([
        *args, "--annotations", "clinvar, CLINVAR ", "--outdir", str(out),
    ])  # fmt: skip
    assert code == 2, errors
    assert "--annotations" in errors and "clinvar more than once" in errors
    assert not (out / "chain_annotated.vcf.gz").exists()


@pytest.mark.parametrize(
    ("region", "message"),
    [
        ("chrNotPresent", "unknown VCF contig"),
        ("chr1:1001-", "out of bounds"),
        ("1:999-1001", "out of bounds"),
    ],
)
def test_1475_invalid_regions_are_refused(
    tmp_path: Path, chain_case: ChainCase, region: str, message: str
) -> None:
    args, _, _ = chain_case
    out = tmp_path / "invalid-region"
    code, _, errors = _run_chain_cli([
        *args, "--annotations", "clinvar", "--outdir", str(out), "--region", region,
    ])  # fmt: skip
    assert code == 2, errors
    assert region in errors and message in errors
    assert not (out / "chain_annotated.vcf.gz").exists()


def test_1475_contig_length_before_id_still_bounds_regions(
    tmp_path: Path, revel_chain: list[str]
) -> None:
    sample = tmp_path / "reordered.vcf"
    sample.write_text(
        '##fileformat=VCFv4.2\n##contig=<length=100, Description="reference, segment", ID=chr1>\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\tlast_base\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    code, _, errors = _run_chain_cli(
        [*revel_chain, "--input", str(sample), "--region", "chr1:101"]
    )
    assert code == 2, errors
    assert "out of bounds" in errors and "100 bp" in errors


def test_1475_whole_contig_keeps_the_telomeric_breakend(
    tmp_path: Path, revel_chain: list[str]
) -> None:
    sample = _sample(
        tmp_path,
        ["100 last_base A G . PASS . GT 0/1", "101 telomere A A. . PASS . GT 0/1"],
        length=100,
    )
    out = tmp_path / "telomere"
    code, stdout, errors = _run_chain_cli([
        *revel_chain, "--input", sample, "--outdir", str(out), "--region", "chr1",
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    assert _query(out / "chain_annotated.vcf.gz", "%ID\n") == ["last_base", "telomere"]
    assert json.loads(stdout)["metrics"]["region_bases"] == 100


def test_1475_unindexed_vcf_can_target_a_contig_omitted_from_its_header(
    tmp_path: Path, revel_chain: list[str]
) -> None:
    sample = tmp_path / "partial.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=100>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\tdeclared\tA\tG\t.\tPASS\t.\n"
        "chr2\t100\tundeclared\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    out = tmp_path / "partial"
    code, stdout, errors = _run_chain_cli([
        *revel_chain, "--input", str(sample), "--outdir", str(out), "--region", "chr2",
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    assert _query(out / "chain_annotated.vcf.gz", "%ID:%REVEL\n") == ["undeclared:0.8"]
    assert json.loads(stdout)["metrics"]["region_bases"] is None


def test_1475_bed_reports_the_clipped_union_and_source_digest(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    # Real subprocess contract: exercises both outer CLI and child annotator spawns.
    args, _, _ = chain_case
    bed = tmp_path / "clipped.bed.gz"
    with gzip.open(bed, "wt", encoding="utf-8") as stream:
        stream.write("# Région\n1\t99\t100\nchr1\t98\t100\n")
    with gzip.open(bed, "at", encoding="utf-8") as stream:
        stream.write("2\t99\t1030\nchr2\t1000\t1100\n")
    out = tmp_path / "clipped"
    code, stdout, errors = run_cli([
        *args, "--annotations", "clinvar", "--outdir", str(out), "--bed", str(bed),
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    assert _query(out / "chain_annotated.vcf.gz", "%CHROM:%POS\n") == [
        "chr1:100",
        "chr2:100",
    ]
    result = json.loads(
        Path(json.loads(stdout)["manifest"]).read_text(encoding="utf-8")
    )
    counts = {"region_intervals": 2, "region_bases": 903}
    for key, value in counts.items():
        assert result["metrics"][key] == result["provenance"]["params"][key] == value
    expected = hashlib.sha256(bed.read_bytes()).hexdigest()
    assert Path(result["provenance"]["params"]["bed"]) == bed
    assert result["provenance"]["params"]["bed_sha256"] == expected


def test_1475_absent_bed_contigs_warn_without_widening_scope(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, _, _ = chain_case
    bed = tmp_path / "absent.bed"
    bed.write_text("chrNotPresent\t0\t100\n", encoding="utf-8")
    out = tmp_path / "absent"
    code, stdout, errors = _run_chain_cli([
        *args, "--annotations", "clinvar", "--outdir", str(out), "--bed", str(bed),
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    warnings = {
        warning["code"]: warning["details"]
        for warning in json.loads(stdout)["warnings"]
    }
    assert warnings["bed_contigs_not_in_vcf"]["contigs"] == "chrNotPresent"
    assert _query(out / "chain_annotated.vcf.gz") == []


def test_1475_dry_run_plans_without_touching_existing_chain(
    tmp_path: Path, shared_revel_chain_case: ChainCase
) -> None:
    args, _, _ = shared_revel_chain_case
    out = tmp_path / "dry-run"
    invocation = [
        *args, "--annotations", "clinvar,revel", "--outdir", str(out),
        "--region", "chr1:99-101", "--keep-intermediates",
    ]  # fmt: skip
    code, stdout, errors = _run_chain_cli(invocation)
    assert code == 0, (stdout, errors)
    previous = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

    options = ["--dry-run", "--force-step", "revel", "--to-table"]
    code, stdout, errors = _run_chain_cli([*invocation, *options])
    assert code == 0, (stdout, errors)
    result = json.loads(stdout)
    assert result["details"]["dry_run"] is True
    assert [(step["step"], step["action"]) for step in result["details"]["steps"]] == [
        ("select", "skip"),
        ("clinvar:1", "skip"),
        ("revel:2", "run"),
        ("trim", "run"),
        ("publish", "run"),
        ("table", "run"),
    ]
    assert not result["outputs"]
    plan = Path(result["manifest"])
    manifest = json.loads(plan.read_text(encoding="utf-8"))
    assert manifest["details"] == result["details"]
    assert not manifest["run"].get("children")
    assert not list(out.glob("*_variants.*"))
    assert all(path.read_bytes() == data for path, data in previous.items())

    code, stdout, errors = _run_chain_cli([*invocation[1:], *options])
    assert code == 0, errors
    assert "annotate chain plan" in stdout and "revel:2" in stdout


def test_1475_dry_run_manifest_cannot_replace_the_bed_input(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, _, _ = chain_case
    bed = tmp_path / "manifests" / "chain_annotate.plan.manifest.json"
    bed.parent.mkdir(parents=True, exist_ok=True)
    bed.write_bytes(b"chr1\t99\t100\n")
    code, _, errors = _run_chain_cli([
        *args, "--annotations", "clinvar", "--outdir", str(tmp_path), "--bed", str(bed),
        "--dry-run",
    ])  # fmt: skip
    assert code == 2, errors
    assert "dry-run manifest would overwrite an input" in errors
    assert bed.read_bytes() == b"chr1\t99\t100\n"


def test_1475_failed_forced_rebuild_preserves_the_published_vcf_and_resumes(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, revel, _ = chain_case
    _tsv(revel, REVEL_HEADER, ["1 100 100 C T 0.9"])
    out = tmp_path / "forced"
    invocation = [
        *args, "--annotations", "clinvar,revel", "--outdir", str(out),
        "--keep-intermediates",
    ]  # fmt: skip
    code, stdout, errors = _run_chain_cli(invocation)
    assert code == 0, (stdout, errors)
    published = out / "chain_annotated.vcf.gz"
    successful = [
        published,
        Path(f"{published}.tbi"),
        Path(json.loads(stdout)["manifest"]),
    ]
    previous = {path: path.read_bytes() for path in successful}
    data = revel.read_bytes()
    revel.write_text("not gzip", encoding="utf-8")
    code, _, errors = _run_chain_cli([*invocation, "--force-step", "revel"])
    assert code != 0
    assert "Annotation step 'revel' failed" in errors
    assert all(path.read_bytes() == contents for path, contents in previous.items())

    revel.write_bytes(data)
    code, stdout, errors = _run_chain_cli(invocation)
    assert code == 0, (stdout, errors)
    steps = json.loads(stdout)["details"]["steps"]
    assert [(step["step"], step["action"]) for step in steps] == [
        ("clinvar:1", "skip"),
        ("revel:2", "run"),
    ]
    assert "snv:Pathogenic:0.9" in _query(published, "%ID:%CLNSIG:%REVEL\n")


def test_1291_empty_target_keeps_the_bigwig_annotation_header(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    pybigwig = pytest.importorskip("pyBigWig")
    args, _, _ = chain_case
    bigwig = str(tmp_path / "gerp.bw")
    with pybigwig.open(bigwig, "w") as bw:
        bw.addHeader([("1", 1000), ("2", 1000)])
        bw.addEntries("1", 99, values=[2.5], span=1, step=1)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as f:
        f.write(f"gerp_bigwig_path = {json.dumps(bigwig)}\n")
    out = tmp_path / "empty-gerp"
    code, stdout, errors = _run_chain_cli([
        *args, "--annotations", "gerp", "--outdir", str(out),
        "--region", "chr1:800-900",
    ])  # fmt: skip
    assert code == 0, (stdout, errors)
    vcf = out / "chain_annotated.vcf.gz"
    assert _query(vcf) == []
    assert "##INFO=<ID=GERP," in _read_vcf_header(vcf)


def test_1291_chain_resumes_after_failed_child_and_invalidates_downstream(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, revel, sample = chain_case
    out = tmp_path / "resume"
    revel.write_text("not gzip", encoding="utf-8")
    base = [*args, "--outdir", str(out), "--keep-intermediates"]
    code, _, errors = _run_chain_cli([*base, "--annotations", "clinvar,revel"])
    assert code != 0
    assert "Annotation step 'revel' failed" in errors
    assert not (out / "chain_annotated.vcf.gz").exists()
    revisited = out / "chain_step_1_clinvar" / "clinvar_annotated.vcf.gz"
    original_mtime = revisited.stat().st_mtime_ns
    _tsv(revel, REVEL_HEADER, ["1 100 100 C T 0.9"])

    def rerun(annotations: str, *options: str) -> list[tuple[str, str]]:
        code, stdout, errors = _run_chain_cli(
            [*base, "--annotations", annotations, *options]
        )
        assert code == 0, (stdout, errors)
        return [
            (row["step"], row["action"])
            for row in json.loads(stdout)["details"]["steps"]
        ]

    assert rerun("clinvar,revel", "--threads", "2") == [
        ("clinvar:1", "skip"),
        ("revel:2", "run"),
    ]
    assert revisited.stat().st_mtime_ns == original_mtime
    final = out / "chain_annotated.vcf.gz"
    assert "snv:Pathogenic:0.9" in _query(final, "%ID:%CLNSIG:%REVEL\n")
    assert rerun("clinvar,revel", "--force-step", "clinvar") == [
        ("clinvar:1", "run"),
        ("revel:2", "run"),
    ]
    assert rerun("revel,clinvar") == [("revel:1", "run"), ("clinvar:2", "run")]

    with gzip.open(sample, "rt", encoding="utf-8") as f:
        text = f.read()
    fast_bgzip_index_text(Path(sample), text.replace("\tsnv\t", "\tchanged\t"))
    assert rerun("revel,clinvar") == [("revel:1", "run"), ("clinvar:2", "run")]
    assert "changed:Pathogenic:0.9" in _query(final, "%ID:%CLNSIG:%REVEL\n")


@pytest.mark.parametrize("broken", [False, True], ids=["missing", "corrupt"])
def test_1887_chain_skips_failed_middle_step_and_resumes(
    tmp_path: Path, chain_case: ChainCase, chain_inputs: Path, broken: bool
) -> None:
    args, revel, _ = chain_case
    gnomad = str(chain_inputs / "gnomad.vcf.gz")
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as config:
        config.write(f"gnomad_vcf_path = {json.dumps(gnomad)}\n")
    if broken:
        revel.write_text("not gzip", encoding="utf-8")
    out = tmp_path / "partial"
    invocation = [
        *args, "--annotations", "clinvar,revel,gnomad", "--outdir", str(out),
        "--region", "chr1:100-100", "--continue-on-error",
    ]  # fmt: skip
    code, stdout, errors = _run_chain_cli(invocation)
    assert code == 0, (stdout, errors)
    report = json.loads(stdout)
    manifest = json.loads(Path(report["manifest"]).read_text(encoding="utf-8"))
    assert manifest["status"] == "ok"
    assert manifest["metrics"]["annotations_applied"] == "clinvar,gnomad"
    assert manifest["metrics"]["annotations_failed"] == int(broken)
    assert manifest["metrics"]["annotations_skipped"] == int(not broken)
    warning_code = "annotation_failed" if broken else "annotation_skipped"
    (warning,) = [item for item in manifest["warnings"] if item["code"] == warning_code]
    assert warning["details"]["annotation"] == "revel"
    assert warning["details"]["step"] == "revel:2"
    assert warning["details"]["reason"]
    if broken:
        assert warning["details"]["stderr"]
    final = out / "chain_annotated.vcf.gz"
    assert _query(final, "%ID:%CLNSIG:%GNOMAD_AF\n") == ["snv:Pathogenic:0.01"]
    assert "REVEL=" not in _query(final)[0]

    _tsv(revel, REVEL_HEADER, ["1 100 100 C T 0.9"])
    code, stdout, errors = _run_chain_cli(invocation)
    assert code == 0, (stdout, errors)
    result = json.loads(stdout)
    steps = {step["step"]: step["action"] for step in result["details"]["steps"]}
    assert steps["clinvar:1"] == "skip"
    assert steps["revel:2"] == steps["gnomad:3"] == "run"
    assert not {warning_code, "annotation_failed"} & {
        item["code"] for item in result["warnings"]
    }
    assert _query(final, "%ID:%CLNSIG:%REVEL:%GNOMAD_AF\n") == [
        "snv:Pathogenic:0.9:0.01"
    ]


@pytest.mark.parametrize("track", ["regulatory", "gtex"])
def test_1887_missing_explicit_track_requires_best_effort(
    tmp_path: Path, revel_chain: list[str], track: str
) -> None:
    sample = _sample(tmp_path, ["100 snv A G . PASS . GT 0/1"], length=248956422)
    out = tmp_path / "explicit"
    command = [
        "annotate", "chain", "--ref", str(tmp_path), "--input", sample,
        "--annotations", f"{track},revel", "--outdir", str(out),
    ]  # fmt: skip
    assert [item.id for item in check_command(command)] == [track]
    assert not check_command([*command, "--continue-on-error"])
    invocation = [
        *revel_chain, "--input", sample, "--annotations", f"{track},revel",
        "--outdir", str(out),
    ]  # fmt: skip
    final = out / "chain_annotated.vcf.gz"
    code, _, _ = _run_chain_cli(invocation)
    assert code != 0
    assert not final.exists()
    code, stdout, errors = _run_chain_cli([*invocation, "--continue-on-error"])
    assert code == 0, (stdout, errors)
    manifest = json.loads(
        Path(json.loads(stdout)["manifest"]).read_text(encoding="utf-8")
    )
    (warning,) = [
        item for item in manifest["warnings"] if item["code"] == "annotation_skipped"
    ]
    assert warning["details"]["annotation"] == track
    assert "--download" in warning["details"]["reason"]
    assert manifest["metrics"]["annotations_applied"] == "revel"
    assert "snv:0.9" in _query(final, "%ID:%REVEL\n")
    assert not list(out.glob("chain_gtex*.tsv"))


def test_1887_best_effort_without_applied_annotations_fails(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, revel, _ = chain_case
    revel.write_text("not gzip", encoding="utf-8")
    out = tmp_path / "all-failed"
    code, stdout, errors = _run_chain_cli([
        *args, "--annotations", "revel", "--outdir", str(out), "--continue-on-error",
    ])  # fmt: skip
    assert code != 0, (stdout, errors)
    result = json.loads(stdout)
    assert result["status"] == "failed"
    assert result["metrics"]["annotations_failed"] == 1
    assert any(item["code"] == "annotation_failed" for item in result["warnings"])
    assert not (out / "chain_annotated.vcf.gz").exists()


def test_1887_partial_publish_cannot_replace_the_failed_track(
    tmp_path: Path, chain_case: ChainCase
) -> None:
    args, revel, _ = chain_case
    final = tmp_path / "chain_annotated.vcf.gz"
    final.write_bytes(b"damaged REVEL resource")
    config = tmp_path / "config.toml"
    config.write_text(
        config.read_text(encoding="utf-8").replace(
            json.dumps(str(revel)), json.dumps(str(final))
        ),
        encoding="utf-8",
    )
    code, _, errors = _run_chain_cli([
        *args, "--annotations", "clinvar,revel", "--outdir", str(tmp_path),
        "--continue-on-error",
    ])  # fmt: skip
    assert code == 2, errors
    assert final.read_bytes() == b"damaged REVEL resource"


def test_in_process_nested_main_preserves_parent_stop_checkpoints(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(state_directory_setting(tmp_path), encoding="utf-8")
    assert not stop.checkpoints_enabled()
    with stop.signal_handlers():
        assert stop.checkpoints_enabled()
        result = chain_mod.run_command(
            [
                sys.executable,
                "-m",
                "wgsextract_cli.main",
                "--config",
                str(config),
                "config",
            ],
            capture_output=True,
        )
        assert result.returncode == 0
        assert stop.checkpoints_enabled()
    assert not stop.checkpoints_enabled()
