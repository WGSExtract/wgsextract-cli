"""Genome inventory and guarded registration over the authenticated HTTP API."""

import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlencode

import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core.sample_workspace import SampleWorkspace


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work], browse_roots=[work]) as http:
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


def _browse_path(root: str, path: str = "") -> str:
    return "/browse?" + urlencode({"root": root, "path": path})


def test_2004_browse_lists_only_explicit_roots_and_supported_files(
    tmp_path: Path, work: Path
) -> None:
    hidden = tmp_path / "implicitly-allowed"
    hidden.mkdir()
    (hidden / "hidden.bam").touch()
    folder = work / "Sample A"
    folder.mkdir()
    (folder / "genome.vcf").touch()
    (folder / ".hidden.bam").touch()
    (folder / "notes.txt").write_text("private notes", encoding="utf-8")

    with _serve(tmp_path, [work, hidden], browse_roots=[work]) as client:
        assert client.request("GET", "/browse", token=None)[0] == 401
        status, roots = client.request("GET", "/browse")
        assert status == 200
        [root] = roots["entries"]
        assert (root["name"], root["path"]) == (work.name, "")
        status, body = client.request("GET", _browse_path(root["root"], folder.name))
        assert status == 200
        assert [(entry["name"], entry["kind"]) for entry in body["entries"]] == [
            ("genome.vcf", "VCF")
        ]
        assert str(tmp_path) not in json.dumps([roots, body])
        assert client.request("GET", f"/browse?root={root['root']}&root=")[0] == 400


def test_2004_browse_and_register_keep_case_distinct_roots_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upper, lower = tmp_path / "Data", tmp_path / "data"
    upper.mkdir()
    if lower.exists():
        pytest.skip("The test directory is on a case-insensitive filesystem")
    lower.mkdir()
    (upper / "sample.bam").write_bytes(b"first")
    (lower / "sample.bam").write_bytes(b"second")
    # Simulate the OS's case-folding normalizer, not its filesystem lookup.
    monkeypatch.setattr(os.path, "normcase", lambda path: os.fspath(path).casefold())

    with _serve(tmp_path, [upper, lower], browse_roots=[upper, lower]) as client:
        status, roots = client.request("GET", "/browse")
        assert status == 200
        by_name = {entry["name"]: entry["root"] for entry in roots["entries"]}
        for root, name in (("Data", "First person"), ("data", "Second person")):
            status, body = client.request("GET", _browse_path(by_name[root]))
            assert status == 200
            assert [entry["name"] for entry in body["entries"]] == ["sample.bam"]
            status, _ = client.request(
                "POST",
                "/library/register",
                {"root": by_name[root], "path": "sample.bam", "name": name},
            )
            assert status == 200
        status, inventory = client.request("GET", "/library")
        assert status == 200
        assert {
            person["name"]: [file["size_bytes"] for file in person["files"]]
            for person in inventory["people"]
        } == {"First person": [5], "Second person": [6]}


def test_2004_browse_and_register_reject_escapes_without_leaking_paths(
    client: Client, tmp_path: Path, work: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "genome.bam").touch()
    try:
        (work / "alias").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")
    _, roots = client.request("GET", "/browse")
    root = roots["entries"][0]["root"]

    for path in ("../outside", str(outside), "alias", r"\\other\private"):
        status, body = client.request("GET", _browse_path(root, path))
        assert (status, body["error"]["code"]) == (403, "path_not_allowed")
        assert path not in body["error"]["message"]
    _, listing = client.request("GET", _browse_path(root))
    assert not listing["entries"]
    status, body = client.request(
        "POST",
        "/library/register",
        {"root": root, "path": "alias/genome.bam", "name": "Example"},
    )
    assert (status, body["error"]["code"]) == (403, "path_not_allowed")


@pytest.mark.skipif(
    not (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH")),
    reason="Search-only directory handles are unavailable",
)
def test_2004_browse_traverses_searchable_ancestors_without_listing_them(
    tmp_path: Path, work: Path
) -> None:
    allowed = work / "allowed"
    allowed.mkdir()
    (allowed / "allowed.bam").touch()
    old_mode = work.stat().st_mode
    work.chmod(0o111)
    try:
        with _serve(tmp_path, [allowed], browse_roots=[allowed]) as client:
            _, roots = client.request("GET", "/browse")
            status, body = client.request(
                "GET", _browse_path(roots["entries"][0]["root"])
            )
            assert status == 200
            assert [entry["name"] for entry in body["entries"]] == ["allowed.bam"]
    finally:
        work.chmod(old_mode)


def test_1994_registration_restores_assignment_after_restart_without_touching_files(
    tmp_path: Path, work: Path
) -> None:
    genome = work / "new.bam"
    genome.write_bytes(b"synthetic genome")
    second = work / "other.cram"
    second.touch()
    before = {item.name: item.stat().st_mtime_ns for item in work.iterdir()}

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        _, listing = client.request("GET", "/browse")
        choice = {"root": listing["entries"][0]["root"], "path": genome.name}
        assign = {**choice, "name": "Example"}
        assert client.request("POST", "/library/register", assign, token=None)[0] == 401
        assert (
            client.request(
                "POST", "/library/register", {**assign, "person_id": "unavailable"}
            )[0]
            == 400
        )
        status, first = client.request("POST", "/library/register", assign)
        assert status == 200
        assert client.request("POST", "/library/register", assign) == (200, first)

    if os.name != "nt":
        genome.chmod(0o640)
    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        status, result = client.request(
            "POST",
            "/library/register",
            {**choice, "path": second.name, "person_id": first["person_id"]},
        )
        assert status == 200 and result["person_id"] == first["person_id"]
        status, inventory = client.request("GET", "/library")
        assert status == 200
        [person] = inventory["people"]
        assert person["id"] == first["person_id"]
        assert (person["name"], {file["name"] for file in person["files"]}) == (
            "Example",
            {genome.name, second.name},
        )

    with _serve(
        tmp_path / "different-workspace", [work], browse_roots=[work]
    ) as client:
        _, inventory = client.request("GET", "/library")
        assert inventory["people"][0]["id"] != first["person_id"]

    assert {item.name: item.stat().st_mtime_ns for item in work.iterdir()} == before
    assert genome.read_bytes() == b"synthetic genome"


def test_1994_replacing_a_genome_does_not_inherit_the_previous_person(
    client: Client, work: Path
) -> None:
    genome = work / "incoming.bam"
    genome.write_bytes(b"first genome")
    _, listing = client.request("GET", "/browse")
    choice = {"root": listing["entries"][0]["root"], "path": genome.name}
    status, registered = client.request(
        "POST", "/library/register", {**choice, "name": "Original Person"}
    )
    assert status == 200
    replacement = work / "new.bam"
    replacement.write_bytes(b"other genome")
    old = genome.stat()
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(genome)
    _, inventory = client.request("GET", "/library")
    [person] = inventory["people"]
    assert person["id"] != registered["person_id"]
    assert person["files"][0]["name"] == genome.name
