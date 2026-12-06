"""CLI, API, and server tests for ``vcf sort`` and unsorted VCF Library repair."""

from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from tests.server_helpers import _serve
from wgsextract_cli import api
from wgsextract_cli.api import CommandFailed
from wgsextract_cli.api.vcf_specs.files import VcfSortParams
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main
from wgsextract_cli.server.disk_reservations import estimate_job_disk
from wgsextract_cli.server.operations import find as find_operation

_HEADER = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000000>\n"
    "##contig=<ID=chr2,length=1000000>\n"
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
        ("bgzf", "unsorted_bgzf.vcf.gz"),
    ],
)
def test_server_library_offers_vcf_sort_quick_fix_and_lists_sorted_copy(
    tmp_path: Path, kind: str, filename: str
) -> None:
    folder = tmp_path / "Ada"
    folder.mkdir()
    source = _write_vcf(folder / filename, _HEADER + _UNSORTED_RECORDS, kind)
    before = source.read_bytes()

    with _serve(tmp_path, [folder]) as client:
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
