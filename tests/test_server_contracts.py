"""Generated response contracts must describe actual server responses (#929)."""

import contextlib
import gzip
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Annotated, Any, TypedDict
from urllib.parse import quote
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator

from scripts import server_transport_typescript
from scripts.gen_server_openapi import build_openapi, render_typescript
from scripts.server_transport_typescript import (
    report_typescript,
    result_typescript,
    typescript_records,
)
from tests.cli_helpers import get_cli_command
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import (
    bgzip_index,
    needs_htslib,
    needs_tools,
    sam_to_bam,
    snp_sample,
    write_fasta,
)
from tests.server_contract_validation import (
    _response_schema_doc as _response_schema_doc,
)
from tests.server_contract_validation import (
    _response_validator as _response_validator,
)
from tests.server_contract_validation import validate as validate
from tests.server_helpers import Client, Mcp, _serve
from tests.tool_version_cache import install_tool_version_cache
from tests.yleaf_helpers import make_data
from wgsextract_cli.core.config import get_config_path, reload_settings, scoped_config
from wgsextract_cli.core.constants import BOOTSTRAP_VERSION
from wgsextract_cli.core.output_schema import Constraints
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.job_failure import advice_line
from wgsextract_cli.server.job_origin import origin_label
from wgsextract_cli.server.job_record import Job, save_record
from wgsextract_cli.server.openapi import openapi_document
from wgsextract_cli.server.operations import find, operations

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "src/wgsextract_cli/assets/schemas"


def _remove_tree_if_present(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_tool_version_cache(monkeypatch)
    yield


@pytest.fixture(scope="module")
def _snp_sample_template(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return snp_sample(tmp_path_factory.mktemp("contracts_snp_sample"))


def _copy_snp_sample(template: Any, dest: Path) -> Any:
    dest.mkdir(parents=True, exist_ok=True)
    for src in Path(template.bam).parent.iterdir():
        if src.is_file():
            shutil.copy2(src, dest / src.name)
    return type(template)(
        bam=str(dest / Path(template.bam).name),
        ref=str(dest / Path(template.ref).name),
    )


@pytest.fixture(scope="module")
def _indexed_sample_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    base = tmp_path_factory.mktemp("contracts_indexed_sample")
    ref = write_fasta(base / "ref.fa", {"chr1": "A" * 1000})
    bam = base / "sample.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:1000",
            "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        bam,
    )
    run_command(["samtools", "index", bam])
    return bam, ref


def _copy_indexed_sample(
    template: tuple[Path, Path],
    bam_dir: Path,
    ref_dest: Path,
) -> tuple[Path, Path]:
    src_bam, src_ref = template
    bam = bam_dir / "sample.bam"
    shutil.copy2(src_bam, bam)
    shutil.copy2(Path(f"{src_bam}.bai"), Path(f"{bam}.bai"))
    shutil.copy2(src_ref, ref_dest)
    shutil.copy2(Path(f"{src_ref}.fai"), Path(f"{ref_dest}.fai"))
    return bam, ref_dest


@pytest.fixture(scope="module")
def _yleaf_tables_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return make_data(tmp_path_factory.mktemp("contracts_yleaf_tables"))


@pytest.fixture(scope="module")
def _readonly_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path]]:
    """Module-scoped native ``wgsextractd`` for read-only discovery/schema/variant/estimate tests."""
    shared_root = tmp_path_factory.mktemp("contracts_readonly_daemon")
    cases_root = shared_root / "cases"
    cases_root.mkdir()
    shared_config = shared_root / "config.toml"
    shared_config.write_text(state_directory_setting(shared_root), encoding="utf-8")
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_tree_if_present, shared_root)
        with scoped_config(shared_config):
            client = stack.enter_context(_serve(shared_root, [cases_root]))
        yield client, cases_root


@pytest.fixture(scope="module")
def _offline_estimate_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path, dict[str, Path]]]:
    """Module-scoped offline native ``wgsextractd`` for read-only microarray /estimate tests."""
    shared_root = tmp_path_factory.mktemp("contracts_offline_estimate_daemon")
    cases_root = shared_root / "cases"
    cases_root.mkdir()
    fasta_dir = shared_root / "fastas"
    fasta_dir.mkdir()
    fastas = {
        assembly: write_fasta(
            fasta_dir / f"{assembly}.fa", {"chr1": "A" * 1000}, assembly=assembly
        )
        for assembly in ("CHM13v2.0", "GRCh37", "GRCh38")
    }
    shared_config = shared_root / "config.toml"
    shared_config.write_text(state_directory_setting(shared_root), encoding="utf-8")
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_tree_if_present, shared_root)
        with scoped_config(shared_config):
            client = stack.enter_context(
                _serve(shared_root, [cases_root], network="off")
            )
        yield client, cases_root, fastas


def _copy_fasta(src: Path, dest: Path) -> Path:
    shutil.copy2(src, dest)
    shutil.copy2(Path(f"{src}.fai"), Path(f"{dest}.fai"))
    src_dict = src.with_suffix(".dict")
    if src_dict.is_file():
        shutil.copy2(src_dict, dest.with_suffix(".dict"))
    return dest


@pytest.fixture(scope="module")
def _configured_outside_ref_daemon(
    tmp_path_factory: pytest.TempPathFactory,
    _indexed_sample_template: tuple[Path, Path],
) -> Iterator[tuple[Client, Path, Path]]:
    """Module-scoped native ``wgsextractd`` whose configured reference lives outside ``allowed``."""
    shared_root = tmp_path_factory.mktemp("contracts_outside_ref_daemon")
    allowed = shared_root / "allowed"
    allowed.mkdir()
    _, src_ref = _indexed_sample_template
    ref = _copy_fasta(src_ref, shared_root / "configured.fa")
    shared_config = shared_root / "config.toml"
    shared_config.write_text(
        state_directory_setting(shared_root)
        + f"reference_fasta = {json.dumps(str(ref))}\n",
        encoding="utf-8",
    )
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_tree_if_present, shared_root)
        with scoped_config(shared_config):
            client = stack.enter_context(_serve(shared_root, [allowed]))
        yield client, allowed, ref


_SAVED_FAILURE_CASES = (
    (
        "ancestry/relate",
        "missing_dependency",
        "Missing required optional tool(s): somalier. Run: /fixture/pixi install",
        "missing_tool",
    ),
    (
        "lineage/y",
        "failure",
        "Yleaf could not predict: no Y-chromosome markers matched.",
        "no_y_markers",
    ),
    (
        "health/pgs",
        "failure",
        "The worker exited (-15) without a result.",
        "interrupted",
    ),
)


@pytest.fixture(scope="module")
def _saved_failures_daemon(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Client]:
    """Module-scoped native ``wgsextractd`` preloaded with saved failed job records."""
    shared_root = tmp_path_factory.mktemp("contracts_saved_failures_daemon")
    directory = shared_root / "state" / "jobs"
    directory.mkdir(parents=True)
    for op, kind, message, reason in _SAVED_FAILURE_CASES:
        job = Job(
            id=f"saved-failure-{reason.replace('_', '-')}",
            op=op,
            kind="job",
            params={},
            status="failed",
            error={"kind": kind, "message": message},
        )
        save_record(directory, job.record())
    shared_config = shared_root / "config.toml"
    shared_config.write_text(state_directory_setting(shared_root), encoding="utf-8")
    with contextlib.ExitStack() as stack:
        stack.callback(_remove_tree_if_present, shared_root)
        with scoped_config(shared_config):
            client = stack.enter_context(_serve(shared_root, [shared_root]))
        yield client


def test_2009_job_command_uses_worker_arguments_and_survives_restart(
    tmp_path: Path,
) -> None:
    reads = tmp_path / "Élodie O'Brien $sample.fastq"
    reads.write_text("@read1\nACTG\n+\nIIII\n", encoding="utf-8")
    opt_in = {"X-WGSE-Job-Invocation": "1", "X-WGSE-Job-Inputs": "1"}
    params = {"input": str(reads), "network": "off"}
    with _serve(tmp_path, [tmp_path], max_jobs=2) as client:
        invalid = quote(json.dumps({"surface": "elsewhere"}))
        assert (
            client.request(
                "POST", "/ops/inspect", params, headers={"X-WGSE-Origin": invalid}
            )[0]
            == 400
        )
        # #2009 review: a name only labels the job. An unsafe one is dropped, and
        # one newer than this Python's Unicode tables (U+1FAE9) doesn't block it.
        labels = {
            "surface": "person",
            "people": ["Header\ninjection", "Ana \U0001fae9"],
        }
        origin = {"surface": "person", "people": ["Élodie Example"]}
        with ThreadPoolExecutor(max_workers=2) as pool:
            labelled_fut = pool.submit(
                client.request,
                "POST",
                "/ops/inspect?wait=10",
                params,
                headers={
                    "X-WGSE-Origin": quote(json.dumps(labels, ensure_ascii=False))
                },
            )
            job_fut = pool.submit(
                client.request,
                "POST",
                "/ops/inspect?wait=10",
                params,
                headers={
                    "X-WGSE-Origin": quote(json.dumps(origin, ensure_ascii=False))
                },
            )
            labelled_status, labelled = labelled_fut.result()
            status, job = job_fut.result()
        assert (labelled_status, labelled["status"]) == (200, "succeeded")
        _, labelled = client.request("GET", f"/jobs/{labelled['id']}", headers=opt_in)
        assert labelled["origin"] == {"surface": "person", "people": ["Ana \U0001fae9"]}
        assert (status, job["status"]) == (200, "succeeded")
        path = f"/jobs/{job['id']}"
        assert "invocation" not in client.request("GET", f"{path}?full=1")[1]
        status, recorded = client.request("GET", path, headers=opt_in)
        assert status == 200
        validate(recorded, "Job")
        assert recorded["origin"] == origin
        assert recorded["inputs"]["paths"] == [str(reads)]
        assert client.request("GET", path)[1]["origin"] == {"surface": "person"}
        assert not any("invocation" in event for event in client.events(job["id"]))
        invocation = recorded["invocation"]
        log = client.request("GET", f"{path}/log?tail=0")[1]
        assert log.startswith(f"Job: {job['id']}\nOperation:")
        assert "Origin: person" in log
        assert "Library context: Élodie Example" in log
        assert f"Input: {reads}" in log
        assert f"Command: {invocation['command']}" in log
        assert str(reads.resolve()) in invocation["argv"]
        if os.name == "nt":
            assert invocation["shell"] == "powershell"
            assert "O''Brien $sample.fastq" in invocation["command"]
        else:
            assert shlex.split(invocation["command"]) == invocation["argv"]

    def _run_replay() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*get_cli_command(), "--json", *invocation["argv"][1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        replay_fut = pool.submit(_run_replay)
        with _serve(tmp_path, [tmp_path]) as client:
            _, saved = client.request("GET", path, headers=opt_in)
            assert saved["invocation"] == invocation
            assert saved["origin"] == origin
        replay = replay_fut.result()
    assert replay.returncode == 0, replay.stderr
    assert json.loads(replay.stdout)["metrics"] == job["result"]["metrics"]


@pytest.mark.xdist_group("contracts_saved_failures_daemon")
@pytest.mark.parametrize(
    ("op", "kind", "message", "reason"),
    _SAVED_FAILURE_CASES,
)
def test_2009_saved_job_failures_have_guidance_and_preserve_details(
    _saved_failures_daemon: Client, op: str, kind: str, message: str, reason: str
) -> None:
    del op, kind
    status, result = _saved_failures_daemon.request("GET", "/jobs?detail=1")
    assert status == 200
    validate(result, "DetailedJobs")
    assert len(result["jobs"]) == len(_SAVED_FAILURE_CASES)
    expected_id = f"saved-failure-{reason.replace('_', '-')}"
    listed = next(item for item in result["jobs"] if item["id"] == expected_id)
    assert listed["failure"]["reason"] == reason
    if reason == "missing_tool":
        assert listed["failure"]["tools"] == ["somalier"]
    assert listed["error"]["message"] == message


def test_2444_server_fallback_messages_use_new_page_names() -> None:
    assert advice_line({"reason": "missing_tool", "tools": ["somalier"]}) == (
        "Missing programs: somalier. Install the missing programs in Installed programs, then run again."
    )
    assert advice_line({"reason": "missing_tool"}) == (
        "A required program is missing. Install the missing programs in Installed programs, then run again."
    )
    tools_job = Job(
        id="from-tasks",
        op="lineage/y",
        kind="job",
        params={},
        origin={"surface": "tools"},
    )
    assert origin_label(tools_job) == "From Tasks → Y haplogroup"
    deps_job = Job(
        id="deps-check",
        op="tools/list",
        kind="query",
        params={},
        origin={"surface": "automatic"},
    )
    assert origin_label(deps_job) == "Automatic: Installed programs check"


def test_1992_library_reports_declared_kit_and_vcf_caller_header_facts(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "Person"
    sample.mkdir()
    kit = sample / "test.raw.gz"
    kit.write_bytes(
        gzip.compress(
            b"# 23andMe array version: v5, build 37 (GRCh37)\n"
            b"# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t10\tAA\n"
        )
    )
    calls = sample / "calls.vcf"
    sites = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    calls.write_text(
        f'##fileformat=VCFv4.2\n##DeepVariant_version="1.6"\n{sites}', encoding="utf-8"
    )
    with _serve(tmp_path, [tmp_path]) as client:
        status, library = client.request("GET", "/library")
        assert status == 200
        validate(library, "Library")
        files = {f["name"]: f for p in library["people"] for f in p["files"]}
        assert (files[kit.name]["kit"], files[kit.name]["build"]) == (
            "23andMe v5",
            "GRCh37",
        )
        assert files[calls.name]["caller"] == "DeepVariant 1.6"

        calls.write_text(
            f"##fileformat=VCFv4.2\n##source=unknown\n{sites}", encoding="utf-8"
        )
        _, updated = client.request("GET", "/library")
        changed = next(
            f for p in updated["people"] for f in p["files"] if f["name"] == calls.name
        )
        assert "caller" not in changed


def test_find_loads_only_the_requested_api_group() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from wgsextract_cli.server.operations import find

op = find("/inspect/build/")
assert op.name == "inspect/build"
assert "wgsextract_cli.api.inspect" in sys.modules
assert "wgsextract_cli.api.vcf" not in sys.modules
assert "wgsextract_cli.api._public" not in sys.modules
""",
        ],
        cwd=ROOT,
        check=True,
    )


def test_find_resolves_every_operation_in_the_catalog() -> None:
    for name, operation in operations().items():
        assert find(name) == operation


def test_operations_declare_whether_sample_selects_input_or_labels_output() -> None:
    unclassified = [
        op.name
        for op in operations().values()
        for field in op.fields()
        if field.name == "sample"
        and field.spec.sample_role not in {"input_selector", "output_label"}
    ]
    assert not unclassified, f"Declare a sample_role for: {', '.join(unclassified)}"


@needs_htslib
@pytest.mark.parametrize("configured", [False, True])
def test_2608_guided_lineage_isolates_reports_under_the_effective_output_directory(
    tmp_path: Path,
    _yleaf_tables_template: Path,
    configured: bool,
) -> None:
    tables = tmp_path / "tables"
    shutil.copytree(_yleaf_tables_template, tables)
    vcf = tmp_path / "kit.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##reference=GRCh38.fa\n"
        "##contig=<ID=chrY,length=57227415>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit\n"
        + "".join(
            f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
            for pos, gt in ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0))
        ),
        encoding="utf-8",
    )
    input_file = bgzip_index(vcf)
    config = tmp_path / "config.toml"
    output = tmp_path / ("configured" if configured else "WGSEv6")
    config.write_text(
        state_directory_setting(tmp_path)
        + (f"output_directory = {json.dumps(str(output))}\n" if configured else ""),
        encoding="utf-8",
    )
    reports = []
    with scoped_config(config), _serve(tmp_path, [tmp_path], max_jobs=2) as client:
        job_ids = [str(uuid4()), str(uuid4())]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    client.request,
                    "POST",
                    "/ops/lineage/y?wait=30&full=1",
                    {
                        "input": input_file,
                        "download": False,
                        "tree_file": str(tables / "tree.json"),
                        "pos_file": str(tables / "hg38/new_positions.txt"),
                        "no_ref_inference": True,
                    },
                    headers={
                        "X-WGSE-Origin": '{"surface":"guided"}',
                        "X-WGSE-Job-ID": job_id,
                    },
                )
                for job_id in job_ids
            ]
            results = [
                (job_id, fut.result())
                for job_id, fut in zip(job_ids, futures, strict=True)
            ]
        for job_id, (status, job) in results:
            assert status == 200 and job["status"] == "succeeded", job
            assert job["result"]["metrics"]["haplogroup"] == "R1b1"
            report = next(
                Path(item["path"])
                for item in job["result"]["outputs"]
                if item["role"] == "haplogroup_report"
            )
            assert report.parent == output / f"ancestry-{job_id}" / "yleaf"
            reports.append(report)
    first, second = reports
    assert first.name == second.name
    assert first.is_file() and second.is_file()


@needs_htslib
def test_person_page_lineage_y_for_two_people_preserves_both_saved_results(
    tmp_path: Path,
    _yleaf_tables_template: Path,
) -> None:
    tables = tmp_path / "tables"
    shutil.copytree(_yleaf_tables_template, tables)
    byron_vcf = tmp_path / "byron.vcf"
    ken_vcf = tmp_path / "ken.vcf"
    for path, sample_name, gts in (
        (
            byron_vcf,
            "byron",
            ((100, 1), (110, 1), (120, 1), (130, 1), (140, 0), (150, 0)),
        ),
        (ken_vcf, "ken", ((100, 1), (110, 1), (120, 0), (130, 0), (140, 0), (150, 0))),
    ):
        path.write_text(
            "##fileformat=VCFv4.2\n"
            "##reference=GRCh38.fa\n"
            "##contig=<ID=chrY,length=57227415>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
            + "".join(
                f"chrY\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT:DP\t{gt}:20\n"
                for pos, gt in gts
            ),
            encoding="utf-8",
        )
    byron_input = bgzip_index(byron_vcf)
    ken_input = bgzip_index(ken_vcf)
    output = tmp_path / "output"
    output.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"output_directory = {json.dumps(str(output))}\n",
        encoding="utf-8",
    )
    common_params = {
        "download": False,
        "tree_file": str(tables / "tree.json"),
        "pos_file": str(tables / "hg38/new_positions.txt"),
        "no_ref_inference": True,
    }

    with scoped_config(config), _serve(tmp_path, [tmp_path], max_jobs=2) as client:
        byron_id = str(uuid4())
        status, byron_job = client.request(
            "POST",
            "/ops/lineage/y?wait=30&full=1",
            {"input": byron_input, **common_params},
            headers={
                "X-WGSE-Origin": quote(
                    json.dumps({"surface": "person", "people": ["Byron"]})
                ),
                "X-WGSE-Job-ID": byron_id,
            },
        )
        assert status == 200 and byron_job["status"] == "succeeded", byron_job
        byron_report = next(
            Path(item["path"])
            for item in byron_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert byron_report.parent == output / f"ancestry-{byron_id}" / "yleaf"
        byron_bytes = byron_report.read_bytes()

        ken_id = str(uuid4())
        explicit_out = tmp_path / "explicit-y"
        explicit_out.mkdir()
        with ThreadPoolExecutor(max_workers=2) as pool:
            ken_fut = pool.submit(
                client.request,
                "POST",
                "/ops/lineage/y?wait=30&full=1",
                {"input": ken_input, **common_params},
                headers={
                    "X-WGSE-Origin": quote(
                        json.dumps({"surface": "person", "people": ["Ken"]})
                    ),
                    "X-WGSE-Job-ID": ken_id,
                },
            )
            api_fut = pool.submit(
                client.request,
                "POST",
                "/ops/lineage/y?wait=30&full=1",
                {"input": ken_input, **common_params},
            )
            status, ken_job = ken_fut.result()
            api_status, api_job = api_fut.result()

        assert status == 200 and ken_job["status"] == "succeeded", ken_job
        ken_report = next(
            Path(item["path"])
            for item in ken_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert ken_report.parent == output / f"ancestry-{ken_id}" / "yleaf"
        assert byron_report != ken_report
        assert byron_report.read_bytes() == byron_bytes

        # Also verify API submission without X-WGSE-Job-ID or X-WGSE-Origin isolates outputs.
        assert api_status == 200 and api_job["status"] == "succeeded", api_job
        api_report = next(
            Path(item["path"])
            for item in api_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert api_report.parent == output / f"ancestry-{api_job['id']}" / "yleaf"
        assert byron_report.read_bytes() == byron_bytes

        # Both people's saved paternal results must remain visible via /jobs?source=...
        status, byron_saved = client.request(
            "GET", f"/jobs?source={quote(str(byron_input))}"
        )
        assert status == 200, byron_saved
        assert any(
            row["id"] == byron_id and row["op"] == "lineage/y"
            for row in byron_saved["jobs"]
        ), byron_saved

        status, ken_saved = client.request(
            "GET", f"/jobs?source={quote(str(ken_input))}"
        )
        assert status == 200, ken_saved
        assert any(
            row["op"] == "lineage/y" and row["id"] in {ken_id, api_job["id"]}
            for row in ken_saved["jobs"]
        ), ken_saved

        # Headerless /estimate for an always-isolated op previews an isolated child directory
        # and preserves explicit outdir when given.
        status, est = client.request(
            "POST",
            "/estimate",
            {"op": "lineage/y", "params": {"input": byron_input, **common_params}},
        )
        assert status == 200 and est["ready"] is True, est
        est_outdir = Path(est["params"]["outdir"])
        assert est_outdir.parent == output and est_outdir.name.startswith("ancestry-")

        status, est_explicit = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/y",
                "params": {
                    "input": byron_input,
                    "outdir": str(explicit_out),
                    **common_params,
                },
            },
        )
        assert status == 200 and est_explicit["ready"] is True, est_explicit
        assert Path(est_explicit["params"]["outdir"]) == explicit_out

        # Fresh rerun of Byron's job gets a new isolated folder and leaves Byron's original report untouched.
        # Run alongside the explicit caller-chosen outdir job to save a full worker round-trip.
        explicit_id = str(uuid4())
        chosen_dir = tmp_path / "chosen" / f"ancestry-{explicit_id}"
        chosen_dir.mkdir(parents=True)

        def _rerun_and_wait(
            job_id: str,
        ) -> tuple[int, dict[str, Any], int, dict[str, Any]]:
            st_start, started = client.request(
                "POST", f"/jobs/{job_id}/rerun", {"resume": False}
            )
            if st_start != 202:
                return st_start, started, st_start, started
            st_done, done = client.request(
                "GET", f"/jobs/{started['id']}?wait=30&full=1"
            )
            return st_start, started, st_done, done

        with ThreadPoolExecutor(max_workers=2) as pool:
            rerun_fut = pool.submit(_rerun_and_wait, byron_id)
            explicit_fut = pool.submit(
                client.request,
                "POST",
                "/ops/lineage/y?wait=30&full=1",
                {
                    "input": byron_input,
                    "outdir": str(chosen_dir),
                    **common_params,
                },
                headers={"X-WGSE-Job-ID": explicit_id},
            )
            rerun_start_status, rerun_started, rerun_done_status, rerun_job = (
                rerun_fut.result()
            )
            explicit_status, explicit_job = explicit_fut.result()

        assert rerun_start_status == 202, rerun_started
        rerun_id = rerun_started["id"]
        assert rerun_id != byron_id
        assert rerun_done_status == 200 and rerun_job["status"] == "succeeded", (
            rerun_job
        )
        rerun_report = next(
            Path(item["path"])
            for item in rerun_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert rerun_report.parent == output / f"ancestry-{rerun_id}" / "yleaf"
        assert rerun_report != byron_report
        assert byron_report.read_bytes() == byron_bytes

        # Explicit caller-chosen outdir (even if named ancestry-<id>) is preserved verbatim on fresh rerun.
        assert explicit_status == 200 and explicit_job["status"] == "succeeded", (
            explicit_job
        )
        status, explicit_rerun_started = client.request(
            "POST", f"/jobs/{explicit_id}/rerun", {"resume": False}
        )
        assert status == 202, explicit_rerun_started
        status, explicit_rerun = client.request(
            "GET", f"/jobs/{explicit_rerun_started['id']}?wait=30&full=1"
        )
        assert status == 200 and explicit_rerun["status"] == "succeeded", explicit_rerun
        assert Path(explicit_rerun["params"]["outdir"]) == chosen_dir


@needs_htslib
def test_person_page_lineage_mt_for_two_people_preserves_both_saved_results(
    tmp_path: Path,
) -> None:
    fake_hg = tmp_path / "fake_haplogrep.py"
    fake_hg.write_text(
        "import gzip, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "if not argv:\n"
        "    print('Haplogrep 3 3.2.2')\n"
        "    sys.exit(0)\n"
        "vcf_in = argv[argv.index('--in') + 1]\n"
        "out_path = argv[argv.index('--out') + 1]\n"
        "sample = 'unknown'\n"
        "with gzip.open(vcf_in, 'rt', encoding='utf-8') as f:\n"
        "    for line in f:\n"
        "        if line.startswith('#CHROM'):\n"
        "            sample = line.rstrip('\\n').split('\\t')[-1]\n"
        "            break\n"
        "hg = 'H1c' if sample == 'byron' else 'K1a1b1a'\n"
        "Path(out_path).write_text(\n"
        '    \'"SampleID"\\t"Range"\\t"Haplogroup"\\t"Rank"\\t"Quality"\\n\'\n'
        '    f\'"{sample}"\\t"1-16569"\\t"{hg}"\\t"1"\\t"0.95"\\n\',\n'
        "    encoding='utf-8',\n"
        ")\n",
        encoding="utf-8",
    )
    from tests.fake_tool_launchers import python_tool

    wrapper = python_tool(
        tmp_path, "fake_haplogrep", fake_hg.read_text(encoding="utf-8")
    )

    byron_vcf = tmp_path / "byron_mt.vcf"
    ladan_vcf = tmp_path / "ladan_mt.vcf"
    for path, sample_name in ((byron_vcf, "byron"), (ladan_vcf, "ladan")):
        path.write_text(
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chrM,length=16569>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
            "chrM\t73\t.\tA\tG\t50\tPASS\t.\tGT\t1\n"
            "chrM\t263\t.\tA\tG\t50\tPASS\t.\tGT\t1\n",
            encoding="utf-8",
        )
    byron_input = bgzip_index(byron_vcf)
    ladan_input = bgzip_index(ladan_vcf)
    output = tmp_path / "output"
    output.mkdir()
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"output_directory = {json.dumps(str(output))}\n"
        f"haplogrep_executable = {json.dumps(str(wrapper))}\n",
        encoding="utf-8",
    )
    worker_patch = (
        "from wgsextract_cli.commands import lineage\n"
        "from wgsextract_cli.core.haplogrep_trees import tree_location\n"
        "from wgsextract_cli.server.worker import main\n"
        "lineage.ensure_tree = tree_location\n"
        "lineage.java_local_path = str\n"
        "raise SystemExit(main())\n"
    )
    worker_cmd = [sys.executable, "-c", worker_patch]

    with (
        scoped_config(config),
        _serve(tmp_path, [tmp_path], worker_command=worker_cmd) as client,
    ):
        byron_id = str(uuid4())
        status, byron_job = client.request(
            "POST",
            "/ops/lineage/mt?wait=30&full=1",
            {"input": byron_input, "download": False},
            headers={
                "X-WGSE-Origin": quote(
                    json.dumps({"surface": "person", "people": ["Byron"]})
                ),
                "X-WGSE-Job-ID": byron_id,
            },
        )
        assert status == 200 and byron_job["status"] == "succeeded", byron_job
        assert byron_job["result"]["metrics"]["haplogroup"] == "H1c"
        byron_report = next(
            Path(item["path"])
            for item in byron_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert byron_report == output / f"ancestry-{byron_id}" / "haplogrep_results.txt"

        ladan_id = str(uuid4())
        status, ladan_job = client.request(
            "POST",
            "/ops/lineage/mt?wait=30&full=1",
            {"input": ladan_input, "download": False},
            headers={
                "X-WGSE-Origin": quote(
                    json.dumps({"surface": "person", "people": ["Ladan"]})
                ),
                "X-WGSE-Job-ID": ladan_id,
            },
        )
        assert status == 200 and ladan_job["status"] == "succeeded", ladan_job
        assert ladan_job["result"]["metrics"]["haplogroup"] == "K1a1b1a"
        ladan_report = next(
            Path(item["path"])
            for item in ladan_job["result"]["outputs"]
            if item["role"] == "haplogroup_report"
        )
        assert ladan_report == output / f"ancestry-{ladan_id}" / "haplogrep_results.txt"
        assert byron_report != ladan_report
        assert '"H1c"' in byron_report.read_text(encoding="utf-8")
        assert '"K1a1b1a"' in ladan_report.read_text(encoding="utf-8")

        status, byron_saved = client.request(
            "GET", f"/jobs?source={quote(str(byron_input))}"
        )
        assert status == 200, byron_saved
        assert any(
            row["id"] == byron_id and row["op"] == "lineage/mt"
            for row in byron_saved["jobs"]
        ), byron_saved

        status, ladan_saved = client.request(
            "GET", f"/jobs?source={quote(str(ladan_input))}"
        )
        assert status == 200, ladan_saved
        assert any(
            row["id"] == ladan_id and row["op"] == "lineage/mt"
            for row in ladan_saved["jobs"]
        ), ladan_saved


@pytest.mark.parametrize("nested", [False, True])
def test_929_duplicate_writer_names_cannot_silently_merge_typescript_records(
    nested: bool,
) -> None:
    class First(TypedDict):
        value: str

    class Second(TypedDict):
        other: int

    class Document(TypedDict):
        first: First
        second: Second

    with pytest.raises(TypeError, match="Duplicate"):
        if nested:
            typescript_records(
                {Document: "Document"}, names={First: "Repeated", Second: "Repeated"}
            )
        else:
            typescript_records({First: "Repeated", Second: "Repeated"})


def test_929_unsupported_writer_metadata_is_not_silently_discarded() -> None:
    class Document(TypedDict):
        value: Annotated[str, "unsupported-metadata"]

    with pytest.raises(TypeError, match="Unsupported"):
        typescript_records({Document: "Document"})


def test_929_empty_writer_enum_does_not_emit_invalid_typescript() -> None:
    class Document(TypedDict):
        value: Annotated[str, Constraints(enum=())]

    with pytest.raises(TypeError, match="at least one"):
        typescript_records({Document: "Document"})


@needs_htslib
@pytest.mark.parametrize(
    ("problem", "code", "repair"),
    [
        ("index", "index_missing", "reads/index"),
        ("reference", "reference_missing", "ref/list"),
    ],
)
def test_2003_failed_calls_report_allowlisted_repair_without_running_it(
    tmp_path: Path,
    _snp_sample_template: Any,
    problem: str,
    code: str,
    repair: str,
) -> None:
    sample = _copy_snp_sample(_snp_sample_template, tmp_path / "input")
    index = Path(f"{sample.bam}.bai")
    if problem == "index":
        index.unlink()
    request = {
        "input": sample.bam,
        "ref": sample.ref if problem == "index" else str(tmp_path / "missing.fa"),
        "outdir": str(tmp_path / "output"),
        "region": "chr1:500-2500",
        "threads": 1,
    }
    with _serve(tmp_path, [tmp_path]) as client:
        status, job = client.request("POST", "/ops/call/small?wait=30", request)
        assert (status, job["status"]) == (200, "failed")
        status, result = client.request("GET", f"/jobs/{job['id']}")
        assert status == 200
        error = result["error"]
        validate(error, "JobError")
        assert (error["code"], error["repair_op"]) == (code, repair)
        path, params = (
            (sample.bam, {"input": sample.bam})
            if problem == "index"
            else (request["ref"], {})
        )
        assert error["repair"] == {"op": repair, "path": path, "params": params}
        status, listing = client.request("GET", "/jobs?detail=1&status=failed")
        assert status == 200
        validate(listing, "DetailedJobs")
        [failed] = listing["jobs"]
        assert failed["id"] == job["id"]
        assert failed["error"]["repair_op"] == repair
        assert failed["error"]["repair"] == error["repair"]
        assert result["result"]["error"]["code"] == code
        assert "repair_op" not in result["result"]["error"]
        assert "repair" not in result["result"]["error"]
        assert client.request("GET", f"/ops/{repair}")[0] == 200
        assert len(client.request("GET", "/jobs")[1]["jobs"]) == 1
        if problem == "index":
            assert not index.exists()


@needs_htslib
def test_2003_failed_analysis_repairs_the_variant_not_the_primary_alignment(
    tmp_path: Path, _snp_sample_template: Any
) -> None:
    sample = _copy_snp_sample(_snp_sample_template, tmp_path / "input")
    plain = tmp_path / "variants.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=5000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t2\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    variants = bgzip_index(plain)
    index = Path(f"{variants}.tbi")
    index.write_bytes(b"not an index")
    with _serve(tmp_path, [tmp_path]) as client:
        status, job = client.request(
            "POST",
            "/ops/workflow/run?wait=30",
            {
                "input": sample.bam,
                "vcf_inputs": [variants],
                "outdir": str(tmp_path / "output"),
            },
        )
        assert (status, job["status"]) == (200, "failed")
        _, record = client.request("GET", f"/jobs/{job['id']}")
        assert record["error"]["code"] == "index_mismatch"
        assert record["error"]["repair"] == {
            "op": "vcf/index",
            "path": variants,
            "params": {"input": variants},
        }
        assert index.read_bytes() == b"not an index"


def test_929_checked_in_response_and_writer_schemas_do_not_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, generate in (
        ("result-records", result_typescript),
        ("report-records", report_typescript),
    ):
        assert (ROOT / f"gui/app/shared/generated/{name}.ts").read_text(
            encoding="utf-8"
        ) == generate()
    script = ROOT / "scripts/gen_server_contracts.py"
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(
        sys.modules,
        "server_transport_typescript",
        server_transport_typescript,
    )
    spec = importlib.util.spec_from_file_location("gen_server_contracts", script)
    assert spec is not None and spec.loader is not None
    gen_server_contracts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen_server_contracts)
    for path, expected in gen_server_contracts.artifacts().items():
        assert path.read_text(encoding="utf-8") == expected, path


def test_1537_generated_openapi_matches_runtime_and_resolves_refs(
    tmp_path: Path,
) -> None:
    asset = tmp_path / "wgsextract.server.openapi.json"
    build_openapi(asset)
    document = json.loads(asset.read_text(encoding="utf-8"))
    assert document == openapi_document()
    components = document["components"]["schemas"]
    for schema in components.values():
        Draft202012Validator.check_schema(schema)

    def check_refs(value: object) -> None:
        if isinstance(value, dict):
            if "$ref" in value:
                prefix = "#/components/schemas/"
                assert value["$ref"].startswith(prefix)
                assert value["$ref"].removeprefix(prefix) in components
            for item in value.values():
                check_refs(item)
        elif isinstance(value, list):
            for item in value:
                check_refs(item)

    check_refs(document)


def test_1537_gui_transport_follows_openapi_response_fields(tmp_path: Path) -> None:
    asset = tmp_path / "wgsextract.server.openapi.json"
    transport = tmp_path / "server-transport.ts"
    build_openapi(asset, gui_types=transport)
    baseline = transport.read_text(encoding="utf-8")
    assert "export interface Job {" in baseline
    assert "export interface MicroarrayMakeParams" not in baseline

    document = json.loads(asset.read_text(encoding="utf-8"))
    document["components"]["schemas"]["Job"]["properties"]["reviewed"] = {
        "type": "boolean"
    }
    assert "reviewed" not in baseline
    assert "reviewed?: boolean;" in render_typescript(document)


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_2006_served_realign_schema_groups_fields_without_changing_validation(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, _ = _readonly_daemon
    status, payload = client.request("GET", "/ops/reads/realign")
    assert status == 200
    schema = payload["params"]
    assert [group["id"] for group in schema["x-ui-groups"]][:3] == [
        "essentials",
        "aligner",
        "resources",
    ]
    assert schema["properties"]["aligner"]["x-ui-group"] == "aligner"
    assert schema["properties"]["prefer_native_gpu"]["x-ui-advanced"] is True
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"input": "/example/a.bam"})
    assert not validator.is_valid({"input": "/example/a.bam", "aligner": "unknown"})
    assert not validator.is_valid({"aligner": "auto"})


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_2062_served_schema_preserves_directory_inputs(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, _ = _readonly_daemon
    for op, field, kind in (
        ("workflow/batch", "directory", "directory"),
        ("health/callability", "ref", "directory"),
        ("reads/align", "r1", "file"),
    ):
        status, payload = client.request("GET", f"/ops/{op}")
        assert status == 200
        prop = payload["params"]["properties"][field]
        assert prop["format"] == "path"
        assert prop["x-ui-path-kind"] == kind


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_2062_served_schema_identifies_exclusive_inputs_not_companions(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, _ = _readonly_daemon
    for op, choices in (
        (
            "call/impute",
            [[["input"], ["vcf_input", "sample"], ["raw_input", "build"]]],
        ),
        ("qc/coverage", [[["with_bins"], ["bins"], ["by"]]]),
        ("call/phase", None),
    ):
        status, payload = client.request("GET", f"/ops/{op}")
        assert status == 200
        assert payload["params"].get("x-ui-input-alternatives") == choices


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_2074_served_schemas_advertise_every_declared_exclusive_group(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, _ = _readonly_daemon
    for name, operation in operations().items():
        fields = operation.fields()
        keys = {field.spec.exclusive for field in fields if field.spec.exclusive}
        groups = {
            frozenset((field.name,) for field in fields if field.spec.exclusive == key)
            for key in keys
        }
        expected = {group for group in groups if len(group) > 1}
        if not expected:
            continue
        status, payload = client.request("GET", f"/ops/{name}")
        assert status == 200
        actual = {
            frozenset(map(tuple, choices))
            for choices in payload["params"].get("x-ui-input-alternatives", [])
        }
        assert expected <= actual, name


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_1996_compute_capabilities_require_auth_and_only_expose_capabilities(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, _ = _readonly_daemon
    assert client.request("GET", "/system", token=None)[0] == 401
    status, body = client.request("GET", "/system")
    assert status == 200
    validate(body, "Capabilities")
    assert set(body) == {"architecture", "logical_cpus", "memory_bytes", "gpu"}


@needs_tools("samtools")
def test_1998_stat_estimate_checks_inputs_without_preparing_output_or_job(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    reads = allowed / "sample.bam"
    sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:unsorted",
            "@SQ\tSN:1\tLN:1000",
            "later\t0\t1\t20\t60\t4M\t*\t0\t0\tACGT\tIIII",
            "earlier\t0\t1\t10\t60\t4M\t*\t0\t0\tACGT\tIIII",
        ],
        reads,
    )
    out = allowed / "new-output"
    params = {"input": str(reads), "outdir": str(out), "threads": 1}
    body = {"op": "reads/sort", "params": params}
    with _serve(tmp_path, [allowed]) as client:
        assert client.request("POST", "/estimate", body, token=None)[0] == 401
        status, estimate = client.request("POST", "/estimate", body)
        assert status == 200
        validate(estimate, "Estimate")
        assert "retains_combined_kit" not in estimate
        assert estimate["ready"] and estimate["steps"]
        assert estimate["output_bytes"] > 0 and estimate["temp_bytes"] > 0
        assert estimate["memory_bytes"] > 0
        assert estimate["threads"] == 1
        assert estimate["disk"][0]["paths"] == [str(out)]
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not out.exists()
        status, job = client.request("POST", "/ops/reads/sort?wait=60", params)
        assert (status, job["status"]) == (200, "succeeded"), job
        assert (out / "sample_sorted.bam").is_file()
        params["input"] = str(tmp_path / "outside.bam")
        assert client.request("POST", "/estimate", body)[1]["error"]["code"] == (
            "path_not_allowed"
        )
        body["op"] = "reads/unindex"
        body["params"] = {"input": str(reads)}
        assert client.request("POST", "/estimate", body)[1]["error"]["code"] == (
            "destructive"
        )

    with _serve(tmp_path, [allowed], allow_destructive=True) as client:
        status, review = client.request("POST", "/estimate", body)
        assert status == 200 and review["ready"], review
        validate(review, "Estimate")
        assert "sample.bam.bai" in review["removal_targets"]


def _microarray_estimate(
    client: Client, source: Path | str, **params: object
) -> dict[str, Any]:
    status, estimate = client.request(
        "POST",
        "/estimate",
        {"op": "microarray/make", "params": {"input": str(source), **params}},
    )
    assert status == 200 and isinstance(estimate, dict), estimate
    validate(estimate, "Estimate")
    return estimate


@needs_tools("samtools")
@pytest.mark.xdist_group("contracts_offline_estimate_daemon")
@pytest.mark.parametrize(
    ("assembly", "expected"),
    [("CHM13v2.0", True), ("GRCh37", False), ("GRCh38", False)],
)
def test_2526_microarray_estimates_saved_combinedkit_with_aadr(
    _offline_estimate_daemon: tuple[Client, Path, dict[str, Path]],
    assembly: str,
    expected: bool,
) -> None:
    # The contents, not file names, identify the reference. A genotype table
    # creates a reusable combined unit without keeping the kit beside AADR.
    client, cases_root, fastas = _offline_estimate_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        ref = _copy_fasta(fastas[assembly], case_dir / "reference.fa")
        vcf = case_dir / "manual.vcf"
        vcf.write_text(
            f"##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000,assembly={assembly}>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t2\t.\tA\tG\t.\tPASS\t.\n",
            encoding="utf-8",
        )
        out = case_dir / "not-created"
        for formats, keep in (
            ("all,23andme_v5,AADR-HO", expected),
            ("23andme_v5", True),
        ):
            estimate = _microarray_estimate(
                client,
                vcf,
                ref=str(ref),
                outdir=str(out),
                formats=formats,
                table_format="tsv",
            )
            assert estimate["retains_combined_kit"] is keep
        if expected:
            estimate = _microarray_estimate(
                client, vcf, ref=str(ref), formats="aadr_2m"
            )
            assert "retains_combined_kit" not in estimate
        assert not out.exists()
        assert client.request("GET", "/jobs")[1]["jobs"] == []
    finally:
        _remove_tree_if_present(case_dir)


@needs_tools("samtools")
def test_2526_library_source_and_explicit_ref_use_the_workers_dispatch_build(
    tmp_path: Path,
) -> None:
    def _inventory(
        client: Client, *, including_unlisted: bool = False
    ) -> dict[str, Any]:
        suffix = "?include_unlisted=1" if including_unlisted else ""
        status, body = client.request("GET", f"/library{suffix}")
        assert status == 200, body
        return body

    def _choice(client: Client, root: str, name: str) -> dict[str, str]:
        status, listing = client.request("GET", f"/browse?root={quote(root, safe='')}")
        assert status == 200, listing
        entry = next(item for item in listing["entries"] if item["name"] == name)
        return {
            "root": root,
            "path": entry["path"],
            "file_version": entry["file_version"],
        }

    allowed = tmp_path / "allowed"
    references = allowed / "references"
    references.mkdir(parents=True)
    write_fasta(references / "reference.fa", {"chr1": "A" * 1000}, assembly="GRCh37")
    config = get_config_path()
    config.write_text(
        f"reference_library = {json.dumps(str(references))}\n", encoding="utf-8"
    )
    reload_settings()
    alternate = write_fasta(
        allowed / "other.fa", {"chr1": "A" * 1000}, assembly="CHM13v2.0"
    )
    source = allowed / "library-source.bam"
    sam_to_bam(["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:1000"], source)
    with _serve(tmp_path, [allowed], browse_roots=[allowed], network="off") as client:
        _, listing = client.request("GET", "/browse")
        status, registered = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, listing["entries"][0]["root"], source.name),
                "name": "Library sample",
                "version": _inventory(client)["version"],
            },
        )
        assert status == 200, registered
        file = next(
            file
            for person in _inventory(client, including_unlisted=True)["people"]
            for file in person["files"]
            if file["id"] == registered["file_id"]
        )
        for overrides, keep in (({}, False), ({"ref": str(alternate)}, True)):
            estimate = _microarray_estimate(
                client, file["location"], formats="aadr_1240k", **overrides
            )
            assert estimate["retains_combined_kit"] is keep


@needs_tools("samtools")
@pytest.mark.xdist_group("contracts_offline_estimate_daemon")
def test_2526_buildless_vcf_does_not_predict_retention_from_the_explicit_fasta(
    _offline_estimate_daemon: tuple[Client, Path, dict[str, Path]],
) -> None:
    client, cases_root, fastas = _offline_estimate_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        ref = _copy_fasta(fastas["CHM13v2.0"], case_dir / "reference.fa")
        vcf = case_dir / "unknown.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t2\t.\tA\tG\t.\tPASS\t.\n",
            encoding="utf-8",
        )
        estimate = _microarray_estimate(client, vcf, ref=str(ref), formats="aadr_ho")
        assert "retains_combined_kit" not in estimate
    finally:
        _remove_tree_if_present(case_dir)


@needs_tools("samtools")
@pytest.mark.xdist_group("contracts_offline_estimate_daemon")
def test_2526_cfasta_retention_follows_its_reference_header(
    _offline_estimate_daemon: tuple[Client, Path, dict[str, Path]],
) -> None:
    client, cases_root, fastas = _offline_estimate_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        _copy_fasta(fastas["GRCh37"], case_dir / "first.fa")
        _copy_fasta(fastas["CHM13v2.0"], case_dir / "second.fa")
        source = case_dir / "sample.cfa"
        source.write_text(
            ">chr1 [format=wgse-consensus-fasta/1] [reference=second]\nAAAA\n",
            encoding="utf-8",
        )
        estimate = _microarray_estimate(
            client, source, ref=str(case_dir), formats="aadr_ho"
        )
        assert estimate["retains_combined_kit"] is True
    finally:
        _remove_tree_if_present(case_dir)


@needs_htslib
@pytest.mark.parametrize(
    ("op", "wait"),
    [
        pytest.param("qc/coverage", 0, id="async-qc/coverage"),
        pytest.param("call/small", 0, id="async-call/small"),
        pytest.param("lineage/y", 0, id="async-lineage/y"),
        pytest.param("library/examples/get", 0, id="async-library/examples/get"),
        pytest.param("microarray/make", 0, id="async-microarray/make"),
        pytest.param("reads/extract", 0, id="async-reads/extract"),
        # Waiting changes the response after admission, not per-operation params.
        pytest.param("reads/extract", 15, id="sync-wait-reads/extract"),
        pytest.param("consensus/cfasta", 0, id="async-consensus/cfasta"),
    ],
)
def test_1998_estimate_and_job_admission_use_the_same_params(
    tmp_path: Path,
    _indexed_sample_template: tuple[Path, Path],
    _yleaf_tables_template: Path,
    op: str,
    wait: int,
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    bam, ref = _copy_indexed_sample(
        _indexed_sample_template, allowed, allowed / "ref.fa"
    )
    out = allowed / "new-output"
    collection = allowed / "examples"
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(
            f"\nreference_fasta = {json.dumps(str(ref))}\n"
            f"output_directory = {json.dumps(str(out))}\n"
            f"mygenomes_library = {json.dumps(str(collection))}\n"
            '\n[storage]\nworking_copies = "never"\n'
        )
    reload_settings()
    params: dict[str, Any] = {"input": str(bam), "network": "full"}
    destination_field, destination = "outdir", out
    if op == "reads/extract":
        params["region"] = "ymt"
    if op == "lineage/y":
        assets = allowed / "lineage"
        shutil.copytree(_yleaf_tables_template, assets)
        params.update(
            tree_file=str(assets / "tree.json"),
            pos_file=str(assets / "hg38/new_positions.txt"),
        )
    if op == "consensus/cfasta":
        vcf = allowed / "sample.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n"
            "##contig=<ID=chr1,length=1000>\n"
            '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
            "chr1\t1\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
            encoding="utf-8",
        )
        params["input"] = str(vcf)
    if op == "microarray/make":
        # Vendor kits need the installed reference bootstrap (#2609).
        (allowed / f".bootstrap-{BOOTSTRAP_VERSION}").write_text(
            "ok\n", encoding="utf-8"
        )
    if op == "library/examples/get":
        params = {
            "example_ids": ["phase3-chrmt-vcf"],
            "network": "full",
        }
        destination_field, destination = "mygenomes_library", collection

    with _serve(
        tmp_path, [allowed], network="off", allow_large_download=True
    ) as client:
        outside = {**params, destination_field: str(tmp_path / "outside")}
        for path, body in (
            ("/estimate", {"op": op, "params": outside}),
            (f"/ops/{op}", outside),
        ):
            status, refused = client.request("POST", path, body)
            assert (status, refused["error"]["code"]) == (403, "path_not_allowed")

        status, estimate = client.request(
            "POST", "/estimate", {"op": op, "params": params}
        )
        assert status == 200 and estimate["ready"], estimate
        validate(estimate, "Estimate")
        if op == "lineage/y":
            est_out = Path(estimate["params"][destination_field])
            assert est_out.parent == destination and est_out.name.startswith(
                "ancestry-"
            )
        else:
            assert estimate["params"][destination_field] == str(destination)
        assert estimate["params"]["network"] == "off"
        assert estimate["params"]["allow_large_download"] is False
        assert estimate["working_copy_mode"] == "never"
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not destination.exists()

        status, job = client.request("POST", f"/ops/{op}?wait={wait}&full=1", params)
        if status == 202:
            # A POST wait budget can expire before the admitted job finishes (#2806).
            assert job["status"] in {"queued", "running"}, job
            job_id = job["id"]
            status, job = client.request("GET", f"/jobs/{job_id}?wait=60&full=1")
            assert job["id"] == job_id, job
        assert status == 200, job
        # GET returns 200 even if its own wait budget expires.
        assert job["status"] in {
            "succeeded",
            "failed",
            "cancelled",
            "interrupted",
        }, job
        if op == "lineage/y":
            job_out = Path(job["params"][destination_field])
            assert (
                job_out.parent == destination
                and job_out.name == f"ancestry-{job['id']}"
            )
            assert {k: v for k, v in estimate["params"].items() if k != "outdir"} == {
                k: v for k, v in job["params"].items() if k != "outdir"
            }
        else:
            assert estimate["params"] == job["params"]
        if op in {"reads/extract", "consensus/cfasta"}:
            assert job["status"] == "succeeded", job
            assert job["result"]["outputs"]
            assert all(
                Path(output["path"]).is_relative_to(out)
                for output in job["result"]["outputs"]
            )


@needs_htslib
@pytest.mark.xdist_group("contracts_outside_ref_daemon")
@pytest.mark.parametrize(
    ("op", "extra"),
    [
        ("qc/coverage", {}),
        ("reads/convert", {"to": "cram"}),
        ("call/small", {}),
    ],
)
def test_2128_configured_reference_outside_allowed_roots_does_not_block_jobs(
    _configured_outside_ref_daemon: tuple[Client, Path, Path],
    _indexed_sample_template: tuple[Path, Path],
    op: str,
    extra: dict[str, str],
) -> None:
    client, allowed, ref = _configured_outside_ref_daemon
    case_dir = allowed / f"case_{uuid4().hex}"
    case_dir.mkdir()
    src_bam, _ = _indexed_sample_template
    bam = case_dir / "sample.bam"
    shutil.copy2(src_bam, bam)
    shutil.copy2(Path(f"{src_bam}.bai"), Path(f"{bam}.bai"))
    params = {"input": str(bam), **extra}
    assert client.request("POST", "/estimate", {"op": op, "params": params})[0] == 200
    outside = {**params, "ref": str(ref)}
    for route, body in (
        ("/estimate", {"op": op, "params": outside}),
        (f"/ops/{op}", outside),
    ):
        status, refused = client.request("POST", route, body)
        assert (status, refused["error"]["code"]) == (403, "path_not_allowed")
    status, job = client.request("POST", f"/ops/{op}", params)
    assert status == 202, job


@needs_htslib
@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_1998_tool_estimates_cover_modeled_resources_without_jobs(
    _readonly_daemon: tuple[Client, Path],
    _indexed_sample_template: tuple[Path, Path],
) -> None:
    client, cases_root = _readonly_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        bam, ref = _copy_indexed_sample(
            _indexed_sample_template, case_dir, case_dir / "reference.fa"
        )
        # Microarray needs the installed reference bootstrap (#2609).
        (case_dir / f".bootstrap-{BOOTSTRAP_VERSION}").write_text(
            "ok\n", encoding="utf-8"
        )
        vcf = case_dir / "variants.vcf"
        vcf.write_text(
            "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t1\t.\tA\tG\t.\tPASS\t.\n",
            encoding="utf-8",
        )
        bcf = case_dir / "variants.bcf"
        run_command(["bcftools", "view", "-Ob", "-o", bcf, vcf])
        out = case_dir / "not-created"

        def estimate(name: str, **params: object) -> dict[str, Any]:
            status, body = client.request(
                "POST", "/estimate", {"op": name, "params": params}
            )
            assert isinstance(body, dict)
            assert status == 200 and body["ready"] and body["steps"], body
            validate(body, "Estimate")
            from wgsextract_cli.server.plan_helper import handle_request

            reply = handle_request(
                {
                    "action": "estimate",
                    "op": name,
                    "params": params,
                    "context": {"allowed": [str(case_dir)], "network": "off"},
                }
            )
            assert reply["ok"], reply
            validate(reply["data"], "Estimate")
            for result in (body, reply["data"]):
                for disk in result["disk"] or []:
                    validate(disk, "DiskEstimate")
            return body

        reads = {"input": str(bam), "ref": str(ref), "outdir": str(out), "threads": 2}
        conversion = estimate("reads/convert", to="cram", **reads)
        assert (
            conversion["disk"][0]["estimated_bytes"] >= conversion["output_bytes"] > 0
        )
        assert conversion["temp_bytes"] == 0
        assert conversion["memory_bytes"] > 0 and conversion["threads"] == 2
        index = estimate("reads/index", input=str(bam))
        assert index["output_bytes"] > 0 and index["memory_bytes"] is None

        call = estimate("call/all", **reads, types="snp,indel")
        snp = estimate("call/small", **reads)
        assert estimate("call/small", **reads, parallel=False)["wall_time_class"] == (
            "one_to_four_hours"
        )
        indel = estimate("call/small", variants="indel", **reads)
        assert call["output_bytes"] == snp["output_bytes"] + indel["output_bytes"]
        assert call["memory_bytes"] == max(snp["memory_bytes"], indel["memory_bytes"])
        assert (
            estimate("call/all", **reads, types="snp,indel", merge=True)["memory_bytes"]
            is None
        )
        gatk = estimate("call/small", caller="gatk", **reads)
        assert gatk["memory_bytes"] > 0
        assert any(
            not row["paths"] and row["estimated_bytes"] is None for row in gatk["disk"]
        )
        clair = estimate(
            "call/small", caller="clair3", **reads, reference_evidence="gvcf"
        )
        assert clair["temp_bytes"] > 0 and clair["memory_bytes"] > 0
        assert (
            clair["wall_time_class"] == "under_hour" and clair["output_bytes"] is None
        )
        compressed_ref = ref.with_name(ref.name + ".gz")
        compressed_ref.write_bytes(gzip.compress(ref.read_bytes()))
        Path(f"{compressed_ref}.fai").write_bytes(Path(f"{ref}.fai").read_bytes())
        compressed = estimate(
            "call/small",
            caller="clair3",
            **{**reads, "ref": str(compressed_ref)},
            reference_evidence="gvcf",
        )
        assert (
            compressed["temp_bytes"] is None and "temp_bytes" in compressed["unknown"]
        )
        dv = estimate("call/small", caller="deepvariant", **reads, model_type="WGS")
        if (
            dv["memory_bytes"] is not None
        ):  # CPU image rather than an installed native backend
            assert dv["output_bytes"] > 0 and dv["wall_time_class"] == "under_hour"
        else:
            assert "memory_bytes" in dv["unknown"]

        vep = estimate("annotate/vep", input=str(bcf))
        assert vep["memory_bytes"] > 0 and "temp_bytes" in vep["unknown"]
        status, impute = client.request(
            "POST",
            "/estimate",
            {
                "op": "call/impute",
                "params": {"vcf_input": str(bcf), "ref": str(case_dir)},
            },
        )
        assert status == 200 and not impute["ready"]
        assert "imputation_panel_unavailable" in {
            entry["code"] for entry in impute["diagnostics"]
        }
        assert impute["memory_bytes"] > 0 and "wall_time_class" in impute["unknown"]
        chip = estimate("microarray/make", **reads)
        assert chip["threads"] == 2 and "memory_bytes" in chip["unknown"]
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not out.exists() and not Path(str(bcf) + ".csi").exists()
    finally:
        _remove_tree_if_present(case_dir)


@pytest.mark.parametrize("full", [False, True])
def test_929_job_projections_preserve_omission_and_extension_data(full: bool) -> None:
    job = Job("example", "inspect", "query", {"input": "sample.bam"})
    queued = job.view(full=full)
    validate(queued, "Job")
    assert "exit_code" not in queued
    assert "finished" not in queued
    assert ("params" in queued) is full
    job.status = "failed"
    job.exit_code = 0
    job.error = json.loads('{"kind": "failure", "message": "failed", "extension": [1]}')
    job.progress = {"stage": "reading", "fraction": 0.0}
    job.result = {
        "status": "error",
        "schema": "wgsextract.result/1",
        "provenance": {"extension": [1]},
        "details": {},
        "extension": {"custom": True},
    }
    value = job.view(full=full)
    validate(value, "Job")
    assert value["exit_code"] == 0
    assert value["error"] == job.error
    assert value["result"]["extension"] == {"custom": True}
    assert ("schema" in value["result"]) is full
    assert ("provenance" in value["result"]) is full
    assert ("details" in value["result"]) is full
    validate(job.summary(), "JobSummary")


def test_2102_compact_y_job_keeps_force_without_other_job_parameters() -> None:
    job = Job("example", "lineage/y", "job", {"input": "sample.bam", "force": True})
    for saved in (job, job.snapshot()):
        compact = saved.view()
        validate(compact, "Job")
        assert compact["y_sex_override"] is True
        assert "params" not in compact


@pytest.mark.parametrize("field", ["kind", "message"])
def test_989_job_error_known_fields_remain_strings(field: str) -> None:
    schema = json.loads(
        (SCHEMAS / "wgsextract.server.responses.1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    schema["$ref"] = "#/$defs/JobError"
    validator = Draft202012Validator(schema)
    assert validator.is_valid({"kind": "failure", "message": "failed", "extra": [1]})
    assert validator.is_valid({})
    assert not validator.is_valid({field: 42})


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_929_http_response_schemas_match_live_discovery_and_errors(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    client, cases_root = _readonly_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        table = case_dir / "example_variants.tsv"
        table.write_text("chrom\tpos\tgene\nchr1\t100\tBRCA1\n", encoding="utf-8")
        for route, model in (
            ("/health", "Health"),
            ("/", "Index"),
            ("/ops", "Operations"),
            ("/ops/inspect", "OperationDescription"),
            ("/jobs", "Jobs"),
            ("/jobs?detail=1", "DetailedJobs"),
        ):
            status, body = client.request("GET", route)
            assert status == 200
            validate(body, model)
        status, body = client.request("GET", "/jobs/missing")
        assert status == 404
        validate(body, "Error")
        status, body = client.request("GET", "/ops/vcf/compare")
        assert status == 200
        assert body["certification"] == "Validated"
        assert body["params"]["x-certification-evidence"]["links"]
        status, body = client.request("GET", f"/variants?path={table}")
        assert status == 200
        validate(body, "VariantPage")
        assert body["rows"] == [{"chrom": "chr1", "pos": 100, "gene": "BRCA1"}]
    finally:
        _remove_tree_if_present(case_dir)


def test_2000_bulk_details_keep_result_counts_without_copying_manifests(
    tmp_path: Path,
) -> None:
    job = Job(
        id="finished-example",
        op="reads/sort",
        kind="job",
        params={"input": str(tmp_path / "input.bam"), "ref": str(tmp_path / "ref.fa")},
        status="succeeded",
        result={
            "status": "ok",
            "outputs": [{"path": str(tmp_path / "output.tsv")}],
            "warnings": [{"code": "example_warning"}],
        },
    )
    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    save_record(saved, job.record())
    with _serve(tmp_path, [tmp_path]) as client:
        _, compact = client.request("GET", "/jobs")
        assert client.request("GET", "/jobs?status=&detail=") == (200, compact)
        status, detailed = client.request("GET", "/jobs?detail=1&status=succeeded")
        assert status == 200
        validate(detailed, "DetailedJobs")
        assert "output_count" not in compact["jobs"][0]
        (row,) = detailed["jobs"]
        assert row["id"] == job.id and row["output_count"] == row["warning_count"] == 1
        assert not row.keys() & {"params", "result", "inputs"}
        status, local = client.request(
            "GET",
            "/jobs?detail=1&status=succeeded",
            headers={"X-WGSE-Job-Inputs": "1"},
        )
        assert status == 200
        validate(local, "DetailedJobs")
        assert local["jobs"][0]["inputs"]["paths"] == [str(tmp_path / "input.bam")]
        assert client.request("GET", "/jobs?detail=1&status=failed")[1]["jobs"] == []


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_1023_variant_pages_with_acmg_classes_carry_the_research_disclaimer(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    """PR #1023 review: query_variants returned automated P/LP classes without
    the research-only caveat the table's metadata carries."""
    client, cases_root = _readonly_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        table = case_dir / "acmg_annotated_variants.tsv"
        table.write_text(
            "chrom\tpos\tgene\tacmg_class\nchr1\t100\tMUTYH\tLP\nchr1\t200\tGENEX\t\n",
            encoding="utf-8",
        )
        status, body = client.request("GET", f"/variants?path={table}")
        assert status == 200
        validate(body, "VariantPage")
        assert body["disclaimer"].startswith("Research use only; not a diagnosis")
        for query in ("columns=chrom,pos", "gene=GENEX"):
            status, body = client.request("GET", f"/variants?path={table}&{query}")
            assert status == 200
            assert "disclaimer" not in body
    finally:
        _remove_tree_if_present(case_dir)


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_1284_variant_pages_return_in_silico_score_columns(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    """Issue 1284: projected scores remain typed, and missing scores stay absent."""
    client, cases_root = _readonly_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        table = case_dir / "sample_variants.tsv"
        table.write_text(
            "chrom\tpos\trevel\talphamissense_class\tcadd_phred\tspliceai_max\tgerp\n"
            "chr1\t100\t0.93\tlikely_pathogenic\t30.0\t0.95\t-1.0\n"
            "chr1\t200\t\t\t\t\t\n",
            encoding="utf-8",
        )
        columns = [
            "pos",
            "revel",
            "alphamissense_class",
            "cadd_phred",
            "spliceai_max",
            "gerp",
        ]
        status, body = client.request(
            "GET", f"/variants?path={table}&columns={','.join(columns)}"
        )
        assert status == 200
        validate(body, "VariantPage")
        expected = [
            {
                "pos": 100,
                "revel": 0.93,
                "alphamissense_class": "likely_pathogenic",
                "cadd_phred": 30.0,
                "spliceai_max": 0.95,
                "gerp": -1.0,
            },
            {"pos": 200},
        ]
        assert body["rows"] == expected

        mcp = Mcp("--allow", str(case_dir))
        try:
            result = mcp.call("query_variants", path=str(table), columns=columns)
            assert result["structuredContent"]["rows"] == expected
        finally:
            assert mcp.close() == 0
    finally:
        _remove_tree_if_present(case_dir)


@pytest.mark.xdist_group("contracts_readonly_daemon")
def test_1289_variant_pages_return_read_phase_and_gnomad_columns(
    _readonly_daemon: tuple[Client, Path],
) -> None:
    """Issue 1289: /v1/variants (and MCP query_variants, which shares it) can
    select the new columns, typed, and leave out empty ones."""
    client, cases_root = _readonly_daemon
    case_dir = cases_root / f"case_{uuid4().hex}"
    case_dir.mkdir()
    try:
        table = case_dir / "sample_variants.tsv"
        table.write_text(
            "chrom\tpos\talt_fraction\tad_ref\tad_alt\tphase_set\ttranscript_id\t"
            "gnomad_popmax_af\tgnomad_nhomalt\n"
            "chr1\t100\t0.4375\t16\t14\t100\tENST1.4\t0.08\t12\n"
            "chr1\t200\t\t\t\t\t\t\t\n",
            encoding="utf-8",
        )
        columns = (
            "pos,alt_fraction,ad_ref,ad_alt,phase_set,transcript_id,"
            "gnomad_popmax_af,gnomad_nhomalt"
        )
        status, body = client.request(
            "GET", f"/variants?path={table}&columns={columns}"
        )
        assert status == 200
        validate(body, "VariantPage")
        assert body["rows"] == [
            {
                "pos": 100,
                "alt_fraction": 0.4375,
                "ad_ref": 16,
                "ad_alt": 14,
                "phase_set": "100",
                "transcript_id": "ENST1.4",
                "gnomad_popmax_af": 0.08,
                "gnomad_nhomalt": 12,
            },
            {"pos": 200},
        ]
        assert isinstance(body["rows"][0]["ad_ref"], int)
    finally:
        _remove_tree_if_present(case_dir)


@pytest.mark.parametrize(
    ("op", "params", "expected_selector"),
    [
        ("library/examples/list", {}, None),
        ("library/examples/get", {"starter": True}, None),
        ("library/examples/list", {"test_genome": True}, "test-genome"),
        ("library/examples/get", {"test_genome": True}, "test-genome"),
        ("library/examples/remove", {"test_genome": True}, "test-genome"),
    ],
)
def test_library_examples_job_detail_list_row_includes_recipe_selector(
    op: str,
    params: dict[str, Any],
    expected_selector: str | None,
) -> None:
    """#2181: Job.detail() list rows emit recipe_selector without requiring params."""
    from wgsextract_cli.server.job_record import Job
    from wgsextract_cli.server.operation_specs import find_spec

    job = Job(
        id="00000000-0000-4000-8000-000000000001",
        op=op,
        kind=find_spec(op).kind,
        params=params,
    )
    row = job.detail()
    validate(row, "JobDetail")
    assert "params" not in row
    if expected_selector is None:
        assert "recipe_selector" not in row
    else:
        assert row["recipe_selector"] == expected_selector


def test_2181_job_detail_emits_recipe_selector_for_consolidated_ref_modes() -> None:
    from wgsextract_cli.server.job_record import Job

    for op, params, expected in (
        ("ref/index", {"ref": "/tmp/hs38.fa", "dense_sa": True}, "dense-sa"),
        ("ref/list", {"ref": "/tmp/hs38.fa", "dense_sa": True}, "dense-sa"),
        ("ref/remove", {"ref": "/tmp/hs38.fa", "dense_sa": True}, "dense-sa"),
        ("ref/index", {"ref": "/tmp/hs38.fa", "aligner": "bwa"}, None),
        ("ref/check", {"ref": "/tmp/hs38.fa", "count_ns": True}, "count-ns"),
        ("ref/check", {"ref": "/tmp/hs38.fa"}, None),
    ):
        job = Job(
            id="j-selector",
            op=op,
            kind="job",
            params=params,
            status="succeeded",
            created="2026-12-16T00:00:00+00:00",
        )
        detail = job.detail()
        validate(detail, "JobDetail")
        assert detail.get("recipe_selector") == expected


@pytest.mark.parametrize(
    ("path", "kinds"),
    [
        ("/v1/ref/downloads", ["reference"]),
        (
            "/v1/data/downloads",
            ["example", "example-tag", "example-all", "resource", "analysis"],
        ),
    ],
)
def test_2835_download_resource_contracts(path: str, kinds: list[str]) -> None:
    paths = openapi_document()["paths"]
    assert "/v1/downloads" not in paths
    contract = paths[path]["post"]
    request = contract["requestBody"]["content"]["application/json"]["schema"]
    validator = Draft202012Validator(request)
    for kind in kinds:
        validator.validate({"kind": kind, "id": "example"})
        validator.validate(
            {
                "kind": kind,
                "id": "example",
                "plan": "a" * 64,
                "network": "full",
                "allow_large_download": False,
            }
        )
    other = "resource" if kinds == ["reference"] else "reference"
    assert not validator.is_valid({"kind": other, "id": "example"})
    assert contract["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/DownloadRerun"
    }
    assert contract["responses"]["202"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/Job"
    }


@pytest.mark.parametrize("allow_destructive", [False, True])
def test_operation_description_producers_match_closed_schema(
    allow_destructive: bool,
) -> None:
    for operation in operations().values():
        validate(operation.describe_http(allow_destructive), "OperationDescription")


def test_library_file_python_catalog_producer_matches_closed_schema(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.mygenomes.catalog import create_entry
    from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file
    from wgsextract_cli.server.library_mygenomes import load_mygenomes_catalog
    from wgsextract_cli.server.path_guard import PathGuard

    managed = tmp_path / "managed"
    sample = tmp_path / "sample.vcf"
    sample.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n1\t10\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    entry = create_entry("Alice", "genome", managed)
    add_files(entry, [catalog_file(sample, managed)])
    entry.save()
    snapshot = load_mygenomes_catalog(managed, PathGuard([managed, tmp_path]))
    [(file, _)] = snapshot.files.values()
    assert file["name"] == sample.name
    assert file["kind"] == "VCF"
    validate(file, "LibraryFile")


def test_library_readiness_python_catalog_producer_matches_closed_schema(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.ref_library.models import CHM13_CHRY_MASKED_MD5
    from wgsextract_cli.server.library_catalog import catalog_readiness, match_catalog

    (tmp_path / "genomes").mkdir()
    header = f"@SQ\tSN:chr1\tLN:248387328\n@SQ\tSN:chrY\tLN:62460029\tM5:{CHM13_CHRY_MASKED_MD5}\n"
    match = match_catalog("ed9f80c8e04c461cba35dd1b85a2e2e8", header)
    assert match is not None and match.named is not None
    model = match.named
    assert model.urls
    code, readiness = catalog_readiness(
        match, str(tmp_path), {model.urls[0]: 4294967296}
    )
    assert code == "T2Tv20"
    assert readiness["catalog_reference"] == "missing"
    assert readiness["reference_download_bytes"] == 4294967296
    validate(readiness, "LibraryReadiness")


def test_coverage_core_python_producers_match_closed_schema() -> None:
    from wgsextract_cli.server.coverage_results import _chromosomes, _sex_evidence
    from wgsextract_cli.server.library import (
        apply_coverage_enrichment,
        apply_observed_sex,
        summarize_person_sex,
    )

    chromosomes = _chromosomes({"breadth": {"chr1": 0}}, False)
    assert chromosomes == [{"name": "chr1", "breadth_pct": 0}]
    validate(chromosomes[0], "CoverageChromosome")
    evidence = _sex_evidence({"sex": "Male", "sex_confidence": "high"}, {})
    assert evidence is not None and evidence["declared"] is False
    validate(evidence, "LibrarySex")
    file = {
        "id": "f",
        "name": "a.bam",
        "kind": "BAM",
        "size_bytes": 0,
        "status": "ready",
    }
    assert apply_observed_sex(file, evidence)
    validate(file["observed_sex"], "LibrarySex")
    validate(file["sex_evidence"], "LibrarySex")
    person = {"id": "p", "name": "Alice", "files": [file]}
    summarize_person_sex(person)
    validate(person["sex_evidence"], "LibrarySex")
    summary = {
        "job_id": "j",
        "scope": "whole_file",
        "sampled": False,
        "chromosomes": chromosomes,
        "sex_evidence": evidence,
    }
    apply_coverage_enrichment([person], [], {"f": summary})
    assert file["coverage"] is summary
    validate(file["coverage"], "CoverageSummary")


@pytest.mark.parametrize("unknown", [False, True])
def test_disk_estimate_python_publish_and_partial_producers(
    tmp_path: Path, unknown: bool
) -> None:
    from wgsextract_cli.core.resource_estimates import (
        PreflightEstimate,
        ResourceEstimate,
    )
    from wgsextract_cli.server.path_guard import PathGuard
    from wgsextract_cli.server.preflight_resources import _partial_disk, _publish

    result = {"uncertainty": [], "diagnostics": [], "disk": None}
    plans = [
        PreflightEstimate(
            "sort",
            (
                ResourceEstimate("memory", 16, None, {}),
                ResourceEstimate(
                    "disk", 3, 1, {"output": 2, "future": 1}, (str(tmp_path),)
                ),
            ),
            ("modeled",),
        ),
        PreflightEstimate(
            "index",
            (
                ResourceEstimate(
                    "disk",
                    None if unknown else 4,
                    None,
                    {"indexes": 4},
                    (str(tmp_path),),
                ),
            ),
            (),
        ),
    ]
    _publish(result, plans, PathGuard([tmp_path]))
    [disk] = result["disk"]
    assert disk["components"] == {"output": 2, "future": 1, "indexes": 4}
    assert disk["paths"] == [str(tmp_path)]
    assert disk["estimated_bytes"] == (None if unknown else 7)
    assert disk["available_bytes"] == 1
    validate(disk, "DiskEstimate")
    _partial_disk(result)
    assert disk["estimated_bytes"] is None and result["temp_bytes"] is None
    validate(disk, "DiskEstimate")
