"""Library grouping, readiness, lineage, and file visibility over the HTTP API."""

import gzip
import os
import shutil
import struct
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_tools
from tests.server_data import fake_data as fake_data
from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from tests.test_server_contracts import validate
from tests.test_server_library import _choice, _inventory
from tests.test_server_library import client as client
from wgsextract_cli.core.artifact_facts import read_header
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.shared_fake_data


@pytest.mark.skipif(sys.platform != "darwin", reason="Native APFS root aliases")
def test_1994_macos_alias_cannot_relist_a_hidden_file(
    tmp_path: Path, work: Path
) -> None:
    sample = work / "Sample"
    sample.mkdir()
    (sample / "fixture.bam").touch()
    alias = work / "sAMpLe"
    if not alias.is_dir():
        pytest.skip("This folder is case-sensitive")
    with _serve(tmp_path, [alias]) as client:
        initial = _inventory(client)
        [file] = initial["people"][0]["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
    with _serve(tmp_path, [work]) as client:
        assert not any(person["files"] for person in _inventory(client)["people"])
        assert (
            _inventory(client, including_unlisted=True)["unlisted"][0]["id"]
            == file["id"]
        )


def test_1994_undo_after_a_truncated_scan_does_not_override_automatic_grouping(
    tmp_path: Path, work: Path
) -> None:
    sample, noise = work / "sample", work / "noise"
    sample.mkdir()
    noise.mkdir()
    (sample / "fixture.bam").touch()
    with _serve(tmp_path, [sample, noise]) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        [file] = person["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
        for index in range(2_050):
            (noise / f"{index}.bam").touch()
        limited = _inventory(client, including_unlisted=True)
        assert limited["truncated"]
        assert limited["unlisted"][0]["id"] == file["id"]
        assert (
            client.request(
                "POST",
                route,
                {"version": limited["version"], "confirmed": True, "listed": True},
            )[0]
            == 200
        )
        assert [item["id"] for item in _inventory(client)["unassigned"]] == [file["id"]]
    with _serve(tmp_path, [sample]) as client:
        assert _inventory(client)["people"] == [person]


def test_1994_new_person_does_not_reuse_a_renamed_person(
    client: Client, work: Path
) -> None:
    genome = work / "fixture.bam"
    genome.touch()
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], genome.name)

    def create() -> tuple[int, Any]:
        return client.request(
            "POST",
            "/library/register",
            {
                **choice,
                "name": "Original name",
                "version": _inventory(client)["version"],
            },
        )

    status, first = create()
    assert status == 200
    assert (
        client.request(
            "POST",
            f"/library/people/{first['person_id']}",
            {"version": _inventory(client)["version"], "name": "Renamed", "note": ""},
        )[0]
        == 200
    )
    status, second = create()
    assert status == 200
    assert second["person_id"] != first["person_id"]
    assert _inventory(client)["people"][0]["name"] == "Original name"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows case aliases")
def test_1994_windows_alias_cannot_leave_a_second_library_row(
    client: Client, work: Path
) -> None:
    folder = work / "Sample"
    folder.mkdir()
    (folder / "synthetic.bam").touch()
    if not (work / "sAMpLe").is_dir():
        pytest.skip("This folder is case-sensitive")
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], "sAMpLe/synthetic.bam")
    status, registered = client.request(
        "POST",
        "/library/register",
        {**choice, "name": "Assigned once", "version": _inventory(client)["version"]},
    )
    assert status == 200
    inventory = _inventory(client)
    assert [
        file["id"] for person in inventory["people"] for file in person["files"]
    ] == [registered["file_id"]]
    assert (
        client.request(
            "POST",
            f"/library/files/{registered['file_id']}/visibility",
            {"version": inventory["version"], "confirmed": True, "listed": False},
        )[0]
        == 200
    )
    assert not any(person["files"] for person in _inventory(client)["people"])


def test_1994_stale_edits_and_replaced_files_do_not_get_overwritten(
    client: Client, work: Path
) -> None:
    genome = work / "synthetic.cram"
    genome.write_bytes(b"old")
    first = _inventory(client)
    [person] = first["people"]
    [file] = person["files"]
    edit_route = f"/library/people/{person['id']}"

    def rename(name: str) -> tuple[int, Any]:
        return client.request(
            "POST", edit_route, {"version": first["version"], "name": name, "note": ""}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        edits = list(pool.map(rename, ["One", "Two"]))
    assert sorted(status for status, _ in edits) == [200, 409]
    assert (
        next(reply for status, reply in edits if status == 409)["error"]["code"]
        == "library_changed"
    )
    current = _inventory(client)
    assert current["people"][0]["name"] == ("One" if edits[0][0] == 200 else "Two")
    genome.write_bytes(b"replacement")
    status, conflict = client.request(
        "POST",
        f"/library/files/{file['id']}/visibility",
        {"version": current["version"], "confirmed": True, "listed": False},
    )
    assert (status, conflict["error"]["code"]) == (409, "library_changed")
    assert (
        _inventory(client, including_unlisted=True)["people"][0]["files"][0][
            "size_bytes"
        ]
        == 11
    )


def test_1994_library_edits_cannot_write_state_in_an_allowed_folder(work: Path) -> None:
    (work / "synthetic.bam").touch()
    with _serve(work, [work]) as client:
        inventory = _inventory(client)
        [person] = inventory["people"]
        status, reply = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {"version": inventory["version"], "name": "Example", "note": ""},
        )
        assert (status, reply["error"]["code"]) == (403, "library_read_only")
    assert not (work / "state" / "library.json").exists()


def _library_files(client: Client) -> dict[str, Any]:
    inventory = _inventory(client)
    return {
        row["name"]: row
        for row in [
            *inventory["unassigned"],
            *(file for person in inventory["people"] for file in person["files"]),
        ]
    }


@pytest.mark.parametrize("symlinked", [False, True], ids=["direct", "symlinked-root"])
def test_1994_library_links_job_result_to_current_visible_source(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path], symlinked: bool
) -> None:
    root = work
    if symlinked:
        root = tmp_path / "linked-work"
        try:
            root.symlink_to(work, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("Directory symlinks are unavailable")
    bam, ref = fake_data
    reads = work / bam.name
    shutil.copyfile(bam, reads)
    mtime_ns = 1_795_000_000_000_000_597  # Near a manifest microsecond boundary.
    os.utime(reads, ns=(mtime_ns, mtime_ns))
    fasta = work / ref.name
    shutil.copyfile(ref, fasta)
    run_command(["samtools", "index", reads])
    run_command(["samtools", "faidx", fasta])
    output = work / "results"
    output.mkdir()
    calls = output / "snps.vcf.gz"
    params = {
        "input": str(root / reads.name),
        "ref": str(root / fasta.name),
        "outdir": str(root / output.name),
        "region": "chrM",
        "ploidy": "1",
    }
    with _serve(tmp_path, [root]) as http:
        status, job = http.request("POST", "/ops/vcf/snp", params)
        assert status == 202
        assert http.events(job["id"])[-1]["status"] == "succeeded"
        validate(_inventory(http), "Library")
        files = _library_files(http)
        source, result = files[reads.name], files[calls.name]
        assert source["result_ids"] == [result["id"]]
        assert result["source_ids"] == [source["id"]]
        assert result["sources_complete"] is True
        assert result["job"] == job["id"]
        assert source["readiness"]["index"] == "present"
        assert result["readiness"]["index"] == "present"

    with _serve(tmp_path / "another-workspace", [work]) as other:
        unrelated = _library_files(other)[calls.name]
        assert "source_ids" not in unrelated
        assert "job" not in unrelated
    with _serve(tmp_path, [output]) as restricted:
        assert "source_ids" not in _library_files(restricted)[calls.name]

    original = {path: path.read_bytes() for path in (reads, calls)}
    with _serve(tmp_path, [root]) as http:
        assert _library_files(http)[calls.name]["source_ids"] == [source["id"]]
        assert _library_files(http)[calls.name]["job"] == job["id"]
        route = f"/library/files/{source['id']}/visibility"
        hide = {
            "version": _inventory(http)["version"],
            "listed": False,
            "confirmed": True,
        }
        status, receipt = http.request("POST", route, hide)
        assert status == 200
        assert "source_ids" not in _library_files(http)[calls.name]
        assert "sources_complete" not in _library_files(http)[calls.name]
        [unlisted] = _inventory(http, including_unlisted=True)["unlisted"]
        assert unlisted["result_ids"] == [result["id"]]
        assert {path: path.read_bytes() for path in original} == original
        assert (
            http.request(
                "POST", route, {**hide, "version": receipt["version"], "listed": True}
            )[0]
            == 200
        )
        reads.write_bytes(b"replacement")
        files = _library_files(http)
        assert files[reads.name]["id"] == source["id"]
        assert "result_ids" not in files[reads.name]
        assert "source_ids" not in files[calls.name]
        assert files[calls.name]["job"] == job["id"]
        calls.write_bytes(b"replacement output")
        assert "job" not in _library_files(http)[calls.name]


@needs_tools("samtools")
def test_1994_library_reads_header_and_checks_index_presence_without_modifying_input(
    client: Client, tmp_path: Path, work: Path
) -> None:
    sam = work / "sample.sam"
    reads = work / "sample.bam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:queryname\n@SQ\tSN:chr1\tLN:248956422\n"
        "read\t0\tchr1\t20\t60\t1M\t*\t0\t0\tA\tI\n",
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-b", "-o", reads, sam])
    original = reads.read_bytes()
    first = _library_files(client)[reads.name]
    assert first["build"] == "hg38"
    assert first["readiness"] == {"index": "missing", "coordinate_sorted": False}
    outside = tmp_path / "outside.bai"
    run_command(["samtools", "index", reads, outside])
    sidecar = reads.with_suffix(".bai")
    try:
        sidecar.symlink_to(outside)
    except OSError:
        pass  # Some Windows hosts don't permit symlinks.
    else:
        assert _library_files(client)[reads.name]["readiness"]["index"] == "missing"
        sidecar.unlink()
    outside.rename(sidecar)
    assert _library_files(client)[reads.name]["readiness"]["index"] == "present"
    assert reads.read_bytes() == original


def test_1994_damaged_bam_header_does_not_break_library(
    client: Client, work: Path
) -> None:
    header = "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:²\n".encode()
    (work / "damaged.bam").write_bytes(
        gzip.compress(b"BAM\x01" + struct.pack("<i", len(header)) + header + bytes(4))
    )
    (work / "reads.fastq").write_text("@read\nA\n+\nI\n", encoding="ascii")

    files = _library_files(client)
    assert set(files) == {"damaged.bam", "reads.fastq"}
    assert "build" not in files["damaged.bam"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Needs a POSIX FIFO")
def test_2045_unterminated_gzip_name_stops_at_the_header_budget(tmp_path: Path) -> None:
    # A FIFO that never ends: an unbounded read would wait until the writer stops.
    fifo = tmp_path / "damaged.bam"
    os.mkfifo(fifo)
    stop = threading.Event()

    def feed() -> None:
        with open(fifo, "wb") as pipe:
            pipe.write(b"\x1f\x8b\x08\x08" + bytes(6))  # FNAME set, never terminated
            try:
                while not stop.is_set():
                    pipe.write(b"x" * 65536)
            except BrokenPipeError:
                pass

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        with ThreadPoolExecutor(1) as pool:
            header = pool.submit(read_header, fifo, "bam", limit=256 << 10)
            try:
                assert header.result(timeout=30) is None
            finally:
                stop.set()
    finally:
        writer.join(timeout=30)


def test_1994_category_subfolders_are_not_people(client: Client, work: Path) -> None:
    # Owner review of #2009: cram/, vcf/, microarray/ and *_out/work_* became people.
    people_root = work / "people"
    for relative in (
        "ken-mcdonald/microarray/genome_ken_v5_Full.zip",
        "ken-mcdonald/person.1.fastq.gz",
        "ken-mcdonald/person-aligned.cram",
        "ladan/cram/ladan.cram",
        "ladan/vcf/ladan.sv.vcf.gz",
        "ladan/ladan_comprehensive_out/work_sv_ladan/chain_annotated.vcf.gz",
        "ladan/ladan_comprehensive_out/chain_annotated.vcf.gz",
        "Mahyar_McDonald/other/original-nucleus-vcf/sample.vcf",
        "Lane Smith/a.vcf.gz",
        "123456/cram/kit.cram",
        "123456/vcf/kit.vcf.gz",
        "201203/cram/kit.cram",
        "nura/2024-09-08/nura.g.vcf.gz",
        "nura/cram/nura.cram",
        "nura/vcf/nura.vcf.gz",
        "loose.bam",
    ):
        (people_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (people_root / relative).touch()
    # A workspace in a category folder still belongs to the person above it.
    cram = people_root / "nura/cram/nura.cram"
    SampleWorkspace(cram.parent).record(
        "build", cram, "hg38", method="fixture", confidence="high"
    )

    files = {
        person["name"]: [(f.get("folder", ""), f["name"]) for f in person["files"]]
        for person in _inventory(client)["people"]
    }
    assert files == {
        "Ken McDonald": [
            ("", "person-aligned.cram"),
            ("", "person.1.fastq.gz"),
            ("microarray", "genome_ken_v5_Full.zip"),
        ],
        "Ladan": [
            ("cram", "ladan.cram"),
            ("ladan_comprehensive_out", "chain_annotated.vcf.gz"),
            ("ladan_comprehensive_out/work_sv_ladan", "chain_annotated.vcf.gz"),
            ("vcf", "ladan.sv.vcf.gz"),
        ],
        "Mahyar McDonald": [("other/original-nucleus-vcf", "sample.vcf")],
        "Lane Smith": [("", "a.vcf.gz")],
        "123456": [("cram", "kit.cram"), ("vcf", "kit.vcf.gz")],
        "201203": [("cram", "kit.cram")],
        "Nura": [
            ("cram", "nura.cram"),
            ("2024-09-08", "nura.g.vcf.gz"),
            ("vcf", "nura.vcf.gz"),
        ],
        "people": [("", "loose.bam")],
    }

    # Each person shows the folder it stands for; only the local view adds the path.
    folders = {p["name"]: p.get("folder") for p in _inventory(client)["people"]}
    assert (folders["Ladan"], folders["people"]) == ("work/people/ladan", "work/people")
    local = _inventory(client, including_unlisted=True)["people"]
    ladan = next(person for person in local if person["name"] == "Ladan")
    assert Path(ladan["location"]) == (people_root / "ladan").resolve()
    assert all("location" not in p for p in _inventory(client)["people"])


def test_1992_reference_and_tool_folders_do_not_create_people(
    tmp_path: Path, work: Path
) -> None:
    people = work / "people"
    templates = (
        "Reflib/microarray/raw_file_templates/head/23andMe_V5.txt",
        "Head/Ancestry_V2.txt",
    )
    for relative in (
        *templates,
        "Pharmcat/2026/run-stem/tool.vcf",
        "Morgan Head/reads.fastq",
        "Headstone/calls.vcf",
        "loose.fastq",
    ):
        path = people / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="ascii")
    (people / "Reflib/genomes").mkdir()
    with _serve(tmp_path, [people], browse_roots=[people]) as http:
        inventory = _inventory(http)
        assert {person["name"] for person in inventory["people"]} == {
            "Morgan Head",
            "Headstone",
        }
        assert {file["name"] for file in inventory["unassigned"]} == {
            "loose.fastq",
            "tool.vcf",
        }
        assert all("selection" not in file for file in inventory["unassigned"])
        local = _inventory(http, including_unlisted=True)
        loose = next(
            file for file in local["unassigned"] if file["name"] == "loose.fastq"
        )
        status, _ = http.request(
            "POST",
            "/library/register",
            {**loose["selection"], "name": "Lee", "version": local["version"]},
        )
        assert status == 200
        lee = next(
            person for person in _inventory(http)["people"] if person["name"] == "Lee"
        )
        assert [file["name"] for file in lee["files"]] == ["loose.fastq"]


def test_2009_cache_and_digest_folders_do_not_create_people(
    tmp_path: Path, work: Path
) -> None:
    root = work / "people"
    digest = "d3a9" * 10
    for relative in (
        f"Ada/{digest}/derived.vcf",
        "Ada/browser-cache/other.vcf",
        f"{digest.upper()}/vcf/orphan.vcf",
        "cache/cached.vcf",
    ):
        genome = root / relative
        genome.parent.mkdir(parents=True, exist_ok=True)
        genome.touch()
    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        library = _inventory(client)
        [ada] = library["people"]
        assert ada["name"] == "Ada"
        assert {file["name"] for file in ada["files"]} == {"derived.vcf", "other.vcf"}
        assert [file["name"] for file in library["unassigned"]] == [
            "cached.vcf",
            "orphan.vcf",
        ]

        _, listing = client.request("GET", "/browse")
        status, saved = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, listing["entries"][0]["root"], "cache/cached.vcf"),
                "version": library["version"],
                "name": "Registered",
            },
        )
        assert status == 200
        library = _inventory(client)
        registered = next(p for p in library["people"] if p["id"] == saved["person_id"])
        assert [file["name"] for file in registered["files"]] == ["cached.vcf"]
