"""CLI, API, and server tests for ``vcf sort`` and unsorted VCF Library repair."""

from __future__ import annotations

import contextlib
import gzip
import itertools
import os
import shutil
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.disk_volumes import GIB, Volumes
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_tools
from tests.old_bcftools import use_bcftools_124
from tests.server_helpers import Client, _serve
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli import api
from wgsextract_cli.api import CommandFailed
from wgsextract_cli.api.vcf_specs.files import VcfSortParams
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.core.vcf_repair import (
    COPY_NAMES_TAKEN,
    FOLDER_NOT_WRITABLE,
    copy_conflict_repair,
    vcf_sort_memory,
    vcf_sort_memory_bytes,
)
from wgsextract_cli.main import main
from wgsextract_cli.server.disk_reservations import estimate_job_disk
from wgsextract_cli.server.operation_specs import find_spec as find_operation

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_FOLDER_SEQ = itertools.count(1)


@pytest.fixture(autouse=True)
def _fast_vcf_sort_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)


@pytest.fixture(scope="module")
def _shared_vcf_sort_server(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[Client, Path]]:
    root = tmp_path_factory.mktemp("vcf_sort_server")
    work = root / "work"
    work.mkdir()
    with _serve(root, [work]) as client:
        yield client, work


def _drain_active_jobs(client: Client) -> None:
    """Cancel and await any queued or running daemon jobs before folder cleanup."""
    status, body = client.request("GET", "/jobs")
    if status != 200 or not isinstance(body, dict):
        raise AssertionError(
            f"Could not verify daemon job status before cleanup (HTTP {status})"
        )
    active = [
        job["id"]
        for job in body.get("jobs", [])
        if isinstance(job, dict)
        and isinstance(job.get("id"), str)
        and job.get("status") in {"queued", "running"}
    ]
    for job_id in active:
        client.request("DELETE", f"/jobs/{job_id}")
    deadline = time.monotonic() + 15.0
    for job_id in active:
        settled = False
        while time.monotonic() < deadline:
            remaining = max(1, int(deadline - time.monotonic()))
            st, rec = client.request("GET", f"/jobs/{job_id}?wait={remaining}")
            if st != 200 or not isinstance(rec, dict):
                raise AssertionError(
                    f"Could not verify daemon job {job_id} status before cleanup (HTTP {st})"
                )
            if rec.get("status") not in {"queued", "running"}:
                settled = True
                break
        if not settled:
            raise AssertionError(
                f"Daemon job {job_id} did not reach a terminal state before folder cleanup"
            )


@contextlib.contextmanager
def _per_test_folder(client: Client, work: Path) -> Iterator[Path]:
    folder = work / f"Ada{next(_FOLDER_SEQ)}"
    folder.mkdir()
    try:
        yield folder
    finally:
        _drain_active_jobs(client)
        if folder.exists():
            shutil.rmtree(folder)


_HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000000>\n"
    "##contig=<ID=chr2,length=1000000>\n"
    '##INFO=<ID=NOTE,Number=1,Type=String,Description="Fixture note">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)

_HEADER_NO_CONTIGS = (
    "##fileformat=VCFv4.2\n"
    '##INFO=<ID=NOTE,Number=1,Type=String,Description="Fixture note">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)

_HEADER_PARTIAL_CONTIGS = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000000>\n"
    '##INFO=<ID=NOTE,Number=1,Type=String,Description="Fixture note">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)

_UNSORTED_RECORDS = (
    "chr2\t50\t.\tA\tG\t.\tPASS\t.\n"
    "chr1\t200\t.\tC\tT\t.\tPASS\t.\n"
    "chr1\t100\t.\tG\tA\t.\tPASS\t.\n"
    "chr2\t25\t.\tT\tC\t.\tPASS\t.\n"
)

_SORTED_RECORDS = (
    "chr1\t100\t.\tG\tA\t.\tPASS\t.\n"
    "chr1\t200\t.\tC\tT\t.\tPASS\t.\n"
    "chr2\t25\t.\tT\tC\t.\tPASS\t.\n"
    "chr2\t50\t.\tA\tG\t.\tPASS\t.\n"
)


def _write_vcf(path: Path, text: str, kind: str) -> Path:
    if kind == "plain":
        path.write_text(text, encoding="utf-8", newline="\n")
    elif kind == "gzip":
        path.write_bytes(gzip.compress(text.encode("utf-8")))
    elif kind == "bgzf":
        if _pysam is not None:
            with _pysam.BGZFile(str(path), "w") as stream:
                stream.write(text.encode("utf-8"))
        else:
            plain = path.with_name(path.name + ".plain.tmp")
            plain.write_text(text, encoding="utf-8", newline="\n")
            try:
                with path.open("wb") as stream:
                    run_command(["bgzip", "-c", plain], stdout=stream)
            finally:
                plain.unlink(missing_ok=True)
    else:
        raise ValueError(f"Unsupported fixture kind: {kind}")
    return path


def _read_records(vcf_path: Path) -> list[tuple[str, int]]:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf_path)) as vf:
            return [(rec.chrom, rec.pos) for rec in vf]
    out = run_command(
        ["bcftools", "view", "-H", str(vcf_path)], capture_output=True
    ).stdout
    records = []
    for line in out.splitlines():
        cols = line.split("\t")
        records.append((cols[0], int(cols[1])))
    return records


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("kind", "filename"),
    [
        ("plain", "unsorted.vcf"),
        ("gzip", "unsorted.vcf.gz"),
        ("bgzf", "unsorted_bgzf.vcf.gz"),
    ],
)
def test_vcf_sort_sorts_and_indexes_unsorted_inputs_without_modifying_source(
    tmp_path: Path, kind: str, filename: str
) -> None:
    source = _write_vcf(tmp_path / filename, _HEADER + _UNSORTED_RECORDS, kind)
    before = source.read_bytes()

    result = api.vcf.sort(VcfSortParams(vcf_input=source, outdir=tmp_path / "out"))

    outputs = {record.role: Path(record.path) for record in result.outputs}
    sorted_vcf = outputs["sorted_vcf"]
    sorted_index = outputs["sorted_vcf_index"]
    assert sorted_vcf.is_file()
    assert sorted_index.is_file()
    assert is_bgzf(str(sorted_vcf))
    assert source.read_bytes() == before
    assert _read_records(sorted_vcf) == [
        ("chr1", 100),
        ("chr1", 200),
        ("chr2", 25),
        ("chr2", 50),
    ]
    assert (
        run_command(
            ["bcftools", "index", "-n", sorted_vcf], capture_output=True
        ).stdout.strip()
        == "4"
    )
    vcf_record = next(r for r in result.outputs if r.role == "sorted_vcf")
    assert vcf_record.metrics["records"] == 4


@needs_tools("bcftools", "tabix")
def test_vcf_sort_accepts_already_sorted_input(tmp_path: Path) -> None:
    source = _write_vcf(tmp_path / "already.vcf", _HEADER + _SORTED_RECORDS, "plain")
    before = source.read_bytes()

    result = api.vcf.sort(VcfSortParams(vcf_input=source, outdir=tmp_path / "out"))

    outputs = {record.role: Path(record.path) for record in result.outputs}
    sorted_vcf = outputs["sorted_vcf"]
    assert sorted_vcf.name == "already_sorted.vcf.gz"
    assert outputs["sorted_vcf_index"].is_file()
    assert is_bgzf(str(sorted_vcf))
    assert source.read_bytes() == before
    assert _read_records(sorted_vcf) == [
        ("chr1", 100),
        ("chr1", 200),
        ("chr2", 25),
        ("chr2", 50),
    ]


@needs_tools("bcftools", "tabix")
def test_vcf_sort_handles_large_unsorted_vcf_with_bounded_memory_and_temp_dir(
    tmp_path: Path,
) -> None:
    source = tmp_path / "large_unsorted.vcf"
    count = 20_000
    with source.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(_HEADER)
        for pos in range(count, 0, -1):
            contig = "chr2" if pos % 2 else "chr1"
            handle.write(f"{contig}\t{pos}\t.\tA\tG\t.\tPASS\tNOTE={'x' * 64}\n")

    outdir = tmp_path / "out"
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    main(
        [
            "--tmp-dir",
            str(scratch),
            "vcf",
            "sort",
            "--vcf-input",
            str(source),
            "--outdir",
            str(outdir),
            "--memory",
            "1M",
            "--threads",
            "2",
        ]
    )
    sorted_vcf = outdir / "large_unsorted_sorted.vcf.gz"
    assert sorted_vcf.is_file()
    assert Path(f"{sorted_vcf}.tbi").is_file()
    assert is_bgzf(str(sorted_vcf))
    assert (
        int(
            run_command(
                ["bcftools", "index", "-n", sorted_vcf], capture_output=True
            ).stdout.strip()
        )
        == count
    )
    # Bounded scratch directory must not leak temporary sort files.
    assert list(scratch.iterdir()) == []
    records = _read_records(sorted_vcf)
    assert records[0] == ("chr1", 2)
    assert records[count // 2 - 1] == ("chr1", count)
    assert records[count // 2] == ("chr2", 1)
    assert records[-1] == ("chr2", count - 1)


@needs_tools("bcftools", "tabix")
@pytest.mark.parametrize(
    "header", [_HEADER, _HEADER_PARTIAL_CONTIGS], ids=["complete", "repaired"]
)
def test_3049_vcf_sort_works_without_sort_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    source = _write_vcf(tmp_path / "calls.vcf", header + _UNSORTED_RECORDS, "plain")

    def sort(name: str) -> list[bytes]:
        output = tmp_path / name / "sorted.vcf.gz"
        status: object = 0
        try:
            main(
                ["vcf", "sort", "--input", str(source), "--output", str(output)]
                + ["--threads", "2", "--memory", "16M"]
            )
        except SystemExit as error:
            status = error.code
        assert not status, f"vcf sort stopped with exit code {status}"
        return [output.read_bytes(), Path(f"{output}.tbi").read_bytes()]

    current = sort("current")
    use_bcftools_124(monkeypatch, tmp_path / "bcftools-1.24")
    assert sort("old") == current


@needs_tools("bcftools", "tabix")
def test_vcf_sort_never_overwrites_input_or_existing_new_copy(tmp_path: Path) -> None:
    source = _write_vcf(tmp_path / "calls.vcf.gz", _HEADER + _UNSORTED_RECORDS, "gzip")
    before = source.read_bytes()

    with pytest.raises(CommandFailed, match="would overwrite the input"):
        api.vcf.sort(VcfSortParams(vcf_input=source, output=source))
    assert source.read_bytes() == before

    # --new-copy writes beside the source and preserves gVCF suffix too.
    gvcf = _write_vcf(tmp_path / "sample.g.vcf", _HEADER + _UNSORTED_RECORDS, "plain")
    result = api.vcf.sort(VcfSortParams(vcf_input=gvcf, new_copy=True))
    expected = tmp_path / "sample_sorted.g.vcf.gz"
    assert Path(result.outputs[0].path) == expected
    assert expected.is_file()
    assert Path(f"{expected}.tbi").is_file()

    # Running --new-copy a second time refuses without replacing the existing sorted copy.
    sentinel = expected.read_bytes()
    with pytest.raises(CommandFailed, match="already exists"):
        api.vcf.sort(VcfSortParams(vcf_input=gvcf, new_copy=True))
    assert expected.read_bytes() == sentinel


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("kind", "filename"),
    [
        ("plain", "unsorted.vcf"),
        ("gzip", "unsorted.vcf.gz"),
        # Not "_bgzf": that name ending marks a WGS Extract output (see below).
        ("bgzf", "unsorted_bgzip.vcf.gz"),
    ],
)
def test_server_library_offers_vcf_sort_quick_fix_and_lists_sorted_copy(
    _shared_vcf_sort_server: tuple[Client, Path], kind: str, filename: str
) -> None:
    client, work = _shared_vcf_sort_server
    with _per_test_folder(client, work) as folder:
        source = _write_vcf(folder / filename, _HEADER + _UNSORTED_RECORDS, kind)
        before = source.read_bytes()

        if kind == "plain":
            # Contract: vcf/sort is registered in /ops and /openapi.json.
            status, ops_doc = client.request("GET", "/ops")
            assert status == 200
            assert any(entry["op"] == "vcf/sort" for entry in ops_doc["ops"])
            status, openapi = client.request("GET", "/openapi.json")
            assert status == 200
            assert "/v1/ops/vcf/sort" in openapi["paths"]

        # Preflight on vcf/index flags variant_not_indexable with a vcf/sort repair.
        status, idx_est = client.request(
            "POST", "/estimate", {"op": "vcf/index", "params": {"input": str(source)}}
        )
        assert status == 200 and not idx_est["ready"]
        assert any(
            row["code"] == "variant_not_indexable"
            and row.get("repair", {}).get("op") == "vcf/sort"
            for row in idx_est["diagnostics"]
        )

        # Library readiness detects unsorted VCF and offers quick_sort.
        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        [entry] = library["people"][0]["files"]
        assert entry["readiness"]["coordinate_sorted"] is False
        assert entry["readiness"]["quick_sort"] is True
        assert "quick_compress" not in entry["readiness"]
        assert entry["readiness"]["repairs"] == [
            {
                "op": "vcf/sort",
                "path": str(source),
                "params": {"input": str(source), "new_copy": True},
            }
        ]

        # Preflight estimate for vcf/sort reports steps, memory, and disk.
        params = entry["readiness"]["repairs"][0]["params"]
        status, estimate = client.request(
            "POST", "/estimate", {"op": "vcf/sort", "params": params}
        )
        assert status == 200 and estimate["ready"], estimate
        assert estimate["steps"] == ["Sort variants", "Index variants"]
        assert estimate["memory_bytes"] and estimate["memory_bytes"] > 0
        if kind == "plain":
            assert estimate["output_bytes"] and estimate["output_bytes"] > 0
            assert estimate["temp_bytes"] and estimate["temp_bytes"] > 0
        else:
            assert estimate["output_bytes"] is None

        # Disk reservation accounts for vcf/sort.
        op = find_operation("vcf/sort")
        assert op is not None
        plan = estimate_job_disk(op, params, str(folder), [str(folder)])
        assert plan.amounts
        if kind == "plain":
            assert sum(a.known for a in plan.amounts.values()) > 0
        else:
            assert sum(a.unknown_jobs for a in plan.amounts.values()) >= 1

        # Queue and run the sort quick fix.
        status, job = client.request("POST", "/ops/vcf/sort?wait=25", params)
        assert status == 200 and job["status"] == "succeeded", job
        assert source.read_bytes() == before

        # Library now lists the sorted copy as ready and indexed, linked to the source.
        status, after = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {item["name"]: item for item in after["people"][0]["files"]}
        expected_name = source.name.replace(".vcf.gz", "_sorted.vcf.gz")
        if expected_name == source.name:
            expected_name = source.name.replace(".vcf", "_sorted.vcf.gz")
        assert expected_name in files
        sorted_entry = files[expected_name]
        assert sorted_entry["status"] == "ready"
        assert sorted_entry["readiness"]["index"] == "present"
        assert sorted_entry["source_ids"] == [files[filename]["id"]]
        assert sorted_entry["sources_complete"] is True
        # Original no longer offers quick_sort now that the sorted copy exists.
        assert "quick_sort" not in files[filename]["readiness"]
        if kind == "plain":
            assert files[filename]["compressed_copy_id"] == sorted_entry["id"]
            assert "index_blocker" not in files[filename]["readiness"]
            assert "repairs" not in files[filename]["readiness"]
            payload = {"op": "vcf/index", "params": {"input": str(source)}}
            status, estimate = client.request("POST", "/estimate", payload)
            assert status == 200 and not estimate["ready"]
            problem = next(
                row
                for row in estimate["diagnostics"]
                if row["code"] == "variant_not_indexable"
            )
            assert f"{expected_name} is a sorted, indexed copy" in problem["message"]
            assert "repair" not in problem

            source.write_bytes(before.replace(b"A\tG", b"A\tC"))
            status, changed = client.request("POST", "/estimate", payload)
            assert status == 200 and not changed["ready"]
            assert any(
                row["code"] == "variant_not_indexable"
                and expected_name not in row["message"]
                for row in changed["diagnostics"]
            )
            _, after = client.request("GET", "/library?include_unlisted=1")
            files = {item["name"]: item for item in after["people"][0]["files"]}
            assert "compressed_copy_id" not in files[filename]


@needs_tools("bgzip")
def test_server_library_generated_name_vcf_gets_no_sort_fix(
    _shared_vcf_sort_server: tuple[Client, Path],
) -> None:
    # A name matching a WGS Extract output pattern ("_bgzf") makes the file
    # generated, and generated files are not flagged for fixes.
    client, work = _shared_vcf_sort_server
    with _per_test_folder(client, work) as folder:
        _write_vcf(folder / "unsorted_bgzf.vcf.gz", _HEADER + _UNSORTED_RECORDS, "bgzf")
        status, library = client.request("GET", "/library?include_unlisted=1")

    assert status == 200
    [entry] = library["people"][0]["files"]
    assert entry["origin"] == "generated"
    readiness = entry.get("readiness", {})
    assert "coordinate_sorted" not in readiness
    assert "quick_sort" not in readiness
    assert "repairs" not in readiness


@needs_tools("bcftools", "bgzip", "tabix")
@pytest.mark.parametrize(
    ("kind", "filename", "header", "expected_contigs", "expected_records"),
    [
        (
            "plain",
            "no_contigs.vcf",
            _HEADER_NO_CONTIGS,
            ["##contig=<ID=chr2>", "##contig=<ID=chr1>"],
            [("chr2", 25), ("chr2", 50), ("chr1", 100), ("chr1", 200)],
        ),
        (
            "gzip",
            "no_contigs.vcf.gz",
            _HEADER_NO_CONTIGS,
            ["##contig=<ID=chr2>", "##contig=<ID=chr1>"],
            [("chr2", 25), ("chr2", 50), ("chr1", 100), ("chr1", 200)],
        ),
        (
            "bgzf",
            "no_contigs_bgzf.vcf.gz",
            _HEADER_NO_CONTIGS,
            ["##contig=<ID=chr2>", "##contig=<ID=chr1>"],
            [("chr2", 25), ("chr2", 50), ("chr1", 100), ("chr1", 200)],
        ),
        (
            "plain",
            "partial_contigs.vcf",
            _HEADER_PARTIAL_CONTIGS,
            ["##contig=<ID=chr1,length=1000000>", "##contig=<ID=chr2>"],
            [("chr1", 100), ("chr1", 200), ("chr2", 25), ("chr2", 50)],
        ),
    ],
)
def test_vcf_sort_declares_missing_contigs_for_unsorted_inputs(
    tmp_path: Path,
    kind: str,
    filename: str,
    header: str,
    expected_contigs: list[str],
    expected_records: list[tuple[str, int]],
) -> None:
    source = _write_vcf(tmp_path / filename, header + _UNSORTED_RECORDS, kind)
    before = source.read_bytes()

    result = api.vcf.sort(VcfSortParams(vcf_input=source, outdir=tmp_path / "out"))

    outputs = {record.role: Path(record.path) for record in result.outputs}
    sorted_vcf = outputs["sorted_vcf"]
    assert sorted_vcf.is_file()
    assert outputs["sorted_vcf_index"].is_file()
    assert is_bgzf(str(sorted_vcf))
    assert source.read_bytes() == before
    assert _read_records(sorted_vcf) == expected_records
    out_header = run_command(
        ["bcftools", "view", "-h", "--no-version", sorted_vcf], capture_output=True
    ).stdout
    contig_lines = [
        line for line in out_header.splitlines() if line.startswith("##contig=<")
    ]
    assert contig_lines == expected_contigs
    assert any(w.code == "vcf_sort_contigs_declared" for w in result.warnings)


@needs_tools("bcftools", "tabix")
@pytest.mark.parametrize(
    ("kind", "filename"),
    [("plain", "no_contigs.vcf"), ("gzip", "no_contigs.vcf.gz")],
)
def test_server_library_quick_sort_succeeds_without_contig_lines(
    _shared_vcf_sort_server: tuple[Client, Path], kind: str, filename: str
) -> None:
    client, work = _shared_vcf_sort_server
    with _per_test_folder(client, work) as folder:
        source = _write_vcf(
            folder / filename, _HEADER_NO_CONTIGS + _UNSORTED_RECORDS, kind
        )
        before = source.read_bytes()

        status, library = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        [entry] = library["people"][0]["files"]
        assert entry["readiness"]["quick_sort"] is True
        params = entry["readiness"]["repairs"][0]["params"]

        status, job = client.request("POST", "/ops/vcf/sort?wait=25", params)
        assert status == 200 and job["status"] == "succeeded", job
        assert source.read_bytes() == before

        status, after = client.request("GET", "/library?include_unlisted=1")
        assert status == 200
        files = {item["name"]: item for item in after["people"][0]["files"]}
        expected_name = "no_contigs_sorted.vcf.gz"
        assert files[expected_name]["status"] == "ready"
        assert files[expected_name]["readiness"]["index"] == "present"


@pytest.mark.parametrize(
    ("ram_gib", "memory_arg", "expected_mib"),
    [
        # 768 MiB default ceiling on high-RAM hosts for None and 'auto'.
        (16, None, 768),
        (16, "auto", 768),
        (16, " AUTO ", 768),
        # 25% of RAM between the 64 MiB floor and 768 MiB ceiling.
        (2, None, 512),
        (2, "auto", 512),
        # 64 MiB floor when 25% of RAM is smaller but 50% of RAM still allows it.
        (192 / 1024, None, 64),
        # Half-RAM cap wins over the 64 MiB floor on tiny RAM.
        (64 / 1024, "auto", 32),
        # Explicit values within half-RAM are honored; larger values clip to half-RAM.
        (4, "256M", 256),
        (2, "4G", 1024),
        (1, "900M", 512),
        # Explicit minimum is 1 MiB.
        (4, "0.5M", 1),
    ],
)
def test_vcf_sort_memory_bounds_with_mocked_ram(
    monkeypatch: pytest.MonkeyPatch,
    ram_gib: float,
    memory_arg: str | None,
    expected_mib: int,
) -> None:
    ram_bytes = int(ram_gib * (1024**3))
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.memory.total_memory", lambda: ram_bytes
    )

    assert vcf_sort_memory_bytes(memory_arg) == expected_mib << 20
    assert vcf_sort_memory(memory_arg) == f"{expected_mib}M"


def test_vcf_sort_memory_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.memory.total_memory", lambda: 8 << 30
    )

    with pytest.raises(UsageError, match="Invalid memory value"):
        vcf_sort_memory_bytes("0M")
    with pytest.raises(UsageError, match="Invalid memory value"):
        vcf_sort_memory_bytes("not-a-size")


@needs_tools("bcftools", "bgzip", "tabix")
def test_vcf_sort_estimate_reports_mocked_memory_caps_and_scratch_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "Ada"
    scratch = tmp_path / "scratch"
    folder.mkdir()
    scratch.mkdir()
    gz_source = _write_vcf(
        folder / "unsorted.vcf.gz", _HEADER + _UNSORTED_RECORDS, "gzip"
    )
    bgzf_source = _write_vcf(
        folder / "unsorted_bgzf.vcf.gz", _HEADER + _UNSORTED_RECORDS, "bgzf"
    )
    plain_source = _write_vcf(
        folder / "unsorted.vcf", _HEADER + _UNSORTED_RECORDS, "plain"
    )

    # Mock 16 GiB RAM to verify default 768 MiB ceiling and explicit half-RAM clip.
    monkeypatch.setattr(
        "wgsextract_cli.core.alignment.memory.total_memory", lambda: 16 << 30
    )
    monkeypatch.setattr(
        "wgsextract_cli.server.preflight_resources.configured_temp_directory",
        lambda: str(scratch),
    )

    volumes = Volumes(monkeypatch)
    volumes.free[folder.resolve()] = 50.0
    volumes.free[scratch.resolve()] = 12.0
    out_free = int(50.0 * GIB)
    scratch_free = int(12.0 * GIB)

    with _serve(tmp_path, [folder, scratch], in_process=True) as client:
        for compressed in (gz_source, bgzf_source):
            status, est = client.request(
                "POST",
                "/estimate",
                {
                    "op": "vcf/sort",
                    "params": {"input": str(compressed), "new_copy": True},
                },
            )
            assert status == 200 and est["ready"], est
            assert est["memory_bytes"] == 768 << 20
            assert est["output_bytes"] is None
            assert est["temp_bytes"] is None
            assert (
                "The expanded size of this compressed VCF is unknown."
                in est["uncertainty"]
            )
            by_path = {row["paths"][0]: row for row in est["disk"]}
            assert set(by_path) == {str(folder), str(scratch)}
            assert by_path[str(folder)]["estimated_bytes"] is None
            assert by_path[str(folder)]["available_bytes"] == out_free
            assert by_path[str(scratch)]["estimated_bytes"] is None
            assert by_path[str(scratch)]["available_bytes"] == scratch_free

        # Explicit memory > half-RAM clips to 8 GiB, and plain VCF splits output/scratch.
        status, plain_est = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/sort",
                "params": {
                    "input": str(plain_source),
                    "new_copy": True,
                    "memory": "12G",
                },
            },
        )
        assert status == 200 and plain_est["ready"], plain_est
        assert plain_est["memory_bytes"] == 8 << 30
        by_path = {row["paths"][0]: row for row in plain_est["disk"]}
        assert set(by_path) == {str(folder), str(scratch)}
        assert set(by_path[str(folder)]["components"]) == {"output", "indexes"}
        assert set(by_path[str(scratch)]["components"]) == {"temporary"}
        assert by_path[str(scratch)]["available_bytes"] == scratch_free

        # Same-volume compressed input combines both paths into one unknown-size volume.
        volumes.devices[folder.resolve()] = 777
        volumes.devices[scratch.resolve()] = 777
        status, same_vol = client.request(
            "POST",
            "/estimate",
            {
                "op": "vcf/sort",
                "params": {"input": str(gz_source), "new_copy": True, "memory": "auto"},
            },
        )
        assert status == 200 and same_vol["ready"], same_vol
        assert same_vol["memory_bytes"] == 768 << 20
        assert len(same_vol["disk"]) == 1
        assert same_vol["disk"][0]["paths"] == [str(folder), str(scratch)]
        assert same_vol["disk"][0]["estimated_bytes"] is None
        assert same_vol["disk"][0]["available_bytes"] == out_free


def test_2888_copy_conflict_repair_offers_a_sorted_copy_only_when_it_can_be_written(
    tmp_path: Path,
) -> None:
    source = tmp_path / "calls.vcf"
    source.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    (tmp_path / "calls.vcf.gz").write_bytes(b"other")
    conflict, sortable = copy_conflict_repair(source, lambda _path: True)
    assert sortable and conflict and "compressed file" in conflict

    # A catalogued external file: its folder isn't authorized for new outputs.
    blocker, sortable = copy_conflict_repair(source, lambda item: item == source)
    assert not sortable and blocker

    # Folder permissions only stop a POSIX user who isn't root.
    if sys.platform != "win32" and os.geteuid() != 0:
        tmp_path.chmod(0o555)
        try:
            assert copy_conflict_repair(source, lambda _path: True) == (
                FOLDER_NOT_WRITABLE,
                False,
            )
        finally:
            tmp_path.chmod(0o755)

    # Only orphan indexes hold both copy names.
    (tmp_path / "calls.vcf.gz").unlink()
    (tmp_path / "calls.vcf.gz.tbi").write_bytes(b"idx")
    (tmp_path / "calls_sorted.vcf.gz.csi").write_bytes(b"idx")
    assert copy_conflict_repair(source, lambda _path: True) == (COPY_NAMES_TAKEN, False)
