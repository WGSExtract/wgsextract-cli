"""Genome inventory and guarded registration over the authenticated HTTP API."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import psutil
import pytest

from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from wgsextract_cli.core import somalier_resources
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.server.job_record import Job, save_record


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


def test_1995_suggestion_refuses_outside_paths_and_leaves_library_unmodified(
    client: Client, work: Path
) -> None:
    (work / "reads.bam").write_bytes(b"synthetic")
    _, listing = client.request("GET", "/browse")
    location = {
        "root": listing["entries"][0]["root"],
        "path": "reads.bam",
        "id": str(uuid4()),
    }
    assert client.request("POST", "/library/suggest", location, token=None)[0] == 401
    status, rejected = client.request(
        "POST", "/library/suggest", {**location, "path": "../reads.bam"}
    )
    assert (status, rejected["error"]["code"]) == (403, "path_not_allowed")
    _, before = client.request("GET", "/library")
    status, preview = client.request("POST", "/library/suggest", location)
    assert status == 200
    assert (preview["status"], preview["reason"], preview["matches"]) == (
        "insufficient_data",
        "unsupported_format",
        [],
    )
    assert client.request("GET", "/library") == (200, before)
    assert [path.name for path in work.iterdir()] == ["reads.bam"]


def test_1995_cancel_before_comparison_submission_and_publish_routes(
    client: Client,
    work: Path,
) -> None:
    (work / "sample.vcf").touch()
    _, listing = client.request("GET", "/browse")
    _, schema = client.request("GET", "/openapi.json")
    assert {"post", "delete"} <= schema["paths"]["/v1/library/suggest"].keys()
    request = {
        "root": listing["entries"][0]["root"],
        "path": "sample.vcf",
        "id": str(uuid4()),
    }
    cancel = "/library/suggest?" + urlencode({"id": request["id"]})
    assert client.request("DELETE", cancel, token=None)[0] == 401
    assert client.request("DELETE", cancel)[0] == 200
    status, report = client.request("POST", "/library/suggest", request)
    assert (status, report["reason"], report["compared"]) == (200, "cancelled", 0)


@pytest.fixture
def comparison_client(tmp_path: Path, work: Path) -> Iterator[Client]:
    reference = tmp_path / "reference"
    reference.mkdir()
    nested = work / "Person A"
    nested.mkdir()
    with _serve(
        tmp_path, [work, nested, reference], browse_roots=[work, nested]
    ) as http:
        yield http


def test_1995_ranked_previews_require_callable_overlap_and_invalidate_cache(
    comparison_client: Client,
    work: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bcftools = shutil.which("bcftools")
    if bcftools is None:
        pytest.skip("bcftools is required for the synthetic VCF fixture")
    panel_dir = tmp_path / "reference" / "somalier"
    panel_dir.mkdir(parents=True)
    vcf = panel_dir / "synthetic.vcf"
    records = [
        "##fileformat=VCFv4.2",
        "##contig=<ID=chr1,assembly=GRCh38,length=248956422>",
        *(f"##contig=<ID=chr{chromosome},length=10000>" for chromosome in range(2, 6)),
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read depth">',
        '##FILTER=<ID=RefCall,Description="Explicit reference call">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO",
    ]
    for chrom in range(1, 6):
        for pos in range(1, 121):
            records.append(f"chr{chrom}\t{pos}\t.\tA\tG\t.\tPASS\t.")
    vcf.write_text("\n".join(records) + "\n", encoding="ascii")
    resource = somalier_resources.Resource(
        vcf.name,
        "https://example.invalid",
        hashlib.sha256(vcf.read_bytes()).hexdigest(),
    )
    monkeypatch.setitem(somalier_resources.SITES, ("hg38", True), resource)
    monkeypatch.setitem(settings, "reference_library", str(panel_dir.parent))

    def single_sample(folder: str, sample: str) -> Path:
        destination = work / folder
        destination.mkdir(exist_ok=True)
        compressed = destination / "sample.vcf.gz"
        plain = tmp_path / "genotyped.vcf"
        genotyped = [line for line in records if line.startswith("##")]
        genotyped.append(
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE"
        )
        for line in (line for line in records if not line.startswith("#")):
            chrom, pos, *_ = line.split("\t")
            position = int(pos)
            allele = position % 3
            genotype = (
                2 - allele
                if sample == "OTHER"
                else max(1, allele)
                if sample == "VARIANTS"
                else allele
            )
            depth = 4 if sample == "LOW" and position <= 30 else 30
            alt, call_filter = (".", "RefCall") if genotype == 0 else ("G", ".")
            call = f"{int(genotype == 2)}/{int(genotype >= 1)}:45:{depth}"
            genotyped.append(
                f"{chrom}\t{pos}\t.\tA\t{alt}\t.\t{call_filter}\t.\tGT:GQ:DP\t{call}"
            )
        plain.write_text("\n".join(genotyped) + "\n", encoding="ascii")
        subprocess.run(
            [bcftools, "view", "-Oz", "-o", str(compressed), str(plain)],
            check=True,
        )
        return compressed

    source = single_sample("Pending", "ONE")
    single_sample("Person A", "COPY")
    single_sample("Person B", "COPY")
    single_sample("Person C", "OTHER")
    for folder in ("Person A", "Person B", "Person C"):
        for i in range(3):
            with (work / folder / f"large-{i}.vcf").open("wb") as stream:
                stream.truncate(5 << 20)
    client = comparison_client
    _, listing = client.request("GET", "/browse")
    root = next(
        entry["root"] for entry in listing["entries"] if entry["name"] == work.name
    )
    selection = {
        "root": root,
        "path": source.relative_to(work).as_posix(),
        "id": str(uuid4()),
    }
    status, saved = client.request(
        "POST",
        "/library/register",
        {
            "root": root,
            "path": "Person A/sample.vcf.gz",
            "name": "Registered A",
        },
    )
    assert status == 200
    _, before = client.request("GET", "/library")
    people = {person["name"]: person["id"] for person in before["people"]}
    status, preview = client.request("POST", "/library/suggest", selection)
    assert (status, preview["status"], preview["compared"]) == (200, "ambiguous", 3)
    assert preview["incomplete"] is True
    assert {match["person_id"] for match in preview["matches"]} == {
        saved["person_id"],
        people["Person B"],
    }
    match = preview["matches"][0]
    assert (match["shared_sites"], match["chromosomes"], match["relatedness"]) == (
        600,
        5,
        1,
    )
    assert client.request("GET", "/library") == (200, before)
    for path in work.glob("Person */large-*.vcf"):
        path.unlink()

    single_sample("Person B", "OTHER")
    _, after = client.request("POST", "/library/suggest", selection)
    assert (after["status"], [entry["person_id"] for entry in after["matches"]]) == (
        "match",
        [saved["person_id"]],
    )
    single_sample("Person A", "OTHER")
    _, unrelated = client.request("POST", "/library/suggest", selection)
    assert (unrelated["status"], unrelated["matches"]) == ("no_match", [])
    for poor in ("LOW", "VARIANTS"):
        single_sample("Pending", poor)
        _, incomplete = client.request("POST", "/library/suggest", selection)
        assert (incomplete["status"], incomplete["compared"]) == (
            "insufficient_data",
            0,
        )
    cache_file = tmp_path / "state" / "library-suggestion-cache.json"
    assert cache_file.is_file()
    assert sorted(path.name for path in work.rglob("*.gz")) == ["sample.vcf.gz"] * 4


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


_DISK_JOB = """
import json
import sys
import time
from pathlib import Path

request = json.loads(sys.stdin.readline())
print(json.dumps({"event": "progress", "stage": "waiting"}), flush=True)
if request["op"] == "bam/sort":
    outdir = Path(request["params"]["outdir"])
    name = Path(request["params"]["input"]).name
    while not (outdir / f"finish-{name}").exists():
        time.sleep(0.01)
    print(json.dumps({"event": "result", "result": {"status": "ok"}}), flush=True)
else:
    sys.stdin.readline()
"""


def test_1997_disk_budgets_follow_active_jobs_and_distinct_filesystems(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    temp = tmp_path / "scratch"
    temp.mkdir()
    alias = work / "nested"
    alias.mkdir()
    partial = temp / "sort.partial"
    partial.touch()
    input_ = work / "fixture.bam"
    input_.write_bytes(b"synthetic analysis input" * 100)
    monkeypatch.setitem(settings, "temp_directory", str(temp))
    real_stat = Path.stat
    usage = shutil.disk_usage(work)

    def stat_on_two_volumes(path: Path, **options: bool) -> os.stat_result:
        info = real_stat(path, **options)
        if path.is_relative_to(temp):
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)
        return info

    def capacity(path: Path | str) -> object:
        available = (
            usage.free - real_stat(partial).st_size
            if Path(path).is_relative_to(temp)
            else usage.free
        )
        return usage._replace(free=available)

    monkeypatch.setattr(Path, "stat", stat_on_two_volumes)
    monkeypatch.setattr(shutil, "disk_usage", capacity)
    monkeypatch.setattr(psutil, "disk_partitions", lambda **_: [])

    with _serve(
        tmp_path,
        [work, alias, temp],
        worker_command=[sys.executable, "-c", _DISK_JOB],
    ) as client:

        def disks() -> dict:
            status, inventory = client.request("GET", "/disks")
            assert status == 200
            return {disk["name"]: disk for disk in inventory["disks"]}

        def wait_until_ready(job_id: str) -> None:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                _, job = client.request("GET", f"/jobs/{job_id}")
                if job.get("progress", {}).get("stage") == "waiting":
                    return
                assert job["status"] in {"queued", "running"}
                time.sleep(0.01)
            pytest.fail("The synthetic worker did not report progress.")

        assert set(disks()) == {str(work), str(temp)}
        first_status, first = client.request(
            "POST",
            "/ops/bam/sort",
            {"input": str(input_), "outdir": str(work), "threads": 2, "memory": "512M"},
        )
        later = work / "queued.bam"
        _, second = client.request(
            "POST",
            "/ops/bam/sort",
            {"input": str(later), "outdir": str(work), "threads": 2, "memory": "512M"},
        )
        queued_status, queued = client.request(
            "POST", "/ops/bam/index", {"input": str(input_)}
        )
        assert second["status"] == "queued"
        wait_until_ready(first["id"])
        assert (first_status, first["status"], queued_status, queued["status"]) == (
            202,
            "running",
            202,
            "queued",
        )
        before = disks()
        assert all(disk["reserved_bytes"] > 0 for disk in before.values())
        partial.write_bytes(b"x" * 4096)
        growing = disks()
        assert (
            growing[str(temp)]["free_bytes"] == before[str(temp)]["free_bytes"] - 4096
        )
        assert (
            growing[str(temp)]["reserved_bytes"] == before[str(temp)]["reserved_bytes"]
        )

        later.write_bytes(b"synthetic analysis input" * 200)
        (work / f"finish-{input_.name}").touch()
        _, finished = client.request("GET", f"/jobs/{first['id']}?wait=10")
        assert finished["status"] == "succeeded"
        wait_until_ready(second["id"])
        later_disks = disks()
        assert (
            later_disks[str(work)]["reserved_bytes"]
            > before[str(work)]["reserved_bytes"]
        )
        (work / f"finish-{later.name}").touch()
        _, completed = client.request("GET", f"/jobs/{second['id']}?wait=10")
        assert completed["status"] == "succeeded"
        wait_until_ready(queued["id"])
        unknown = disks()
        assert unknown[str(work)]["reserved_bytes"] is None
        assert unknown[str(work)]["unestimated_jobs"] == 1
        assert unknown[str(temp)]["reserved_bytes"] == 0
        assert client.request("DELETE", f"/jobs/{queued['id']}")[0] in {200, 202}
        _, cancelled = client.request("GET", f"/jobs/{queued['id']}?wait=10")
        assert cancelled["status"] == "cancelled"
        assert all(disk["reserved_bytes"] == 0 for disk in disks().values())
        automatic = work / "automatic.bam"
        automatic.write_bytes(input_.read_bytes())
        _, sorting = client.request(
            "POST", "/ops/bam/sort", {"input": str(automatic), "outdir": str(work)}
        )
        wait_until_ready(sorting["id"])
        assert all(disk["reserved_bytes"] is None for disk in disks().values())
        assert client.request("DELETE", f"/jobs/{sorting['id']}")[0] in {200, 202}


@pytest.mark.skipif(sys.platform != "linux", reason="Linux Btrfs mount inventory")
def test_1997_btrfs_subvolumes_share_one_capacity_entry(
    tmp_path: Path,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    subvolume = work / "subvolume"
    subvolume.mkdir()
    partitions = [
        SimpleNamespace(device="/dev/example", fstype="btrfs", mountpoint=str(path))
        for path in (work, subvolume)
    ]
    monkeypatch.setattr(psutil, "disk_partitions", lambda **_: partitions)
    real_stat = Path.stat

    def subvolume_device(path: Path, **options: bool) -> os.stat_result:
        info = real_stat(path, **options)
        if path == subvolume:
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(Path, "stat", subvolume_device)
    with _serve(tmp_path, [work, subvolume]) as client:
        status, response = client.request("GET", "/disks")
        assert status == 200
        assert [disk["name"] for disk in response["disks"]] == [str(work)]


def test_1997_interrupted_job_recovery_does_not_restore_reservations(
    tmp_path: Path,
    work: Path,
) -> None:
    job = Job(
        "20261203-111200-112233",
        "bam/sort",
        "job",
        {"input": str(work / "sample.bam"), "outdir": str(work)},
        status="running",
    )
    jobs = tmp_path / "state" / "jobs"
    jobs.mkdir(parents=True)
    save_record(jobs, job.record())
    with _serve(tmp_path, [work]) as http:
        _, interrupted = http.request("GET", f"/jobs/{job.id}")
        assert interrupted["status"] == "interrupted"
        _, disk = http.request("GET", "/disks")
        assert disk["disks"][0]["reserved_bytes"] == 0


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
