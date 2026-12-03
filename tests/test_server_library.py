"""Read-only sample and disk inventory over the authenticated HTTP API."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.sample_workspace import SampleWorkspace


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work]) as http:
        yield http


def test_1994_library_groups_workspace_files_and_ignores_stale_facts(
    client: Client, work: Path
) -> None:
    sample = work / "Sample A"
    reads = sample / "alignments"
    reads.mkdir(parents=True)
    alignment = reads / "genome.CRAM"
    alignment.write_bytes(b"fixture")
    (reads / "reads.fq.gz").touch()
    (sample / "variants.g.vcf.gz").touch()
    (sample / "snps.vcf.bgz").touch()
    (sample / "array.txt").write_text(
        "# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
    )
    (work / "genome.bam").touch()
    workspace = SampleWorkspace(sample)
    workspace.record("build", alignment, "hg38", method="fixture", confidence="high")
    workspace.record(
        "mean_coverage", alignment, 32.5, method="fixture", confidence="high"
    )
    workspace.record("sex", alignment, "Female", method="fixture", confidence="high")
    before = {p: p.stat().st_mtime_ns for p in work.rglob("*")}

    assert client.request("GET", "/library", token=None)[0] == 401
    status, inventory = client.request("GET", "/library")
    assert status == 200
    assert not inventory["truncated"]
    people = {person["name"]: person for person in inventory["people"]}
    assert set(people) == {"Sample A", work.name}
    files = {file["name"]: file for file in people["Sample A"]["files"]}
    assert {name: file["kind"] for name, file in files.items()} == {
        "array.txt": "RAW",
        "genome.CRAM": "CRAM",
        "reads.fq.gz": "FASTQ",
        "snps.vcf.bgz": "VCF",
        "variants.g.vcf.gz": "gVCF",
    }
    cram = files["genome.CRAM"]
    assert (cram["size_bytes"], cram["build"], cram["depth"], cram["sex"]) == (
        7,
        "hg38",
        32.5,
        "Female",
    )
    assert {p: p.stat().st_mtime_ns for p in work.rglob("*")} == before

    alignment.write_bytes(b"replacement")
    _, refreshed = client.request("GET", "/library")
    same = next(
        file
        for person in refreshed["people"]
        for file in person["files"]
        if file["id"] == cram["id"]
    )
    assert same["size_bytes"] == 11
    assert {"build", "depth", "sex"}.isdisjoint(same)


def test_1994_library_skips_links_temp_files_and_deep_trees(
    client: Client, tmp_path: Path, work: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "linked.bam").touch()
    try:
        (work / "linked").symlink_to(outside, target_is_directory=True)
        (work / "linked.bam").symlink_to(outside / "linked.bam")
    except OSError:
        pytest.skip("Symlinks are unavailable")
    for name in (".hidden.bam", "library.partial.cram", "notes.txt", "keep.bam"):
        (work / name).touch()
    deep = work.joinpath(*(["nested"] * 9))
    deep.mkdir(parents=True)
    (deep / "deep.bam").touch()

    status, inventory = client.request("GET", "/library")
    assert status == 200
    assert inventory["truncated"]
    assert [
        file["name"] for person in inventory["people"] for file in person["files"]
    ] == ["keep.bam"]


def test_1997_disks_reports_allowed_filesystem_capacity(
    client: Client, work: Path
) -> None:
    assert client.request("GET", "/disks", token=None)[0] == 401

    status, inventory = client.request("GET", "/disks")

    assert status == 200
    [disk] = inventory["disks"]
    assert disk["name"] == str(work.resolve())
    assert disk["total_bytes"] == shutil.disk_usage(work).total
    assert 0 < disk["free_bytes"] <= disk["total_bytes"]
    assert disk["reserved_bytes"] == 0
