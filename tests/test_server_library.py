"""Genome inventory and guarded registration over the authenticated HTTP API."""

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from functools import partial
from pathlib import Path
from threading import Event, Lock
from typing import Any, NoReturn, ParamSpec, TypeVar
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from tests.sex_fixtures import distributed_alignment
from tests.yleaf_helpers import make_data
from wgsextract_cli.core import quick_sex, somalier_resources
from wgsextract_cli.core.alignment.metrics import DEPTH_SAMPLED
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.quick_sex import file_sex
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.server import library_browse, library_sex
from wgsextract_cli.server.library_suggest_http import ComparisonSlot

_P = ParamSpec("_P")
_T = TypeVar("_T")


class _TrackingSexPool(ThreadPoolExecutor):
    """ThreadPoolExecutor that lets tests wait deterministically for sex screens."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._futures_lock = Lock()
        self._futures: list[Future[Any]] = []

    def submit(
        self, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> Future[_T]:
        future = super().submit(fn, *args, **kwargs)
        with self._futures_lock:
            self._futures.append(future)
        return future

    def submitted(self) -> list[Future[Any]]:
        with self._futures_lock:
            return list(self._futures)

    def wait_pending(self, *, timeout: float = 60.0) -> None:
        while True:
            with self._futures_lock:
                pending = list(self._futures)
                self._futures.clear()
            if not pending:
                return
            done, not_done = wait_futures(pending, timeout=timeout)
            assert not not_done, "Library did not finish its local screening"
            for future in done:
                future.result()


@pytest.fixture
def client(tmp_path: Path, work: Path) -> Iterator[Client]:
    with _serve(tmp_path, [work], browse_roots=[work]) as http:
        yield http


@pytest.fixture
def sex_client(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Client, _TrackingSexPool]]:
    pools: list[_TrackingSexPool] = []

    def make_pool(*args: Any, **kwargs: Any) -> _TrackingSexPool:
        pool = _TrackingSexPool(*args, **kwargs)
        pools.append(pool)
        return pool

    # Keep library sex-screen integration tests immune to CPU starvation under
    # -n 4; timeout behaviour is tested deterministically in test_sex_inference.py.
    monkeypatch.setattr(quick_sex, "TIME_LIMIT", 60.0)
    monkeypatch.setattr(library_sex, "ThreadPoolExecutor", make_pool)
    with _serve(tmp_path, [work], browse_roots=[work]) as http:
        [pool] = pools
        yield http, pool


@needs_tools("samtools")
def test_2102_library_preserves_conflicting_evidence_and_honors_declaration(
    sex_client: tuple[Client, _TrackingSexPool],
    work: Path,
) -> None:
    client, pool = sex_client
    female = Path(distributed_alignment(work / "a.bam", x_depth=4, y_depth=0))
    distributed_alignment(work / "b.bam")
    before = set(work.iterdir())
    _inventory(client)
    pool.wait_pending()
    person = _inventory(client)["people"][0]
    assert not any(file.get("sex_pending") for file in person["files"])
    assert person["sex_evidence"]["value"] == "Unknown"
    assert "files disagree" in person["sex_evidence"]["method"]
    assert {file["observed_sex"]["value"] for file in person["files"]} == {
        "Female",
        "Male",
    }
    assert set(work.iterdir()) == before
    files = {file["name"]: file["y_sex_evidence"]["value"] for file in person["files"]}
    assert files == {"a.bam": "Female", "b.bam": "Male"}
    assets = make_data(work / "assets")
    for path, should_block in ((female, True), (work / "b.bam", False)):
        status, estimate = client.request(
            "POST",
            "/estimate",
            {
                "op": "lineage/y",
                "params": {
                    "input": str(path),
                    "outdir": str(work / "result"),
                    "tree_file": str(assets / "tree.json"),
                    "pos_file": str(assets / "hg38/new_positions.txt"),
                },
            },
        )
        assert status == 200 and estimate["ready"] is not should_block
        assert (
            any(row["code"] == "no_y_chromosome" for row in estimate["diagnostics"])
            is should_block
        )

    SampleWorkspace(work).set_overrides({"sex": "Male"}, female)
    person = _inventory(client)["people"][0]
    assert (
        person["sex_evidence"]["value"] == "Male" and person["sex_evidence"]["declared"]
    )
    assert person["files"][0]["observed_sex"]["value"] == "Female"


@needs_tools("samtools")
def test_2102_rechecking_unknown_file_does_not_remove_supported_person_sex(
    sex_client: tuple[Client, _TrackingSexPool],
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, pool = sex_client
    now = 100.0
    monkeypatch.setattr(library_sex, "monotonic", lambda: now)
    distributed_alignment(work / "female.bam", x_depth=4, y_depth=0)
    distributed_alignment(work / "thin.bam", narrow_x=True)
    _inventory(client)
    pool.wait_pending()
    person = _inventory(client)["people"][0]
    assert not any(file.get("sex_pending") for file in person["files"])
    old = next(file for file in person["files"] if file["name"] == "thin.bam")
    assert old["sex_evidence"]["value"] == "Unknown"
    assert person["sex_evidence"]["value"] == "Female"

    now += 301
    refreshed = _inventory(client)["people"][0]
    thin = next(file for file in refreshed["files"] if file["name"] == "thin.bam")
    assert thin["sex_refreshing"] and not thin.get("sex_pending")
    assert thin["sex_evidence"] == old["sex_evidence"]
    assert refreshed["sex_evidence"] == person["sex_evidence"]
    pool.wait_pending()


@needs_tools("samtools")
def test_2102_nested_file_keeps_inherited_y_eligibility_without_index(
    client: Client,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(quick_sex, "TIME_LIMIT", 60.0)
    nested = work / "reads"
    nested.mkdir()
    reads = Path(distributed_alignment(nested / "female.bam", x_depth=4, y_depth=0))
    file_sex(reads, workspace=SampleWorkspace(work))
    Path(f"{reads}.bai").unlink()
    [person] = _inventory(client)["people"]
    [file] = person["files"]
    assert file["y_sex_evidence"]["value"] == "Female"
    status, estimate = client.request(
        "POST",
        "/estimate",
        {
            "op": "lineage/y",
            "params": {"input": str(reads), "outdir": str(work / "result")},
        },
    )
    assert status == 200 and not estimate["ready"]
    assert any(row["code"] == "no_y_chromosome" for row in estimate["diagnostics"])


def test_2102_first_screen_runs_before_expired_unknown_refreshes(
    sex_client: tuple[Client, _TrackingSexPool],
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, pool = sex_client
    now = 100.0
    monkeypatch.setattr(library_sex, "monotonic", lambda: now)
    for i in range(8):
        (work / f"a{i}.bam").write_bytes(b"BAM")
        (work / f"a{i}.bam.bai").write_bytes(b"BAI")

    phase2_order: list[str] = []
    refresh_started = Event()
    release_refreshes = Event()

    def screen(path: Path, *, raw: bool = False) -> library_sex.SexEvidence:
        if now > 400:
            phase2_order.append(path.name)
            if path.name.startswith("a"):
                refresh_started.set()
                release_refreshes.wait(timeout=60)
        if path.name == "new.bam":
            return library_sex.SexEvidence("Female", "chrX/chrY depth", "high")
        return library_sex.SexEvidence()

    monkeypatch.setattr(library_sex, "detect_sex", screen)

    first = _inventory(client)["people"][0]["files"]
    assert all(file.get("sex_pending") for file in first)
    pool.wait_pending()
    seeded = _inventory(client)["people"][0]["files"]
    assert not any(file.get("sex_pending") for file in seeded)

    (work / "new.bam").write_bytes(b"BAM")
    (work / "new.bam.bai").write_bytes(b"BAI")
    now += 301
    try:
        _inventory(client)
        submitted = pool.submitted()
        assert len(submitted) > 1, "Expected both first-screen and refresh tasks"
        # On the 1-worker pool, entering the first blocked refresh proves every
        # task queued ahead of it has already completed its future.
        assert refresh_started.wait(timeout=60), "Expired refresh never started"
        assert phase2_order[0] == "new.bam", (
            f"Refreshes ran before the first-time screen: {phase2_order}"
        )
        assert submitted[0].done()
        files = _inventory(client)["people"][0]["files"]
        new = next(file for file in files if file["name"] == "new.bam")
        assert new["y_sex_evidence"]["value"] == "Female"
    finally:
        release_refreshes.set()
        pool.wait_pending()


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
        "mean_coverage", alignment, 32.5, method=DEPTH_SAMPLED, confidence="high"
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
    assert cram["depth_estimated"] is True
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


def test_2102_library_does_not_read_oversized_workspace_for_sex_fallback(
    client: Client,
    work: Path,
) -> None:
    folder = work / "Sample"
    folder.mkdir()
    (folder / "genome-config.toml").write_text("", encoding="utf-8")
    (folder / "sample.bam").write_bytes(b"fixture")
    workspace = SampleWorkspace(folder)
    workspace.set_overrides({"sex": "Female"})
    with workspace.path.open("a", encoding="utf-8") as handle:
        handle.write("\n#" + "x" * (1 << 20))
    person = next(
        person for person in _inventory(client)["people"] if person["name"] == "Sample"
    )
    [file] = person["files"]
    assert file["y_sex_evidence"]["value"] == "Unknown"
    assert not file["y_sex_evidence"]["declared"]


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
    assert status == 200, report
    assert (report["status"], report["reason"], report["compared"]) == (
        "insufficient_data",
        "cancelled",
        0,
    )


_REGISTERED_DIGEST_FOLDER = "a41b" * 10


@pytest.fixture
def comparison_client(tmp_path: Path, work: Path) -> Iterator[Client]:
    reference = tmp_path / "reference"
    reference.mkdir()
    nested = work / _REGISTERED_DIGEST_FOLDER
    nested.mkdir()
    # Keep the integration preview test immune to CPU starvation under -n 4;
    # timeout behaviour is tested deterministically in test_server_library_suggest.py.
    with _serve(
        tmp_path,
        [work, nested, reference],
        browse_roots=[work, nested],
        comparison_slot=ComparisonSlot(time_limit=60.0),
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
    # A registered file remains a candidate even if its folder cannot name a person.
    registered_folder = _REGISTERED_DIGEST_FOLDER
    single_sample(registered_folder, "COPY")
    single_sample("Person B", "COPY")
    single_sample("Person C", "OTHER")
    for folder in ("Person B", "Person C"):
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
            **_choice(client, root, f"{registered_folder}/sample.vcf.gz"),
            "name": "Registered A",
            "version": _inventory(client)["version"],
        },
    )
    assert status == 200
    _, before = client.request("GET", "/library")
    people = {person["name"]: person["id"] for person in before["people"]}
    status, preview = client.request("POST", "/library/suggest", selection)
    assert status == 200, preview
    assert (preview["status"], preview["compared"]) == ("ambiguous", 3)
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
    visibility = f"/library/files/{saved['file_id']}/visibility"
    assert (
        client.request(
            "POST",
            visibility,
            {"version": before["version"], "confirmed": True, "listed": False},
        )[0]
        == 200
    )
    assert (
        client.request(
            "POST",
            f"/library/people/{people['Person B']}/remove",
            {"version": _inventory(client)["version"], "confirmed": True},
        )[0]
        == 200
    )
    status, excluded = client.request("POST", "/library/suggest", selection)
    assert status == 200, excluded
    assert (excluded["status"], excluded["matches"], excluded["compared"]) == (
        "insufficient_data",
        [],
        1,
    )
    assert (
        client.request(
            "POST",
            visibility,
            {
                "version": _inventory(client)["version"],
                "confirmed": True,
                "listed": True,
            },
        )[0]
        == 200
    )
    for path in work.glob("Person */large-*.vcf"):
        path.unlink()

    single_sample("Person B", "OTHER")
    status, after = client.request("POST", "/library/suggest", selection)
    assert status == 200, after
    assert (after["status"], [entry["person_id"] for entry in after["matches"]]) == (
        "match",
        [saved["person_id"]],
    )
    single_sample(registered_folder, "OTHER")
    status, unrelated = client.request("POST", "/library/suggest", selection)
    assert status == 200, unrelated
    assert (unrelated["status"], unrelated["matches"]) == ("no_match", [])
    for poor in ("LOW", "VARIANTS"):
        single_sample("Pending", poor)
        status, incomplete = client.request("POST", "/library/suggest", selection)
        assert status == 200, incomplete
        assert (incomplete["status"], incomplete["compared"]) == (
            "insufficient_data",
            0,
        )
    cache_file = tmp_path / "state" / "library-suggestion-cache.json"
    assert cache_file.is_file()
    assert sorted(path.name for path in work.rglob("*.gz")) == ["sample.vcf.gz"] * 4


def _browse_path(root: str, path: str = "") -> str:
    return "/browse?" + urlencode({"root": root, "path": path})


def _inventory(client: Client, *, including_unlisted: bool = False) -> dict[str, Any]:
    status, inventory = client.request(
        "GET", "/library?include_unlisted=1" if including_unlisted else "/library"
    )
    assert status == 200
    assert isinstance(inventory, dict)
    return inventory


@needs_tools("samtools")
def test_next_coverage_receipts_keep_whole_file_stats_separate_from_regions(
    tmp_path: Path, work: Path
) -> None:
    source = work / "short.bam"
    sam_to_bam(
        [
            "@SQ\tSN:chr1\tLN:200000",
            "@SQ\tSN:chr2\tLN:2000",
            f"r\t0\tchr1\t101\t60\t100M\t*\t0\t0\t{'A' * 100}\t{'I' * 100}",
        ],
        source,
    )

    def run(
        client: Client, command: str, **params: object
    ) -> tuple[str, dict[str, Any]]:
        status, queued = client.request(
            "POST",
            f"/ops/info/{command}",
            {"input": str(source), "outdir": str(work), **params},
        )
        assert status == 202, queued
        job_id = queued["id"]
        status, job = client.request("GET", f"/jobs/{job_id}?wait=30")
        assert status == 200 and job["status"] == "succeeded", job
        status, outcome = client.request("GET", f"/jobs/{job_id}/coverage")
        assert status == 200, outcome
        return job_id, outcome

    def file(client: Client) -> dict[str, Any]:
        return next(
            file
            for person in _inventory(client)["people"]
            for file in person["files"]
            if file["name"] == source.name
        )

    with _serve(tmp_path, [work]) as client:
        assert "depth" not in file(client)
        exact_id, exact = run(client, "calculate-coverage", with_bins=True)
        assert exact["summary"]["scope"] == "whole_file"
        assert exact["summary"]["mean_depth"] == pytest.approx(100 / 200000)
        assert exact["summary"]["mapped_pct"] == 100
        assert exact["summary"]["read_length"] == 100
        assert exact["summary"]["paired"] is False
        assert [row["name"] for row in exact["summary"]["chromosomes"]] == ["chr1"]
        assert exact["summary"]["chromosomes"][0]["depth"] > 0
        assert exact["bands"]["rows"][0]["fractions"] == pytest.approx(
            [0.9995, 0.0005, 0, 0]
        )
        assert file(client)["coverage"]["job_id"] == exact_id

        _, region = run(
            client, "calculate-coverage", region="chr1:101-200", with_bins=True
        )
        assert region["summary"]["scope"] == "region"
        assert "mean_depth" not in region["summary"]
        assert region["bands"]["rows"] == [{"name": "chr1", "fractions": [0, 1, 0, 0]}]
        assert file(client)["coverage"]["job_id"] == exact_id

        sampled_id, sampled = run(client, "coverage-sample")
        assert sampled["summary"]["sampled"] is True
        assert sampled["summary"]["breadth_method"] == "sampled_windows"
        assert sampled["summary"]["mean_depth"] == pytest.approx(100 / 200000)
        library = file(client)
        assert library["coverage"]["job_id"] == sampled_id
        assert (
            "depth_estimated" not in library
        )  # The mean uses counts, not sampled breadth.

    # Rebuild the receipt cache after a restart. Changing the contents while
    # preserving size and mtime must still invalidate both projections.
    with _serve(tmp_path, [work]) as client:
        assert file(client)["coverage"]["job_id"] == sampled_id
        _, job = client.request("GET", f"/jobs/{exact_id}")
        bins = Path(
            next(
                row["path"]
                for row in job["result"]["outputs"]
                if row["role"] == "coverage_bins"
            )
        )
        bins_stat = bins.stat()
        bins.write_bytes(
            bins.read_bytes()
            .replace(b"0.99950000", b"0.89950000")
            .replace(b"0.00050000", b"0.10050000")
        )
        os.utime(bins, ns=(bins_stat.st_atime_ns, bins_stat.st_mtime_ns))
        status, changed = client.request("GET", f"/jobs/{exact_id}/coverage")
        assert status == 200 and changed["bands_unavailable"] is True
        assert "bands" not in changed

        saved = source.stat()
        with source.open("r+b") as stream:
            stream.seek(-1, os.SEEK_END)
            stream.write(b"\xff")
        os.utime(source, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        assert {"depth", "coverage"}.isdisjoint(file(client))
        status, stale = client.request("GET", f"/jobs/{sampled_id}/coverage")
        assert status == 409 and stale["error"]["code"] == "coverage_source_unverified"


def _choice(client: Client, root: str, relative: str) -> dict[str, str]:
    parent = Path(relative).parent.as_posix()
    status, listing = client.request(
        "GET", _browse_path(root, "" if parent == "." else parent)
    )
    assert status == 200
    entry = next(item for item in listing["entries"] if item["path"] == relative)
    return {key: entry[key] for key in ("root", "path", "file_version")}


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
                {
                    "root": by_name[root],
                    "path": "sample.bam",
                    "name": name,
                    "version": _inventory(client)["version"],
                    "file_version": body["entries"][0]["file_version"],
                },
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
    version = _inventory(client)["version"]
    status, body = client.request(
        "POST",
        "/library/register",
        {
            "root": root,
            "path": "alias/genome.bam",
            "name": "Example",
            "version": version,
            "file_version": version,
        },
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
    SampleWorkspace(work).record(
        "build", genome, "hg38", method="fixture", confidence="high"
    )
    second = work / "other.cram"
    second.touch()
    before = {item.name: item.stat().st_mtime_ns for item in work.iterdir()}

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        _, listing = client.request("GET", "/browse")
        root = listing["entries"][0]["root"]
        choice = _choice(client, root, genome.name)
        assign = {**choice, "name": "Example", "version": _inventory(client)["version"]}
        assert client.request("POST", "/library/register", assign, token=None)[0] == 401
        assert (
            client.request(
                "POST", "/library/register", {**assign, "person_id": "unavailable"}
            )[0]
            == 400
        )
        status, first = client.request("POST", "/library/register", assign)
        assert status == 200
        committed = _inventory(client)
        assert first["version"] == committed["version"]
        assert client.request("POST", "/library/register", assign) == (200, first)
        assert _inventory(client)["version"] == committed["version"]
        replay_status, replay = client.request(
            "POST", "/library/register", {**assign, "name": "Stale edit"}
        )
        assert (replay_status, replay["error"]["code"]) == (409, "library_changed")

    if os.name != "nt":
        genome.chmod(0o640)
    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        status, result = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, root, second.name),
                "person_id": first["person_id"],
                "version": _inventory(client)["version"],
            },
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
        assert (
            next(file for file in person["files"] if file["name"] == genome.name)[
                "build"
            ]
            == "hg38"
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
    choice = _choice(client, listing["entries"][0]["root"], genome.name)
    status, registered = client.request(
        "POST",
        "/library/register",
        {**choice, "name": "Original Person", "version": _inventory(client)["version"]},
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


def test_1994_person_edit_and_remove_preserve_genomes_and_results(
    tmp_path: Path, work: Path
) -> None:
    # This file is visible only after manual registration, outside the scan depth.
    deep = work.joinpath(*(["nested"] * 9))
    deep.mkdir(parents=True)
    genome = deep / "synthetic.bam"
    sources = {
        genome: b"synthetic genome",
        work / "result.vcf": b"synthetic result",
    }
    for path, content in sources.items():
        path.write_bytes(content)
    before = {path: path.stat().st_mtime_ns for path in work.rglob("*")}

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        route = f"/library/people/{person['id']}"
        edit = {
            "version": initial["version"],
            "name": "Renamed",
            "note": "Fixture note",
        }
        assert client.request("POST", route, edit, token=None)[0] == 401
        assert client.request("POST", route, {**edit, "note": "two\nlines"})[0] == 400
        assert client.request("POST", route, edit)[0] == 200
        _, listing = client.request("GET", "/browse")
        status, _ = client.request(
            "POST",
            "/library/register",
            {
                **_choice(
                    client,
                    listing["entries"][0]["root"],
                    genome.relative_to(work).as_posix(),
                ),
                "person_id": person["id"],
                "version": _inventory(client)["version"],
            },
        )
        assert status == 200

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        inventory = _inventory(client)
        [renamed] = inventory["people"]
        assert (renamed["id"], renamed["name"], renamed["note"]) == (
            person["id"],
            "Renamed",
            "Fixture note",
        )
        removal = {"version": inventory["version"], "confirmed": True}
        assert (
            client.request("POST", f"{route}/remove", {**removal, "confirmed": 1})[0]
            == 400
        )
        assert client.request("POST", f"{route}/remove?path=", removal)[0] == 400
        assert client.request("POST", f"{route}/remove", removal)[0] == 200

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        removed = _inventory(client)
        assert not removed["people"]
        assert {file["name"] for file in removed["unassigned"]} == {
            path.name for path in sources
        }
    with _serve(tmp_path / "other-state", [work], browse_roots=[work]) as client:
        assert _inventory(client)["people"][0]["name"] == work.name

    assert {
        path: path.read_bytes() for path in work.rglob("*") if path.is_file()
    } == sources
    assert {path: path.stat().st_mtime_ns for path in work.rglob("*")} == before


def test_1994_unlisted_file_stays_hidden_until_restored_without_touching_source(
    tmp_path: Path, work: Path
) -> None:
    genome = work / "synthetic.cram"
    genome.write_bytes(b"synthetic")
    before = genome.stat().st_mtime_ns
    with _serve(tmp_path, [work]) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        [file] = person["files"]
        route = f"/library/files/{file['id']}/visibility"
        hide = {"version": initial["version"], "listed": False, "confirmed": True}
        assert client.request("POST", route, hide, token=None)[0] == 401
        assert client.request("POST", route, {**hide, "path": str(genome)})[0] == 400
        status, receipt = client.request("POST", route, hide)
        assert status == 200
        default = _inventory(client)
        assert not default["people"][0]["files"]
        assert not default["unlisted"]

    with _serve(tmp_path, [work]) as client:
        [unlisted] = _inventory(client, including_unlisted=True)["unlisted"]
        assert (unlisted["id"], unlisted["name"], unlisted["location"]) == (
            file["id"],
            file["name"],
            str(genome.resolve()),
        )
        assert "sex_pending" not in unlisted
        assert (
            client.request(
                "POST",
                route,
                {"version": receipt["version"], "confirmed": True, "listed": True},
            )[0]
            == 200
        )
        assert _inventory(client)["people"] == [person]

    assert genome.read_bytes() == b"synthetic"
    assert genome.stat().st_mtime_ns == before


def test_1994_replaced_deep_file_cannot_be_misassigned_or_stranded_unlisted(
    tmp_path: Path, work: Path
) -> None:
    folder = work / "original-root"
    deep = folder.joinpath(*(["d"] * 23))
    deep.mkdir(parents=True)
    genome = deep / "synthetic.bam"
    genome.write_bytes(b"original")
    with _serve(tmp_path, [folder], browse_roots=[folder]) as client:
        _, listing = client.request("GET", "/browse")
        root = listing["entries"][0]["root"]
        relative = genome.relative_to(folder).as_posix()
        version = _inventory(client)["version"]
        choice = _choice(client, root, relative)
        original = genome.stat()
        genome.write_bytes(b"replaced")
        os.utime(genome, ns=(original.st_atime_ns, original.st_mtime_ns))
        status, reply = client.request(
            "POST",
            "/library/register",
            {**choice, "name": "Original person", "version": version},
        )
        assert (status, reply["error"]["code"]) == (409, "file_changed")

        status, registered = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, root, relative),
                "name": "New person",
                "version": version,
            },
        )
        assert status == 200

    registry_path = tmp_path / "state" / "library.json"
    assignment = json.loads(registry_path.read_text(encoding="utf-8"))["assignments"][
        registered["file_id"]
    ]
    assignment.pop("location")
    registry_path.write_text(
        json.dumps(
            {registered["file_id"]: {**assignment, "root": root, "path": relative}}
        ),
        encoding="utf-8",
    )
    route = f"/library/files/{registered['file_id']}/visibility"
    with _serve(tmp_path, [folder], browse_roots=[folder]) as client:
        status, hidden = client.request(
            "POST",
            route,
            {
                "version": _inventory(client)["version"],
                "confirmed": True,
                "listed": False,
            },
        )
        assert status == 200

    with _serve(tmp_path, [work], browse_roots=[work]) as client:
        inventory = _inventory(client, including_unlisted=True)
        assert inventory["people"][0]["id"] == registered["person_id"]
        assert inventory["unlisted"][0]["id"] == registered["file_id"]

        genome.write_bytes(b"an updated file at the hidden location")
        restore = {"version": hidden["version"], "confirmed": True, "listed": True}
        status, reply = client.request("POST", route, restore)
        assert (status, reply["error"]["code"]) == (409, "library_changed")
        inventory = _inventory(client, including_unlisted=True)
        [item] = inventory["unlisted"]
        assert item["location"] == str(genome.resolve())
        assert (
            client.request("POST", route, {**restore, "version": inventory["version"]})[
                0
            ]
            == 200
        )
        restored = _inventory(client)
        assert not restored["people"]
        assert [file["id"] for file in restored["unassigned"]] == [item["id"]]
    assert genome.read_bytes() == b"an updated file at the hidden location"


def test_2603_browse_all_files_is_metadata_only_and_explicitly_scoped(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = work / "config.toml"
    config.write_text("# fixture\n", encoding="utf-8")
    raw = work / "genome.txt"
    raw.write_text("# 23andMe fixture\n", encoding="utf-8")
    root_id = hashlib.sha256(os.fsencode(work.resolve())).hexdigest()
    outside = tmp_path / "other"
    outside.mkdir()
    outside_id = hashlib.sha256(os.fsencode(outside.resolve())).hexdigest()
    if os.name != "nt":
        (work / "link.toml").symlink_to(outside / "private.toml")

    def refuse_content_reads(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Metadata-only browsing opened file contents")

    monkeypatch.setattr(
        library_browse,
        "browse",
        partial(library_browse.browse, open_file=refuse_content_reads),
    )
    with _serve(tmp_path, [work, outside], browse_roots=[work]) as http:
        url = f"/browse?root={root_id}"
        status, listing = http.request("GET", f"{url}&files=all")
        assert status == 200
        assert listing["entries"] == [
            {
                "root": root_id,
                "path": "config.toml",
                "name": "config.toml",
                "kind": "file",
                "size_bytes": config.stat().st_size,
            },
            {
                "root": root_id,
                "path": "genome.txt",
                "name": "genome.txt",
                "kind": "file",
                "size_bytes": raw.stat().st_size,
            },
        ]
        assert http.request("GET", f"/browse?root={outside_id}&files=all")[0] == 403
        assert http.request("GET", f"{url}&path=..&files=all")[0] == 403
        assert http.request("GET", f"{url}&files=all&files=all")[0] == 400


def test_2654_library_scan_allows_intra_root_symlinks_with_cycle_protection_and_keeps_delete_safe(
    client: Client, tmp_path: Path, work: Path
) -> None:
    from wgsextract_cli.core.folder_scope import supports_safe_dir_fd_links
    from wgsextract_cli.server.library_outputs import (
        delete_verified_outputs,
        verify_regular_file_in_root,
    )
    from wgsextract_cli.server.operations import PathGuard, RequestError

    if not supports_safe_dir_fd_links():
        pytest.skip(
            "intra-root symlink traversal requires dir_fd no-follow link resolution"
        )

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bam").write_bytes(b"secret")

    # Hidden storage inside the same allowed root exposed through intra-root symlinks.
    storage = work / ".storage"
    alice_real = storage / "alice"
    alice_real.mkdir(parents=True)
    real_bam = alice_real / "v2.bam"
    real_bam.write_bytes(b"synthetic-bam")

    bob_dir = work / "Bob"
    bob_dir.mkdir()
    bob_vcf = bob_dir / "bob.vcf"
    bob_vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    try:
        # Intra-root directory symlink to hidden storage + intra-root file symlink.
        (work / "Alice").symlink_to(alice_real, target_is_directory=True)
        latest_link = bob_dir / "latest.vcf"
        latest_link.symlink_to(bob_vcf)
        # Ancestor cycle and mutual directory cycle inside work.
        (bob_dir / "back_to_root").symlink_to(work, target_is_directory=True)
        (work / "loop_self").symlink_to(work / "loop_self")
        # Broken symlink and escaping symlinks.
        (work / "broken.bam").symlink_to(work / "missing.bam")
        (work / "escape.bam").symlink_to(outside / "secret.bam")
        (work / "escape_dir").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    status, inventory = client.request("GET", "/library")
    assert status == 200, inventory
    assert inventory["truncated"] is False
    files_by_person = {
        person["name"]: [file["name"] for file in person["files"]]
        for person in inventory["people"]
    }
    assert files_by_person == {
        "Alice": ["v2.bam"],
        "Bob": ["bob.vcf", "latest.vcf"],
    }
    assert "secret.bam" not in str(inventory)
    assert "broken.bam" not in str(inventory)

    # Destructive output verification and deletion still strictly refuse even an intra-root symlink.
    from wgsextract_cli.server.library import file_stamp
    from wgsextract_cli.server.transport import LibraryFile

    guard = PathGuard([work], allow_destructive=True)
    with pytest.raises(RequestError) as refused:
        verify_regular_file_in_root(latest_link, guard)
    assert (refused.value.status, refused.value.code) == (403, "path_not_allowed")

    bob_entry = next(p for p in inventory["people"] if p["name"] == "Bob")
    latest_entry = next(f for f in bob_entry["files"] if f["name"] == "latest.vcf")
    latest_id = str(latest_entry["id"])
    latest_generated = LibraryFile(
        id=latest_id,
        name=str(latest_entry["name"]),
        kind="VCF",
        size_bytes=int(latest_entry["size_bytes"]),
        status="ready",
        origin="generated",
    )
    with pytest.raises(RequestError) as refused_del:
        delete_verified_outputs(
            [latest_id],
            {latest_id: latest_generated},
            {latest_id: latest_link},
            {latest_id: file_stamp(latest_link.lstat())},
            guard,
        )
    assert (refused_del.value.status, refused_del.value.code) == (
        403,
        "path_not_allowed",
    )
    assert latest_link.is_symlink()
    assert bob_vcf.exists()


def test_2654_scan_library_never_probes_unconfigured_unc_symlink_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.server.library import scan_library
    from wgsextract_cli.server.operations import PathGuard

    root = tmp_path / "root"
    bob = root / "Bob"
    bob.mkdir(parents=True)
    (bob / "good.vcf").write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    evil_unc = bob / "evil_unc.vcf"
    evil_dir = bob / "evil_dir"
    evil_hop = bob / "hop.vcf"
    try:
        evil_unc.symlink_to(r"\\host\share\secret.vcf")
        evil_dir.symlink_to(r"\\host\share\dir", target_is_directory=True)
        evil_hop.symlink_to(evil_unc)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    guard = PathGuard([root])
    probed: list[str] = []
    real_realpath = os.path.realpath
    real_resolve = Path.resolve
    real_stat = os.stat
    real_lstat = os.lstat
    real_open = os.open

    def spy_realpath(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> str:
        probed.append(f"realpath:{os.fspath(path)}")
        return real_realpath(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_resolve(self: Path, *args: object, **kwargs: object) -> Path:
        if r"\\host\share" in str(self) or self.name in {
            "evil_unc.vcf",
            "evil_dir",
            "hop.vcf",
        }:
            probed.append(f"resolve:{self}")
        return real_resolve(self, *args, **kwargs)  # type: ignore[arg-type]

    def spy_stat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else str(path)
        if r"\\host\share" in text:
            probed.append(f"stat:{text}")
        return real_stat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_lstat(
        path: os.PathLike[str] | str, *args: object, **kwargs: object
    ) -> os.stat_result:
        text = os.fspath(path)
        if r"\\host\share" in text:
            probed.append(f"lstat:{text}")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    def spy_open(path: os.PathLike[str] | str, *args: object, **kwargs: object) -> int:
        text = os.fspath(path)
        if r"\\host\share" in text:
            probed.append(f"open:{text}")
        return real_open(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os.path, "realpath", spy_realpath)
    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(os, "stat", spy_stat)
    monkeypatch.setattr(os, "lstat", spy_lstat)
    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(
        os, "supports_dir_fd", {*os.supports_dir_fd, spy_stat, spy_open}
    )

    scanned = scan_library(guard)
    assert [(p["name"], [f["name"] for f in p["files"]]) for p in scanned.people] == [
        ("Bob", ["good.vcf"])
    ]
    assert scanned.unassigned == []
    assert probed == []


def test_2654_scan_library_fails_closed_when_approved_root_is_replaced(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.server.library import scan_library
    from wgsextract_cli.server.operations import PathGuard

    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    (outside / "Alice").mkdir(parents=True)
    (outside / "Alice" / "secret.bam").write_bytes(b"secret")

    guard = PathGuard([root])
    root.rmdir()
    try:
        root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    scanned = scan_library(guard)
    assert scanned.people == []
    assert scanned.unassigned == []


def test_2654_scan_library_sniffs_linked_file_via_pinned_handle_not_pathname(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.folder_scope import supports_safe_dir_fd_links
    from wgsextract_cli.server import library as server_library
    from wgsextract_cli.server.operations import PathGuard

    if not supports_safe_dir_fd_links():
        pytest.skip("requires POSIX dir_fd handle-pinned sniffing")

    root = tmp_path / "root"
    blobs = root / ".blobs"
    bob = root / "Bob"
    blobs.mkdir(parents=True)
    bob.mkdir(parents=True)
    blob = blobs / "raw_payload"
    blob.write_text(
        "# 23andMe raw data\nrsid\tchromosome\tposition\tgenotype\nrs1\t1\t100\tAA\n",
        encoding="utf-8",
    )
    try:
        (bob / "linked_raw.txt").symlink_to(blob)
    except OSError:
        pytest.skip("Symlinks are unavailable")

    real_path_open = Path.open

    def forbid_pathname_read(self: Path, *args: object, **kwargs: object) -> Any:
        if self in {blob, bob / "linked_raw.txt"}:
            raise AssertionError(f"scanner reopened {self} by pathname")
        return real_path_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", forbid_pathname_read)
    scanned = server_library.scan_library(PathGuard([root]))
    assert [
        (p["name"], [(f["name"], f["kind"]) for f in p["files"]])
        for p in scanned.people
    ] == [("Bob", [("linked_raw.txt", "RAW")])]
