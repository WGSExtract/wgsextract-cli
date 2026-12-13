"""Verify conversions and preserve their sources unless removal is confirmed (#2005)."""

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from tests.consent_worker import read_worker_access
from tests.fake_sambamba import fake_sambamba
from tests.htslib_helpers import needs_htslib, needs_tools, sam_to_bam, write_fasta
from tests.server_data import fake_data as fake_data
from tests.server_data import slow_coverage as slow_coverage
from tests.server_fast_runtime import (
    install_fast_server_workers,
    recorded_worker_command,
)
from tests.server_helpers import _serve
from tests.server_helpers import work as work
from tests.test_server_library_visibility import _library_files
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.api import CancelToken
from wgsextract_cli.api._server_bam import RemoveSourceParams, remove_source
from wgsextract_cli.core import users_workspace
from wgsextract_cli.core.alignment.cram_header import read_cram_header
from wgsextract_cli.core.artifacts import edge, input_artifact
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.result_files import FileRecord, fingerprint
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server import library_lineage
from wgsextract_cli.server.job_history import JobHistoryPolicy
from wgsextract_cli.server.job_record import Job, save_record

pytestmark = [needs_htslib, pytest.mark.shared_fake_data]


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    install_tool_version_cache(monkeypatch)
    yield


def test_1992_saved_conversion_matches_the_current_source_after_restart(
    tmp_path: Path, work: Path
) -> None:
    ref = write_fasta(work / "reference.fa", {"chr1": "A" * 200})
    people = work / "mygenomes"
    alice = people / "Alice"
    bob = people / "Bob"
    alice.mkdir(parents=True)
    bob.mkdir()
    original = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:200",
                "read\t0\tchr1\t11\t60\t5M\t*\t0\t0\tAAAAA\tIIIII",
            ],
            alice / "same.bam",
        )
    )
    other = bob / original.name
    other.write_bytes(original.read_bytes())

    def route(source: Path) -> str:
        return f"/jobs?{urlencode({'source': str(source)})}"

    with _serve(tmp_path, [work]) as http:
        status, queued = http.request(
            "POST",
            "/ops/bam/to-cram",
            {
                "input": str(original),
                "ref": str(ref),
                "outdir": str(alice / "WGSEv6" / "convert-run"),
            },
        )
        assert status == 202
        job_id = queued["id"]
        _, result = http.request("GET", f"/jobs/{job_id}?wait=30")
        assert result["status"] == "succeeded", result
        output = Path(result["result"]["outputs"][0]["path"])
        _, found = http.request("GET", route(original))
        assert [job["id"] for job in found["jobs"]] == [job_id]
        _, library = http.request("GET", "/library")
        people_names = {person["name"] for person in library["people"]}
        assert people_names == {"Alice", "Bob"}

    with _serve(tmp_path, [work], history_policy=JobHistoryPolicy(0, 0)) as http:
        _, found = http.request("GET", route(original))
        assert [job["id"] for job in found["jobs"]] == [job_id]
        for query in ("source=", "source", "source=a&source="):
            status, rejection = http.request("GET", f"/jobs?{query}")
            assert (status, rejection["error"]["code"]) == (400, "usage")
        assert http.request("GET", route(other)) == (200, {"jobs": []})
        assert http.request("GET", route(tmp_path / "outside.bam"))[0] == 403
        output.rename(output.with_suffix(".missing"))
        assert http.request("GET", route(original)) == (200, {"jobs": []})
        output.with_suffix(".missing").rename(output)
        original.write_bytes(b"replacement")
        assert http.request("GET", route(original)) == (200, {"jobs": []})


@pytest.mark.parametrize("paired", [False, True], ids=["single-end", "paired-end"])
def test_fastq_to_ubam_reopens_as_saved_conversion_after_restart(
    tmp_path: Path, work: Path, paired: bool
) -> None:
    r1, r2 = work / "reads_R1.fq", work / "reads_R2.fq"
    r1.write_text("@read\nACGT\n+\nIIII\n", encoding="ascii")
    if paired:
        r2.write_text("@read\nTGCA\n+\nIIII\n", encoding="ascii")
    sources = [r1, r2] if paired else [r1]

    def route(source: Path) -> str:
        return f"/jobs?{urlencode({'source': str(source)})}"

    with _serve(tmp_path, [work]) as http:
        status, job = http.request(
            "POST",
            "/ops/bam/to-ubam?wait=60",
            {
                "r1": str(r1),
                **({"r2": str(r2)} if paired else {}),
                "outdir": str(work / "converted"),
                "network": "off",
                "threads": 1,
            },
        )
        assert status == 200 and job["status"] == "succeeded", job

    with _serve(tmp_path, [work]) as http:
        for source in sources:
            status, result = http.request("GET", route(source))
            assert status == 200
            assert [row["id"] for row in result["jobs"]] == [job["id"]]

        changed = r2 if paired else r1
        changed.write_text("@replacement\nTGCA\n+\nIIII\n", encoding="ascii")
        for source in sources:
            assert http.request("GET", route(source)) == (200, {"jobs": []})


def test_1992_guided_convert_runs_offline_without_replacing_its_source(
    tmp_path: Path,
) -> None:
    ref = write_fasta(tmp_path / "reference.fa", {"chr1": "A" * 200})
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:200",
            "@RG\tID:run1\tSM:fixture\tPL:ILLUMINA",
            *(
                f"pair{number}\t{flag}\tchr1\t{pos}\t60\t5M\t=\t{mate}\t{span}"
                "\tAAAAA\tIIIII\tRG:Z:run1"
                for number in range(40)
                for flag, pos, mate, span in ((99, 11, 51, 45), (147, 51, 11, -45))
            ),
            "single\t0\tchr1\t101\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run1",
        ],
        tmp_path / "fixture.bam",
    )
    original = Path(bam).read_bytes()
    samtools = get_tool_path("samtools")
    assert samtools is not None
    library = tmp_path / "library"
    genomes = library / "genomes"
    genomes.mkdir(parents=True)
    other_ref = write_fasta(genomes / "hg38.fa", {"chr1": "A" * 200})
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker_command(
        trace, online_only=[other_ref, Path(f"{other_ref}.fai")]
    )
    with (
        scoped_config(config),
        _serve(tmp_path, [tmp_path], worker_command=worker) as client,
    ):

        def convert(
            op: str, source: str = bam, **options: str | float
        ) -> dict[str, Path]:
            status, schema = client.request("GET", f"/ops/{op}")
            assert status == 200 and schema["kind"] == "job", schema
            job_id = str(uuid4())
            outdir = tmp_path / "WGSEv6" / f"convert-{job_id}"
            status, queued = client.request(
                "POST",
                f"/ops/{op}",
                {
                    "input": source,
                    "ref": str(ref),
                    "outdir": str(outdir),
                    "network": "off",
                    "threads": 1,
                    **(
                        {"se": str(outdir / "unpaired.fastq.gz")}
                        if op == "bam/unalign"
                        else {}
                    ),
                    **options,
                },
                headers={"X-WGSE-Job-ID": job_id},
            )
            assert status == 202 and queued["id"] == job_id, queued
            status, job = client.request("GET", f"/jobs/{job_id}?wait=30")
            assert status == 200 and job["status"] == "succeeded", job
            read_worker_access(trace).assert_disclosed()
            trace.unlink()  # The next conversion must supply its own trace.
            return {
                item["role"]: Path(item["path"]) for item in job["result"]["outputs"]
            }

        cram = convert("bam/to-cram", cram_version="3.0")["alignment"]
        cram_bytes = cram.read_bytes()
        round_trip = convert("bam/to-bam", str(cram))["alignment"]
        sorted_bam = convert("reads/sort")["sorted_alignment"]
        subset = convert("reads/subset", str(cram), fraction=0.5)["subset_bam"]
        fastqs = convert("bam/unalign")
        unaligned = convert("bam/to-ubam", str(cram))["unaligned_bam"]
        status, denied = client.request(
            "POST",
            "/ops/bam/to-cram",
            {"input": bam, "outdir": str(tmp_path.parent / "outside")},
        )
        assert status == 403 and denied["error"]["code"] == "path_not_allowed", denied

    def count(path: Path, *flags: str) -> int:
        return int(subprocess.check_output([samtools, "view", "-c", *flags, str(path)]))

    assert count(round_trip) == count(sorted_bam) == 81
    assert 0 < count(subset) < 81
    assert count(unaligned, "-f", "4") == 81
    assert all(fastqs[role].is_file() for role in ("fastq_r1", "fastq_r2"))
    assert gzip.decompress(fastqs["fastq_single"].read_bytes()).startswith(b"@single\n")
    assert Path(bam).read_bytes() == original
    assert cram.read_bytes() == cram_bytes


@pytest.fixture
def alignment(tmp_path):
    return _alignment(tmp_path.resolve())


def _alignment(root, *, known_reference=True):
    bases = "ACGT" * 100
    ref = write_fasta(root / "reference.fa", {"chr1": bases})
    m5 = hashlib.md5(bases.encode(), usedforsecurity=False).hexdigest()
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:400" + (f"\tM5:{m5}" if known_reference else ""),
            "@RG\tID:group\tSM:fixture\tPL:ILLUMINA",
            "read1\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:group\tMD:Z:4\tNM:i:0",
            "read2\t1024\tchr1\t9\t40\t4M\t*\t0\t0\tACGT\tHHHH\tRG:Z:group\tfx:f:0.50000006\tbt:B:f,0.49999997,0.50000006",
            "read3\t4\t*\t0\t0\t*\t*\t0\t0\tACGT\tHHHH\tRG:Z:group",
        ],
        root / "input.bam",
    )
    return Path(bam), ref


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows chmod does not revoke directory writes"
)
@pytest.mark.parametrize("choice", ["default", "settings", "per-run", "read-only"])
def test_guided_fastq_export_isolates_outputs_inside_the_selected_location(
    choice,
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    bam, _ = _alignment(source)
    workspace = tmp_path / "workspace"
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    configured, requested = tmp_path / "configured", tmp_path / "chosen"
    output = {
        "default": source / "WGSEv6",
        "settings": configured,
        "per-run": requested,
        "read-only": source / "WGSEv6",
    }[choice]
    config = tmp_path / "config.toml"
    config.write_text(
        f"output_directory = {json.dumps(str(configured))}\n"
        if choice in {"settings", "per-run"}
        else "",
        encoding="utf-8",
    )
    mode = source.stat().st_mode
    if choice == "read-only":
        source.chmod(0o555)
    try:
        job_id = str(uuid4())
        run = output / f"convert-{job_id}"
        explicit = {"outdir": str(run)} if choice == "per-run" else {}
        params = {
            "input": str(bam),
            "se": "unpaired.fastq.gz",
            "network": "off",
            "threads": 1,
            **explicit,
        }
        headers = {"X-WGSE-Origin": '{"surface":"guided"}', "X-WGSE-Job-ID": job_id}
        with (
            scoped_config(config),
            _serve(tmp_path, [source, configured, requested]) as client,
        ):
            estimate_status, estimate = client.request(
                "POST",
                "/estimate",
                {"op": "bam/unalign", "params": params},
                headers=headers,
            )
            status, job = client.request(
                "POST",
                "/ops/bam/unalign?wait=30&full=1",
                params,
                headers=headers,
            )
        if choice == "read-only":
            assert estimate_status == 200 and not estimate["ready"], estimate
            assert any(
                issue["code"] == "output_not_writable"
                and issue["field"] == "outdir"
                and issue.get("path") == str(source)
                for issue in estimate["diagnostics"]
            ), estimate
            assert status == 403 and job["error"]["code"] == "output_not_writable", job
            assert not (source / "WGSEv6").exists()
            assert not (workspace / "output").exists()
            return
        assert (
            estimate_status == 200
            and estimate["params"]["outdir"] == job["params"]["outdir"]
        ), estimate
        assert status == 200 and job["status"] == "succeeded", job
        files = {item["role"]: Path(item["path"]) for item in job["result"]["outputs"]}
        assert {file.parent for file in files.values()} == {run}
        assert files["fastq_single"] == run / "unpaired.fastq.gz"
        assert (
            b"@read1"
            in gzip.decompress(files["fastq_single"].read_bytes()).splitlines()
        )
        assert (source / "WGSEv6").exists() == (choice == "default")
    finally:
        source.chmod(mode)


def _job(client, op, **params):
    status, job = client.request("POST", f"/ops/{op}?wait=60", params)
    assert status == 200, job
    return job


def _convert(client, source, ref, op="bam/to-cram", **options):
    job = _job(
        client,
        op,
        input=str(source),
        ref=str(ref),
        outdir=str(source.parent / "converted"),
        threads=1,
        **options,
    )
    assert job["status"] == "succeeded", job
    return job


def _verify(client, conversion):
    return _job(client, "bam/verify-conversion", conversion_job_id=conversion["id"])


def _single_sample_cram(work: Path) -> tuple[Path, Path]:
    fasta = write_fasta(work / "reference.fa", {"chr1": "A" * 100})
    sam, cram = work / "reads.sam", work / "reads.cram"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:100\n"
        "@RG\tID:rg\tSM:Alice\n"
        "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:rg\n",
        encoding="ascii",
    )
    run_command(["samtools", "view", "-C", "-T", fasta, "-o", cram, sam])
    return cram, fasta


def test_2061_single_sample_cram_lineage_requires_current_saved_identity(
    tmp_path: Path, work: Path
) -> None:
    cram, fasta = _single_sample_cram(work)
    with _serve(tmp_path, [work]) as http:
        job = _convert(http, cram, fasta, "bam/to-bam")
        files = _library_files(http)
        converted = files["reads.bam"]
        assert converted["source_ids"] == [files[cram.name]["id"]]
        assert converted["person_sources_complete"] is True

    record_path = tmp_path / "state" / "jobs" / f"{job['id']}.json"
    saved = json.loads(record_path.read_text(encoding="utf-8"))
    [source] = [entry for entry in saved["result"]["inputs"] if entry["kind"] == "cram"]
    assert source["artifact"]["samples"] == []
    with _serve(tmp_path, [work]) as http:
        assert _library_files(http)["reads.bam"]["person_sources_complete"] is True

        # The same server must reject a replacement with an unchanged size and mtime.
        info = cram.stat()
        payload = cram.read_bytes()
        cram.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
        os.utime(cram, ns=(info.st_atime_ns, info.st_mtime_ns))
        assert _library_files(http)["reads.bam"]["person_sources_complete"] is False


def _saved_library_result(
    tmp_path: Path,
    op: str,
    source: FileRecord,
    output: FileRecord,
    *,
    metrics: dict[str, object] | None = None,
    **params: str,
) -> str:
    job = Job(
        str(uuid4()),
        op,
        "job",
        params,
        status="succeeded",
        result={
            "inputs": [asdict(source)],
            "outputs": [asdict(output)],
            "metrics": metrics or {},
        },
    )
    directory = tmp_path / "state" / "jobs"
    directory.mkdir(parents=True, exist_ok=True)
    save_record(directory, job.record())
    return job.id


@pytest.mark.parametrize(
    ("op", "suffix", "extra_params", "multisample", "reusable"),
    [
        ("reads/extract", ".bam", {"region": "ymt"}, None, True),
        ("reads/extract", ".bam", {"region": "mt"}, None, False),
        ("reads/extract", ".bam", {"region": "y"}, None, False),
        ("reads/extract", ".bam", {"region": "chr1:1-100"}, None, False),
        ("reads/extract", ".bam", {"literal_region": "ymt"}, None, False),
        ("consensus/dfasta", ".bam", {}, None, True),
        ("consensus/dfasta", ".g.vcf.gz", {}, False, True),
        ("consensus/dfasta", ".g.vcf.gz", {}, True, False),
        ("consensus/dfasta", ".g.vcf.gz", {}, None, False),
    ],
)
def test_2301_saved_genome_export_is_indexed_by_a_single_person_source(
    tmp_path: Path,
    work: Path,
    op: str,
    suffix: str,
    extra_params: dict[str, str],
    multisample: bool | None,
    reusable: bool,
) -> None:
    original = work / f"source{suffix}"
    original.write_bytes(b"fixture input")
    exported = work / (
        "source_Y_MT_T2T.bam" if op == "reads/extract" else "source.dfna"
    )
    exported.write_bytes(b"fixture output")
    job = _saved_library_result(
        tmp_path,
        op,
        FileRecord.describe(original, "input"),
        FileRecord.describe(exported, "output"),
        metrics={"vcf_multisample": multisample},
        input=str(original),
        **extra_params,
    )
    with _serve(tmp_path, [work]) as http:
        status, listing = http.request(
            "GET", f"/jobs?{urlencode({'source': str(original)})}"
        )
        assert status == 200
        assert [row["id"] for row in listing["jobs"]] == ([job] if reusable else [])
        if reusable and op == "reads/extract":
            detail_status, detail = http.request("GET", f"/jobs/{job}")
            assert detail_status == 200
            assert detail.get("recipe_selector") == "ymt"


@pytest.mark.parametrize(
    ("second_sample", "reusable"), [("Alice", True), ("Bob", False), (None, False)]
)
def test_2066_guided_lineage_requires_complete_single_sample_bam(
    tmp_path: Path, work: Path, second_sample: str | None, reusable: bool
) -> None:
    second_group = "@RG\tID:second\tPL:ILLUMINA"
    if second_sample is not None:
        second_group += f"\tSM:{second_sample}"
    bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:100",
            "@RG\tID:first\tSM:Alice",
            second_group,
            "a\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:first",
            "b\t0\tchr1\t2\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:second",
        ],
        work / "reads.bam",
    )
    source = FileRecord.describe(bam, "input")
    source.artifact = input_artifact(source)
    report = work / "lineage.tsv"
    report.write_text("Sample\tHaplogroup\nAlice\tH1\n", encoding="utf-8")
    job = _saved_library_result(
        tmp_path,
        "lineage/mt",
        source,
        FileRecord.describe(report, "haplogroup_report"),
        input=source.path,
    )
    with _serve(tmp_path, [work]) as http:
        status, result = http.request(
            "GET", f"/jobs?{urlencode({'source': source.path})}"
        )
        assert status == 200
        assert [row["id"] for row in result["jobs"]] == ([job] if reusable else [])
        assert http.request("GET", f"/jobs/{job}")[0] == 200


def test_2066_labelled_ubam_reopens_as_saved_conversion(
    tmp_path: Path, work: Path
) -> None:
    bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:100",
            "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII",
        ],
        work / "reads.bam",
    )
    with _serve(tmp_path, [work]) as http:
        job = _job(
            http,
            "bam/to-ubam",
            input=bam,
            sample="Alice",
            platform="ILLUMINA",
            outdir=str(work / "converted"),
        )
        assert job["status"] == "succeeded", job
        [output] = job["result"]["outputs"]
        header = run_command(
            ["samtools", "view", "-H", output["path"]], capture_output=True
        ).stdout
        assert "\tSM:Alice" in header
    with _serve(tmp_path, [work]) as http:
        status, result = http.request("GET", f"/jobs?{urlencode({'source': bam})}")
        assert status == 200
        assert [row["id"] for row in result["jobs"]] == [job["id"]]


def test_2061_large_library_does_not_reread_unchanged_alignment_evidence(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    seed, _ = _single_sample_cram(seed_dir)
    count = 260
    for index in range(count):
        source = work / f"reads-{index:03}.cram"
        shutil.copyfile(seed, source)
        kit = work / f"kit-{index:03}.raw"
        kit.write_text("rs1\t1\t1\tAA\n", encoding="ascii")
        _saved_library_result(
            tmp_path,
            "microarray",
            FileRecord.describe(source, "input"),
            FileRecord.describe(kit, "vendor_kit"),
            input=str(source),
        )

    reads: Counter[str] = Counter()

    def count_fingerprint(path: Path) -> str | None:
        reads["fingerprint"] += 1
        return fingerprint(path)

    def count_header(path: Path, *, limit: int) -> str | None:
        reads["header"] += 1
        return read_cram_header(path, limit=limit)

    monkeypatch.setattr(library_lineage, "fingerprint", count_fingerprint)
    monkeypatch.setattr(library_lineage, "read_cram_header", count_header)
    with _serve(tmp_path, [work]) as http:
        for _ in range(2):
            files = _library_files(http)
            assert (
                sum(
                    file.get("person_sources_complete") is True
                    for file in files.values()
                )
                == count
            )
            assert reads == {"fingerprint": count, "header": count}


@pytest.mark.parametrize("kind", ["bam", "cram"])
def test_2061_an_alignment_with_an_unnamed_read_group_is_not_single_sample(
    tmp_path: Path, work: Path, kind: str
) -> None:
    bam = sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:100",
            "@RG\tID:named\tSM:Alice",
            "@RG\tID:unnamed\tPL:ILLUMINA",
            "a\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:named",
            "b\t0\tchr1\t2\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:unnamed",
        ],
        work / "mixed.bam",
    )
    path = Path(bam)
    if kind == "cram":
        fasta = write_fasta(work / "reference.fa", {"chr1": "A" * 100})
        path = work / "mixed.cram"
        run_command(["samtools", "view", "-C", "-T", fasta, "-o", path, bam])
    source = FileRecord.describe(path, "input")
    source.artifact = input_artifact(source)
    assert source.artifact.samples == (["Alice"] if kind == "bam" else [])

    kit = work / "kit.raw"
    kit.write_text("rs1\t1\t1\tAA\n", encoding="ascii")
    _saved_library_result(
        tmp_path,
        "microarray",
        source,
        FileRecord.describe(kit, "vendor_kit"),
        input=str(path),
    )
    with _serve(tmp_path, [work]) as http:
        files = _library_files(http)
        assert files[kit.name]["source_ids"] == [files[path.name]["id"]]
        assert files[kit.name]["person_sources_complete"] is False


@pytest.mark.parametrize("op", ["reads/align", "reads/realign"])
def test_2061_alignment_output_sample_label_keeps_person_lineage(
    tmp_path: Path, work: Path, op: str
) -> None:
    records = []
    for name, label in (("original", "Alice"), ("aligned", "output-label")):
        bam = sam_to_bam(
            [
                "@SQ\tSN:chr1\tLN:100",
                f"@RG\tID:rg\tSM:{label}",
                "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:rg",
            ],
            work / f"{name}.bam",
        )
        record = FileRecord.describe(
            bam, "input" if name == "original" else "alignment"
        )
        record.artifact = input_artifact(record)
        records.append(record)
    source, output = records
    assert output.artifact is not None
    output.artifact.sources = [edge(source)]
    source_param = "r1" if op == "reads/align" else "input"
    _saved_library_result(
        tmp_path,
        op,
        source,
        output,
        sample="output-label",
        **{source_param: source.path},
    )
    with _serve(tmp_path, [work]) as http:
        files = _library_files(http)
        assert files["aligned.bam"]["source_ids"] == [files["original.bam"]["id"]]
        assert files["aligned.bam"]["person_sources_complete"] is True


@pytest.mark.parametrize("op", ["reads/merge", "bam/to-ubam"])
def test_2061_bam_output_sample_label_keeps_person_lineage(
    tmp_path: Path, work: Path, op: str
) -> None:
    sources = [
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:100",
                f"@RG\tID:run{index}\tSM:Alice\tPL:ILLUMINA",
                f"read{index}\t0\tchr1\t{index}\t60\t4M\t*\t0\t0\tAAAA\tIIII\tRG:Z:run{index}",
            ],
            work / f"reads-{index}.bam",
        )
        for index in range(1, 3 if op == "reads/merge" else 2)
    ]
    params = {"inputs": sources} if op == "reads/merge" else {"input": sources[0]}
    with _serve(tmp_path, [work]) as http:
        job = _job(
            http, op, **params, sample="output-label", outdir=str(work), threads=1
        )
        assert job["status"] == "succeeded", job
        files = _library_files(http)
        [output] = [file for file in files.values() if file.get("job") == job["id"]]
        assert set(output["source_ids"]) == {
            files[Path(source).name]["id"] for source in sources
        }
        assert output["person_sources_complete"] is True


@pytest.mark.parametrize("enabled", [False, True])
def test_guided_convert_reads_effective_move_opt_in_from_the_real_server(
    tmp_path, alignment, enabled
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=enabled) as client:
        conversion = _convert(client, bam, ref)
        verification = _verify(client, conversion)
        status, job = client.request("GET", f"/jobs/{verification['id']}")
        assert status == 200 and job["op"] == "bam/verify-conversion"
        receipt = job["result"]["details"]["verification"]
        assert receipt["conversion_job_id"] == conversion["id"]
        assert receipt["removable"] is True
        assert receipt["reference"] == str(ref)
        assert receipt["records"] == 3
        assert Path(receipt["index"]["path"]).is_file()
        endpoint = "/ops/bam/remove-source"
        status, capability = client.request("GET", endpoint)
        assert status == 200 and capability["destructive_allowed"] is enabled
        status, outcome = client.request(
            "POST",
            f"{endpoint}?wait=60",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        if enabled:
            assert status == 200 and outcome["status"] == "succeeded"
            recovery = Path(outcome["result"]["details"]["removal"]["recovery_path"])
            assert recovery.parent.parent == bam.parent
            assert not bam.exists()
            recovery.rename(bam)
        else:
            assert status == 403 and outcome["error"]["code"] == "destructive"
        assert (
            hashlib.sha256(bam.read_bytes()).hexdigest()
            == receipt["source"][0]["sha256"]
        )


def test_2005_verified_roundtrip_preserves_read_groups_and_moves_only_confirmed_source(
    tmp_path, alignment
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        cram_job = _convert(client, bam, ref)
        first = _verify(client, cram_job)
        assert first["status"] == "succeeded", first
        receipt = first["result"]["details"]["verification"]
        assert receipt["status"] == "equivalent"
        assert receipt["removable"] is True
        assert receipt["flag_counts"] == {"0": 1, "4": 1, "1024": 1}
        assert (
            receipt["source"][0]["sha256"]
            == hashlib.sha256(bam.read_bytes()).hexdigest()
        )
        cram = Path(receipt["outputs"][0]["path"])
        second = _verify(client, _convert(client, cram, ref, "bam/to-bam"))
        assert second["status"] == "succeeded", second
        delete = "/ops/bam/remove-source"
        for data, error in [
            ({"verification_job_id": first["id"]}, "usage"),
            (
                {"verification_job_id": first["id"], "confirmed": False},
                "confirmation_required",
            ),
        ]:
            status, body = client.request("POST", delete, data)
            assert status == 400
            assert body["error"]["code"] == error
        assert bam.is_file()
        removed = _job(
            client, "bam/remove-source", verification_job_id=first["id"], confirmed=True
        )
        assert removed["status"] == "succeeded", removed
        recovery = Path(removed["result"]["details"]["removal"]["recovery_path"])
        assert not bam.exists()
        assert (
            hashlib.sha256(recovery.read_bytes()).hexdigest()
            == receipt["source"][0]["sha256"]
        )
        assert cram.is_file()
        assert Path(f"{bam}.bai").is_file()
        status, body = client.request("POST", f"/jobs/{removed['id']}/rerun")
        assert status == 409
        assert body["error"]["code"] == "confirmation_required"

    with _serve(tmp_path, [tmp_path], history_policy=JobHistoryPolicy(0, 0)) as client:
        status, saved = client.request("GET", f"/jobs/{removed['id']}")
        assert status == 200 and saved["result"]["details"]["removal"][
            "recovery_path"
        ] == str(recovery)


@pytest.mark.skipif(sys.platform != "linux", reason="Uses sambamba on Linux")
@needs_tools("sambamba")
@pytest.mark.parametrize("crash_during", ["conversion", "verification"])
def test_conversion_verification_requires_a_matching_bai_after_sambamba_crash(
    tmp_path, monkeypatch, crash_during
):
    # A large gap produces different BAI bytes with the two indexers.
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 100_000})
    bam = Path(sam_to_bam([
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:100000",
        "r1\t0\tchr1\t10\t60\t1M\t*\t0\t0\tA\tI",
        "r2\t0\tchr1\t90000\t60\t1M\t*\t0\t0\tA\tI",
    ], tmp_path / "reads.bam"))  # fmt: skip
    sambamba = get_tool_path("sambamba")
    assert sambamba is not None
    crash = tmp_path / "crash-sambamba"
    fake_sambamba(
        tmp_path, monkeypatch, "os.kill(os.getpid(), signal.SIGSEGV)\n",
        subcommand="index",
        before=f"if not Path({str(crash)!r}).exists():\n"
               f"    os.execv({sambamba!r}, [{sambamba!r}, *sys.argv[1:]])\n",
    )  # fmt: skip
    with _serve(tmp_path, [tmp_path]) as client:
        cram_job = _convert(client, bam, ref)
        cram = Path(cram_job["result"]["outputs"][0]["path"])
        if crash_during == "conversion":
            crash.touch()
        conversion = _convert(client, cram, ref, "bam/to-bam")
        if crash_during == "conversion":
            crash.unlink()
            assert any(
                w["code"] == "sambamba_fallback"
                for w in conversion["result"]["warnings"]
            )
        else:
            crash.touch()
        verification = _verify(client, conversion)

    details = verification["result"]["details"]["verification"]
    if crash_during == "conversion":
        assert verification["status"] == "succeeded", verification
        assert details["removable"] is True
        assert not any(
            w["code"] == "sambamba_fallback"
            for w in verification["result"].get("warnings", [])
        )
    else:
        assert verification["status"] == "failed", verification
        assert details["removable"] is False
        assert verification["error"]["code"] == "index_mismatch"
        assert (
            "does not match a fresh samtools index" in verification["error"]["message"]
        )
        assert any(
            w["code"] == "sambamba_fallback" for w in verification["result"]["warnings"]
        )
    assert cram.is_file()


@pytest.mark.skipif(sys.platform != "linux", reason="Uses sambamba on Linux")
@needs_tools("sambamba")
def test_conversion_verification_rejects_bai_from_a_different_bam(
    tmp_path, alignment, monkeypatch
):
    bam, ref = alignment
    other_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:400",
            "other\t0\tchr1\t300\t60\t1M\t*\t0\t0\tT\tI",
        ],
        tmp_path / "other.bam",
    )
    other_index = Path(f"{other_bam}.bai")
    sambamba = get_tool_path("sambamba")
    assert sambamba is not None
    use_wrong_index = tmp_path / "use-wrong-index"
    fake_sambamba(
        tmp_path,
        monkeypatch,
        f"output.write_bytes(Path({str(other_index)!r}).read_bytes())\n",
        subcommand="index",
        before=(
            f"if not Path({str(use_wrong_index)!r}).exists():\n"
            f"    os.execv({sambamba!r}, [{sambamba!r}, *sys.argv[1:]])\n"
        ),
    )
    with _serve(tmp_path, [tmp_path]) as client:
        cram_job = _convert(client, bam, ref)
        cram = Path(cram_job["result"]["outputs"][0]["path"])
        use_wrong_index.touch()
        conversion = _convert(client, cram, ref, "bam/to-bam")
        use_wrong_index.unlink()
        verification = _verify(client, conversion)

    assert verification["status"] == "failed", verification
    assert verification["error"]["code"] == "index_mismatch"
    assert (
        "does not match a fresh sambamba or samtools index"
        in verification["error"]["message"]
    )
    details = verification["result"]["details"]["verification"]
    assert details["removable"] is False
    assert Path(details["index"]["path"]).read_bytes() == other_index.read_bytes()
    assert cram.is_file()


def test_2005_changed_original_and_failed_verification_never_authorize_removal(
    tmp_path, alignment
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        conversion = _convert(client, bam, ref)
        before = bam.stat()
        raw = bam.read_bytes()
        bam.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        os.utime(bam, ns=(before.st_atime_ns, before.st_mtime_ns))
        verification = _verify(client, conversion)
        assert verification["status"] == "failed"
        assert verification["error"]["code"] == "conversion_changed"
        assert verification["result"]["details"]["verification"]["removable"] is False
        status, body = client.request(
            "POST",
            "/ops/bam/remove-source",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        assert status == 409
        assert body["error"]["code"] == "verification_required"
        assert bam.is_file()


def test_2005_lossy_subsets_never_qualify_even_when_they_keep_every_read(
    tmp_path, alignment
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        conversion = _convert(client, bam, ref, region="chr1")
        # A region-restricted conversion is ineligible independently of the size.
        subset = _convert(client, bam, ref, "reads/subset", fraction=0.999)
        subset_path = subset["result"]["outputs"][0]["path"]
        counts = [
            run_command(["samtools", "view", "-c", path], capture_output=True).stdout
            for path in (bam, subset_path)
        ]
        assert counts[0] == counts[1]
        for job in (conversion, subset):
            verification = _verify(client, job)
            details = verification["result"]["details"]["verification"]
            assert details["status"] == "not_equivalent"
            assert details["removable"] is False
            status, body = client.request(
                "POST",
                "/ops/bam/remove-source",
                {"verification_job_id": verification["id"], "confirmed": True},
            )
            assert status == 409
            assert body["error"]["code"] == "verification_required"
        assert bam.is_file()


@pytest.mark.parametrize("changed", ["source", "output", "index", "reference"])
def test_2005_removal_refuses_changed_replacement_or_decoding_reference(
    tmp_path, alignment, changed
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification
        details = verification["result"]["details"]["verification"]
        target = {
            "source": bam,
            "output": Path(details["outputs"][0]["path"]),
            "index": Path(details["index"]["path"]),
            "reference": ref,
        }[changed]
        with target.open("ab") as stream:
            stream.write(b"\n")
        removal = _job(
            client,
            "bam/remove-source",
            verification_job_id=verification["id"],
            confirmed=True,
        )
        assert removal["status"] == "failed"
        assert removal["error"]["code"] == "conversion_changed"
        assert bam.is_file()


def test_2005_wrong_reference_cannot_verify_even_when_length_matches(
    tmp_path, alignment
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        conversion = _convert(client, bam, ref)
        ref.write_text(">chr1\n" + "T" * 400 + "\n")
        verification = _verify(client, conversion)
        assert verification["status"] == "failed"
        assert verification["error"]["code"] == "reference_mismatch"
        assert verification["result"]["details"]["verification"]["removable"] is False
        assert bam.is_file()


def test_2005_bam_without_its_own_reference_md5_cannot_authorize_removal(tmp_path):
    bam, ref = _alignment(tmp_path.resolve(), known_reference=False)
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "failed"
        assert verification["error"]["code"] == "reference_mismatch"
        assert not verification["result"]["details"]["verification"]["removable"]
        assert bam.is_file()


def test_2005_late_cancel_reports_the_completed_move(tmp_path, alignment):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path]) as client:
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification
    token = CancelToken()

    def cancel_after_move(event):
        if event.stage == "source_moved":
            token.cancel()

    with bound(conversion_evidence=verification["result"]["details"]["verification"]):
        result = remove_source(
            RemoveSourceParams(verification_job_id=verification["id"], confirmed=True),
            cancel=token,
            progress=cancel_after_move,
        )
    assert result.status == "ok"
    assert not bam.exists()
    assert Path(result.to_dict()["details"]["removal"]["recovery_path"]).is_file()


def test_2005_receipt_from_a_previous_server_session_is_not_current(
    tmp_path, alignment
):
    bam, ref = alignment
    with _serve(tmp_path, [tmp_path]) as client:
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification
        body = {"verification_job_id": verification["id"], "confirmed": True}
        status, error = client.request("POST", "/ops/bam/remove-source", body)
        assert status == 403
        assert error["error"]["code"] == "destructive"
    with _serve(tmp_path, [tmp_path], allow_destructive=True) as client:
        assert client.request("GET", f"/jobs/{verification['id']}")[0] == 200
        status, error = client.request("POST", "/ops/bam/remove-source", body)
        assert status == 409
        assert error["error"]["code"] == "verification_required"
        assert bam.is_file()


@pytest.mark.shared_fake_data
@pytest.mark.parametrize("separate_server", [False, True])
def test_2005_removal_refuses_an_overlapping_job(
    tmp_path, alignment, slow_coverage, separate_server
):
    bam, ref = alignment
    with ExitStack() as servers:
        client = servers.enter_context(
            _serve(tmp_path, [tmp_path], max_jobs=2, allow_destructive=True)
        )
        competing = (
            servers.enter_context(_serve(tmp_path / "other", [tmp_path]))
            if separate_server
            else client
        )
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification
        status, job = competing.request(
            "POST",
            "/ops/info/calculate-coverage",
            {
                "input": str(bam),
                "ref": str(ref),
                "outdir": str(bam.parent / "coverage"),
            },
        )
        assert status == 202
        assert job["status"] == "running"
        status, error = client.request(
            "POST",
            "/ops/bam/remove-source",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        assert status == 409
        assert error["error"]["code"] == "in_use"
        assert bam.is_file()


def test_2652_remove_source_refuses_catalogued_lab_original_and_allows_generated_source(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core.mygenomes.catalog import create_entry
    from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file

    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    alice = create_entry("Alice", "genome", mg_root)
    lab_bam, ref = _alignment(alice.folder.resolve())
    original_bytes = lab_bam.read_bytes()
    add_files(alice, [catalog_file(lab_bam, mg_root)])
    rec = alice.find(lab_bam)
    assert rec is not None
    rec.origin = "lab"
    alice.save()

    with _serve(
        tmp_path,
        [mg_root],
        browse_roots=[mg_root],
        mygenomes_root=mg_root,
        allow_destructive=True,
    ) as client:
        # Verified conversion of a catalogued lab original must never move the lab file.
        conversion = _job(
            client,
            "bam/to-cram",
            input=str(lab_bam),
            ref=str(ref),
            outdir=str(alice.folder / "WGSEv6" / "convert-run"),
            threads=1,
        )
        assert conversion["status"] == "succeeded", conversion
        verification = _verify(client, conversion)
        assert verification["status"] == "succeeded", verification
        status, refused = client.request(
            "POST",
            "/ops/bam/remove-source",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert lab_bam.is_file()
        assert lab_bam.read_bytes() == original_bytes
        assert not list(lab_bam.parent.glob(".wgse-removed-*"))

        # Verified conversion of a generated CRAM (inside WGSEv6/) is still removable.
        cram = Path(
            verification["result"]["details"]["verification"]["outputs"][0]["path"]
        )
        back_to_bam = _job(
            client,
            "bam/to-bam",
            input=str(cram),
            ref=str(ref),
            outdir=str(alice.folder / "WGSEv6" / "roundtrip-run"),
            threads=1,
        )
        assert back_to_bam["status"] == "succeeded", back_to_bam
        back_verification = _verify(client, back_to_bam)
        assert back_verification["status"] == "succeeded", back_verification
        removed = _job(
            client,
            "bam/remove-source",
            verification_job_id=back_verification["id"],
            confirmed=True,
        )
        assert removed["status"] == "succeeded", removed
        assert not cram.exists()
        assert Path(removed["result"]["details"]["removal"]["recovery_path"]).is_file()
        assert lab_bam.is_file()
        assert lab_bam.read_bytes() == original_bytes


def test_2652_remove_source_refuses_registry_lab_mark(tmp_path: Path) -> None:
    root = tmp_path / "genomes"
    root.mkdir()
    bam, ref = _alignment(root.resolve())
    original_bytes = bam.read_bytes()

    with _serve(
        tmp_path, [root], browse_roots=[root], allow_destructive=True
    ) as client:
        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {f["name"]: f for p in library["people"] for f in p["files"]} | {
            f["name"]: f for f in library["unassigned"]
        }
        status, _ = client.request(
            "POST",
            "/library/files/origin",
            {
                "version": library["version"],
                "file_ids": [files[bam.name]["id"]],
                "origin": "lab",
            },
        )
        assert status == 200

        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification
        status, refused = client.request(
            "POST",
            "/ops/bam/remove-source",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        assert (status, refused["error"]["code"]) == (403, "lab_file_protected")
        assert bam.is_file()
        assert bam.read_bytes() == original_bytes
        assert not list(bam.parent.glob(".wgse-removed-*"))


def test_2652_remove_source_serializes_with_set_file_origins_and_rechecks_before_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    from wgsextract_cli.core.errors import WGSExtractError
    from wgsextract_cli.server import library_registry
    from wgsextract_cli.server.conversion_jobs import library_provenance_lock

    root = tmp_path / "genomes"
    root.mkdir()
    bam, ref = _alignment(root.resolve())
    original_bytes = bam.read_bytes()

    arm = tmp_path / "arm-gate"
    worker_paused = tmp_path / "worker-paused"
    release_worker = tmp_path / "release-worker"
    gated_worker = """
import pathlib, runpy, sys, time
arm, paused, release = map(pathlib.Path, sys.argv[1:4])
if arm.exists():
    paused.write_text("paused", encoding="ascii")
    while not release.exists():
        time.sleep(0.01)
runpy.run_module("wgsextract_cli.server.worker", run_name="__main__")
"""
    in_origin_edit = threading.Event()
    finish_origin_edit = threading.Event()
    real_apply_origin_batch = library_registry.apply_origin_batch

    def gated_apply_origin_batch(*args: object, **kwargs: object) -> None:
        in_origin_edit.set()
        assert finish_origin_edit.wait(timeout=15), (
            "set_file_origins gate was not released"
        )
        real_apply_origin_batch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        library_registry, "apply_origin_batch", gated_apply_origin_batch
    )

    with _serve(
        tmp_path,
        [root],
        browse_roots=[root],
        allow_destructive=True,
        worker_command=[
            sys.executable,
            "-c",
            gated_worker,
            str(arm),
            str(worker_paused),
            str(release_worker),
        ],
    ) as client:
        verification = _verify(client, _convert(client, bam, ref))
        assert verification["status"] == "succeeded", verification

        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {f["name"]: f for p in library["people"] for f in p["files"]} | {
            f["name"]: f for f in library["unassigned"]
        }
        bam_id = files[bam.name]["id"]

        # Admit bam/remove-source while unmarked, then race set_file_origins("lab")
        # against the worker before it can move the source.
        arm.touch()
        status, queued = client.request(
            "POST",
            "/ops/bam/remove-source",
            {"verification_job_id": verification["id"], "confirmed": True},
        )
        assert status == 202, queued

        origin_result: list[tuple[int, object]] = []
        editor = threading.Thread(
            target=lambda: origin_result.append(
                client.request(
                    "POST",
                    "/library/files/origin",
                    {
                        "version": library["version"],
                        "file_ids": [bam_id],
                        "origin": "lab",
                    },
                )
            ),
            daemon=True,
        )
        try:
            deadline = time.monotonic() + 15
            while not worker_paused.exists():
                assert time.monotonic() < deadline, "remove-source worker did not start"
                time.sleep(0.01)

            editor.start()
            assert in_origin_edit.wait(timeout=15), (
                "set_file_origins did not acquire the provenance lock"
            )
            with pytest.raises(WGSExtractError, match="Timed out waiting for lock"):
                with library_provenance_lock(
                    tmp_path / "state" / "library.json", timeout=0
                ):
                    pass
            release_worker.touch()

            deadline = time.monotonic() + 15
            current: dict[str, object] = {}
            stage = None
            while time.monotonic() < deadline:
                _, current = client.request("GET", f"/jobs/{queued['id']}")
                progress = current.get("progress")
                stage = progress.get("stage") if isinstance(progress, dict) else None
                if stage == "check_receipt" or current["status"] != "running":
                    break
                time.sleep(0.01)
            assert stage == "check_receipt", f"unexpected worker state: {current}"
            assert current["status"] == "running"
            assert bam.is_file()
        finally:
            release_worker.touch()
            finish_origin_edit.set()
            if editor.is_alive():
                editor.join(timeout=15)

        assert origin_result and origin_result[0][0] == 200, origin_result
        status, finished = client.request("GET", f"/jobs/{queued['id']}?wait=30")
        assert status == 200
        assert finished["status"] == "failed", finished
        assert finished["error"]["code"] == "lab_file_protected"
        assert bam.is_file()
        assert bam.read_bytes() == original_bytes
        assert not list(bam.parent.glob(".wgse-removed-*"))
