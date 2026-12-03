"""Generated response contracts must describe actual server responses (#929)."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Annotated, TypedDict

import pytest
from jsonschema import Draft202012Validator

from scripts.gen_server_openapi import build_openapi, render_typescript
from scripts.server_transport_typescript import (
    report_typescript,
    result_typescript,
    typescript_records,
)
from tests.htslib_helpers import (
    bgzip_index,
    needs_htslib,
    needs_tools,
    sam_to_bam,
    snp_sample,
    write_fasta,
)
from tests.server_helpers import Mcp, _serve
from wgsextract_cli.core.output_schema import Constraints
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server.http_api import openapi_document
from wgsextract_cli.server.job_record import Job

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "src/wgsextract_cli/assets/schemas"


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


def validate(value: object, name: str) -> None:
    schema = json.loads(
        (SCHEMAS / "wgsextract.server.responses.1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    schema["$ref"] = f"#/$defs/{name}"
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(value)


@needs_htslib
@pytest.mark.parametrize(
    ("problem", "code", "repair"),
    [
        ("index", "index_missing", "bam/index"),
        ("reference", "reference_missing", "ref/library-list"),
    ],
)
def test_2003_failed_calls_report_allowlisted_repair_without_running_it(
    tmp_path: Path, problem: str, code: str, repair: str
) -> None:
    sample = snp_sample(tmp_path / "input")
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
        status, job = client.request("POST", "/ops/vcf/snp?wait=30", request)
        assert (status, job["status"]) == (200, "failed")
        status, result = client.request("GET", f"/jobs/{job['id']}")
        assert status == 200
        error = result["error"]
        validate(error, "JobError")
        assert (error["code"], error["repair_op"]) == (code, repair)
        assert result["result"]["error"]["code"] == code
        assert "repair_op" not in result["result"]["error"]
        assert client.request("GET", f"/ops/{repair}")[0] == 200
        assert len(client.request("GET", "/jobs")[1]["jobs"]) == 1
        if problem == "index":
            assert not index.exists()


def test_929_checked_in_response_and_writer_schemas_do_not_drift() -> None:
    for name, generate in (
        ("result-records", result_typescript),
        ("report-records", report_typescript),
    ):
        assert (ROOT / f"gui/app/shared/generated/{name}.ts").read_text(
            encoding="utf-8"
        ) == generate()
    subprocess.run(
        [sys.executable, "scripts/gen_server_contracts.py", "--check"],
        cwd=ROOT,
        check=True,
    )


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
    assert "export interface MicroarrayParams" not in baseline

    document = json.loads(asset.read_text(encoding="utf-8"))
    document["components"]["schemas"]["Job"]["properties"]["reviewed"] = {
        "type": "boolean"
    }
    assert "reviewed" not in baseline
    assert "reviewed?: boolean;" in render_typescript(document)


def test_2006_served_realign_schema_groups_fields_without_changing_validation(
    tmp_path: Path,
) -> None:
    with _serve(tmp_path, [tmp_path]) as client:
        status, payload = client.request("GET", "/ops/realign")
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


def test_1996_compute_capabilities_require_auth_and_only_expose_capabilities(
    tmp_path: Path,
) -> None:
    with _serve(tmp_path, [tmp_path]) as client:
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
    body = {"op": "bam/sort", "params": params}
    with _serve(tmp_path, [allowed]) as client:
        assert client.request("POST", "/estimate", body, token=None)[0] == 401
        status, estimate = client.request("POST", "/estimate", body)
        assert status == 200
        validate(estimate, "Estimate")
        assert estimate["ready"] and estimate["steps"]
        assert estimate["output_bytes"] > 0 and estimate["temp_bytes"] > 0
        assert estimate["memory_bytes"] is None
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not out.exists()
        status, job = client.request("POST", "/ops/bam/sort?wait=60", params)
        assert (status, job["status"]) == (200, "succeeded"), job
        assert (out / "sample_sorted.bam").is_file()
        params["input"] = str(tmp_path / "outside.bam")
        assert client.request("POST", "/estimate", body)[1]["error"]["code"] == (
            "path_not_allowed"
        )
        body["op"] = "bam/unindex"
        body["params"] = {"input": str(reads)}
        assert client.request("POST", "/estimate", body)[1]["error"]["code"] == (
            "destructive"
        )


def _readiness_bam(
    path: Path, *, sort: str = "coordinate", copies: int = 1, decoy: bool = False
) -> None:
    sam = path.with_suffix(".sam")
    sam.write_text(
        f"@HD\tVN:1.6\tSO:{sort}\n@SQ\tSN:1\tLN:1000\n"
        + ("@SQ\tSN:decoy\tLN:2000\n" if decoy else "")
        + "".join(
            f"read{i}\t0\t1\t20\t60\t150M\t*\t0\t0\t{'A' * 150}\t{'I' * 150}\n"
            for i in range(copies)
        ),
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-b", "-o", path, sam])


@needs_tools("samtools")
def test_2003_preflight_reports_missing_and_stale_index_without_repairing(
    tmp_path: Path,
) -> None:
    reads = tmp_path / "sample.bam"
    _readiness_bam(reads)
    index = Path(f"{reads}.bai")
    with _serve(tmp_path, [tmp_path]) as client:
        status, missing = client.request(
            "POST",
            "/estimate",
            {
                "op": "realign",
                "params": {"input": str(reads), "ref": str(tmp_path / "missing.fa")},
            },
        )
        assert status == 200 and not missing["ready"]
        assert missing["diagnostics"][0]["code"] == "reference_missing"
        assert missing["diagnostics"][0]["repair_op"] == "ref/library-list"
        request = {"op": "info/coverage-sample", "params": {"input": str(reads)}}
        status, unindexed = client.request("POST", "/estimate", request)
        assert status == 200 and not unindexed["ready"]
        validate(unindexed, "Estimate")
        assert unindexed["diagnostics"][0]["repair_op"] == "bam/index"
        assert unindexed["diagnostics"][0]["code"] == "index_missing"
        assert not index.exists()
        status, vep = client.request(
            "POST",
            "/estimate",
            {
                "op": "vep/run",
                "params": {"input": str(reads), "region": "1:1-100"},
            },
        )
        assert status == 200 and not vep["ready"]
        assert vep["diagnostics"][0]["repair_op"] == "bam/index"

        run_command(["samtools", "index", reads])
        os.utime(index, (1, 1))
        assert client.request("POST", "/estimate", request)[1]["ready"]
        much_larger = tmp_path / "older.bam"
        _readiness_bam(much_larger, copies=4000)
        run_command(["samtools", "index", much_larger, index])
        os.utime(index, (1, 1))
        original = index.read_bytes()
        status, stale = client.request("POST", "/estimate", request)
        assert status == 200 and not stale["ready"]
        assert stale["diagnostics"][0]["code"] == "index_stale"
        assert stale["diagnostics"][0]["repair_op"] == "bam/index"
        assert index.read_bytes() == original
        index.rename(reads.with_suffix(".bai"))
        status, short_index = client.request("POST", "/estimate", request)
        assert status == 200 and not short_index["ready"]
        assert short_index["diagnostics"][0]["code"] == "index_stale"
        assert "repair_op" not in short_index["diagnostics"][0]
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2003_preflight_distinguishes_sort_order_and_truncation(tmp_path: Path) -> None:
    reads = tmp_path / "unsorted.bam"
    _readiness_bam(reads, sort="queryname")
    truncated = tmp_path / "truncated.bam"
    truncated.write_bytes(reads.read_bytes()[:-28])
    with _serve(tmp_path, [tmp_path]) as client:
        for path, code, repair in (
            (reads, "alignment_not_coordinate_sorted", "bam/sort"),
            (truncated, "alignment_quickcheck_failed", None),
        ):
            status, body = client.request(
                "POST", "/estimate", {"op": "bam/index", "params": {"input": str(path)}}
            )
            assert status == 200 and not body["ready"]
            issue = body["diagnostics"][0]
            assert issue["code"] == code and issue.get("repair_op") == repair
            assert issue["path"] == str(path)
        assert client.request(
            "POST",
            "/estimate",
            {
                "op": "bam/sort",
                "params": {"input": str(reads)},
            },
        )[1]["ready"]
        _, converted = client.request(
            "POST", "/estimate", {"op": "bam/to-bam", "params": {"input": str(reads)}}
        )
        assert any(
            row.get("repair_op") == "bam/sort" for row in converted["diagnostics"]
        )


@needs_tools("samtools")
def test_2003_preflight_checks_cram_reference_without_indexing_fasta(
    tmp_path: Path,
) -> None:
    source = write_fasta(tmp_path / "original.fa", {"1": "A" * 1000}, assembly="GRCh38")
    wrong = write_fasta(tmp_path / "wrong.fa", {"1": "C" * 1000}, assembly="GRCh38")
    unindexed = tmp_path / "not-indexed.fa"
    unindexed.write_bytes(source.read_bytes())
    bam = tmp_path / "reads.bam"
    _readiness_bam(bam)
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", source, "-o", cram, bam])
    with _serve(tmp_path, [tmp_path]) as client:

        def result(ref: Path | None) -> dict[str, object]:
            params = {"input": str(cram)}
            if ref:
                params["ref"] = str(ref)
            status, body = client.request(
                "POST", "/estimate", {"op": "bam/to-bam", "params": params}
            )
            assert status == 200 and isinstance(body, dict)
            return body

        assert result(source)["ready"]
        assert not result(wrong)["ready"]
        status, wrong_body = client.request(
            "POST",
            "/estimate",
            {"op": "bam/to-bam", "params": {"input": str(cram), "ref": str(wrong)}},
        )
        assert status == 200
        assert {d["code"]: d.get("repair_op") for d in wrong_body["diagnostics"]}[
            "reference_mismatch"
        ] == "ref/library-list"
        assert result(unindexed)["ready"]
        assert not Path(f"{unindexed}.fai").exists()
        source.unlink()
        status, no_fasta = client.request(
            "POST",
            "/estimate",
            {"op": "bam/to-bam", "params": {"input": str(cram)}},
        )
        assert status == 200 and no_fasta["ready"]
        assert {"assembly_unknown", "reference_unconfirmed"} <= {
            d["code"] for d in no_fasta["diagnostics"]
        }
        index = Path(f"{cram}.crai")
        index.touch()
        status, bad_index = client.request(
            "POST",
            "/estimate",
            {
                "op": "info/coverage-sample",
                "params": {"input": str(cram)},
            },
        )
        assert status == 200 and not bad_index["ready"]
        assert bad_index["diagnostics"][0]["code"] == "index_mismatch"
        assert not index.stat().st_size
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_htslib
def test_2003_preflight_hints_for_bgzip_and_truncated_bcf(tmp_path: Path) -> None:
    variants = tmp_path / "variants.vcf"
    variants.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t1\t.\tA\tG\t.\tPASS\t.\n",
        encoding="utf-8",
    )
    bcf = tmp_path / "variants.bcf"
    raw = tmp_path / "raw.bcf"
    run_command(["bcftools", "view", "-Ou", "-o", raw, variants])
    run_command(["bcftools", "view", "-Ob", "-o", bcf, variants])
    bcf.write_bytes(bcf.read_bytes()[:-28])
    with _serve(tmp_path, [tmp_path]) as client:
        for path, code, repair in (
            (variants, "variant_not_indexable", "vcf/bgzf"),
            (bcf, "variant_eof_missing", None),
        ):
            status, body = client.request(
                "POST",
                "/estimate",
                {
                    "op": "vcf/index",
                    "params": {"vcf_input": str(path)},
                },
            )
            assert status == 200 and not body["ready"]
            assert body["diagnostics"][0]["code"] == code
            assert body["diagnostics"][0].get("repair_op") == repair
        _, regional = client.request(
            "POST",
            "/estimate",
            {"op": "vep/run", "params": {"input": str(raw), "region": "1:1-10"}},
        )
        assert any(
            row["code"] == "index_missing"
            and row["severity"] == "error"
            and row.get("repair_op") == "vcf/index"
            for row in regional["diagnostics"]
        )


def test_2003_filter_preflight_checks_the_effective_vcf_input(tmp_path: Path) -> None:
    missing = tmp_path / "missing.vcf"
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh37\n"
        "##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path]) as client:
        for params, code in (
            ({}, "missing_input"),
            ({"vcf_input": str(missing)}, "input_unavailable"),
        ):
            status, result = client.request(
                "POST", "/estimate", {"op": "vcf/filter", "params": params}
            )
            assert status == 200 and not result["ready"]
            assert result["diagnostics"][0]["code"] == code
        status, result = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/filter",
                "params": {"vcf_input": str(vcf), "input": str(missing)},
            },
        )
        assert status == 200 and result["ready"]
        assert result["diagnostics"][0]["code"] == "variant_reference_metadata_invalid"
        assert client.request("GET", "/jobs")[1]["jobs"] == []


@needs_tools("samtools")
def test_2003_preflight_accepts_structural_callers_reference_subset(
    tmp_path: Path,
) -> None:
    bam = tmp_path / "reads.bam"
    _readiness_bam(bam, decoy=True)
    fasta = write_fasta(tmp_path / "subset.fa", {"1": "A" * 1000})
    params = {"input": str(bam), "ref": str(fasta)}
    with _serve(tmp_path, [tmp_path]) as client:
        for operation, ready in (("vcf/cnv", True), ("vcf/snp", False)):
            status, body = client.request(
                "POST", "/estimate", {"op": operation, "params": params}
            )
            assert status == 200 and body["ready"] is ready
        assert "reference_mismatch" in {item["code"] for item in body["diagnostics"]}


@needs_htslib
def test_2003_preflight_checks_additional_merge_inputs(tmp_path: Path) -> None:
    first = tmp_path / "first.vcf"
    second = tmp_path / "second.vcf"
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr20,length={}>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    first.write_text(header.format(1000), encoding="utf-8")
    second.write_text(header.format(1001), encoding="utf-8")
    with _serve(tmp_path, [tmp_path]) as client:
        _, plain = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/merge",
                "params": {"vcf_input": str(first), "extra_vcf": [str(second)]},
            },
        )
        assert any(row.get("repair_op") == "vcf/bgzf" for row in plain["diagnostics"])
        status, body = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/merge",
                "params": {
                    "vcf_input": bgzip_index(first),
                    "extra_vcf": [bgzip_index(second)],
                },
            },
        )
        assert status == 200 and not body["ready"]
        assert (body["diagnostics"][0]["code"], body["diagnostics"][0]["field"]) == (
            "assembly_mismatch",
            "extra_vcf",
        )


@needs_tools("samtools")
def test_2003_trio_preflight_honors_the_proband_override(tmp_path: Path) -> None:
    child = tmp_path / "child.bam"
    _readiness_bam(child)
    request = {
        "op": "vcf/trio",
        "params": {"proband": str(child), "vcf_input": str(tmp_path / "unused.vcf")},
    }
    with _serve(tmp_path, [tmp_path]) as client:
        status, result = client.request("POST", "/estimate", request)
        assert status == 200 and result["ready"]
        child.unlink()
        status, result = client.request("POST", "/estimate", request)
        assert status == 200 and not result["ready"]
        assert result["diagnostics"][0]["field"] == "proband"


@needs_tools("samtools")
def test_1998_realign_preflight_uses_the_actual_output_profile(tmp_path: Path) -> None:
    reads = tmp_path / "sample.bam"
    _readiness_bam(reads, copies=100)
    with _serve(tmp_path, [tmp_path]) as client:
        base = {"input": str(reads)}
        status, bam = client.request(
            "POST", "/estimate", {"op": "realign", "params": base}
        )
        assert status == 200 and bam["ready"] and bam["steps"]
        status, cram = client.request(
            "POST",
            "/estimate",
            {"op": "realign", "params": {**base, "output_profile": "archive"}},
        )
    assert status == 200 and cram["ready"]
    assert 0 < cram["output_bytes"] < bam["output_bytes"]


@pytest.mark.parametrize("full", [False, True])
def test_929_job_projections_preserve_omission_and_extension_data(full: bool) -> None:
    job = Job("example", "info", "query", {"input": "sample.bam"})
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


def test_929_http_response_schemas_match_live_discovery_and_errors(
    tmp_path: Path,
) -> None:
    table = tmp_path / "example_variants.tsv"
    table.write_text("chrom\tpos\tgene\nchr1\t100\tBRCA1\n", encoding="utf-8")
    with _serve(tmp_path, [tmp_path]) as client:
        for route, model in (
            ("/health", "Health"),
            ("/", "Index"),
            ("/ops", "Operations"),
            ("/ops/info", "OperationDescription"),
            ("/jobs", "Jobs"),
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


def test_1023_variant_pages_with_acmg_classes_carry_the_research_disclaimer(
    tmp_path: Path,
) -> None:
    """PR #1023 review: query_variants returned automated P/LP classes without
    the research-only caveat the table's metadata carries."""
    table = tmp_path / "acmg_annotated_variants.tsv"
    table.write_text(
        "chrom\tpos\tgene\tacmg_class\nchr1\t100\tMUTYH\tLP\nchr1\t200\tGENEX\t\n",
        encoding="utf-8",
    )
    with _serve(tmp_path, [tmp_path]) as client:
        status, body = client.request("GET", f"/variants?path={table}")
        assert status == 200
        validate(body, "VariantPage")
        assert body["disclaimer"].startswith("Research use only; not a diagnosis")
        for query in ("columns=chrom,pos", "gene=GENEX"):
            status, body = client.request("GET", f"/variants?path={table}&{query}")
            assert status == 200
            assert "disclaimer" not in body


def test_1284_variant_pages_return_in_silico_score_columns(tmp_path: Path) -> None:
    """Issue 1284: projected scores remain typed, and missing scores stay absent."""
    table = tmp_path / "sample_variants.tsv"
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
    with _serve(tmp_path, [tmp_path]) as client:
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

    mcp = Mcp("--allow", str(tmp_path))
    try:
        result = mcp.call("query_variants", path=str(table), columns=columns)
        assert result["structuredContent"]["rows"] == expected
    finally:
        assert mcp.close() == 0


def test_1289_variant_pages_return_read_phase_and_gnomad_columns(
    tmp_path: Path,
) -> None:
    """Issue 1289: /v1/variants (and MCP query_variants, which shares it) can
    select the new columns, typed, and leave out empty ones."""
    table = tmp_path / "sample_variants.tsv"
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
    with _serve(tmp_path, [tmp_path]) as client:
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
