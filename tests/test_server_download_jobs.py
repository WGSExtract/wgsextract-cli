"""Dedicated transfer slots (#2002), with real HTTP workers and public test data."""

import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from tests.consent_downloads import assert_reviewed_download
from tests.consent_worker import read_worker_access, recorded_worker
from tests.http_server import RangeServer, serving
from tests.server_helpers import Client, _serve
from tests.smoke_utils import get_cli_command
from tests.test_ref_commands import _genome, needs_library_tools
from wgsextract_cli.api._specs._examples_catalog import COLLECTION_DIR, EXAMPLES_BY_ID
from wgsextract_cli.commands.ref import library_commands
from wgsextract_cli.core import mini_genome, ybrowse_grch37
from wgsextract_cli.core.config import get_config_path, reload_settings
from wgsextract_cli.core.ref_library.remote_sizes import CACHE_FILE
from wgsextract_cli.server import library_browse, library_lineage
from wgsextract_cli.server.job_record import Job, save_record


def _worker(catalog: list[dict[str, str]]) -> list[str]:
    # Replace the public network catalogue in the subprocess, not the downloader.
    return [
        sys.executable,
        "-c",
        "from wgsextract_cli.commands.ref import library_commands;"
        f"library_commands.get_available_genomes = lambda: {catalog!r};"
        "from wgsextract_cli.server.worker import main;"
        "raise SystemExit(main())",
    ]


def test_2009_pgs_retry_discloses_catalog_data_without_reusing_approval(tmp_path):
    source = tmp_path / "sample.vcf"
    source.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    original = Job(
        id="interrupted-pgs",
        op="health/pgs",
        kind="job",
        status="interrupted",
        params={
            "input": str(source),
            "outdir": str(tmp_path),
            "build": "GRCh37",
            "trait": "height",
            "network": "full",
            "download": True,
            "allow_large_download": True,
        },
    )
    save_record(saved, original.record())
    # Keep the subprocess boundary but never contact the real PGS Catalog.
    worker = [
        sys.executable,
        "-c",
        'import sys; sys.stdin.readline(); print(\'{"event":"result","result":{"status":"ok"}}\')',
    ]
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        path = f"/jobs/{original.id}/rerun"
        assert client.request("GET", path) == (200, {"kind": "offline"})
        status, review = client.request("GET", f"{path}?download=1")
        assert status == 200 and review["kind"] == "public-download"
        assert set(review["origins"]) == {
            "https://www.pgscatalog.org",
            "https://ftp.ebi.ac.uk",
        }
        assert set(review["files"]) == {"PGS000297.json", "PGS000297_GRCh37.txt.gz"}
        assert not (tmp_path / "pgs_catalog").exists()
        assert client.request("POST", f"{path}?download=1")[0] == 400
        assert (
            client.request("POST", f"{path}?download=1&network=full&plan={'a' * 64}")[0]
            == 409
        )

        status, offline = client.request("POST", f"{path}?full=1")
        assert status == 202
        assert (
            offline["params"]["network"],
            offline["params"]["download"],
            offline["params"]["allow_large_download"],
        ) == (
            "off",
            False,
            False,
        )
        status, approved = client.request(
            "POST", f"{path}?download=1&network=full&plan={review['plan']}&full=1"
        )
        assert status == 202 and approved["rerun_of"] == original.id
        assert approved["params"]["trait"] == "height" and approved["params"][
            "input"
        ] == str(source)
        assert (
            approved["params"]["download"] and approved["params"]["network"] == "full"
        )
        assert not approved["params"]["allow_large_download"]
        _, finished = client.request("GET", f"/jobs/{approved['id']}?wait=10")
        assert finished["status"] == "succeeded"
        rows = client.request(
            "GET", "/jobs?detail=1", headers={"X-WGSE-Job-Inputs": "1"}
        )[1]["jobs"]
        found = {row["id"]: row for row in rows}
        assert found[original.id]["review_download"]
        assert (
            found[original.id]["analysis_key"] == found[approved["id"]]["analysis_key"]
        )


def test_reviewed_pgs_retry_keeps_the_saved_fallback_destination(tmp_path, monkeypatch):
    from wgsextract_cli.core import users_workspace
    from wgsextract_cli.core.output_location import fallback_output_directory

    workspace = tmp_path / "workspace"
    monkeypatch.setattr(users_workspace, "users_workspace", lambda: workspace)
    lab = tmp_path / "lab"
    lab.mkdir()
    source = lab / "sample.vcf"
    source.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    destination = fallback_output_directory(source, workspace / "output")
    original = Job(
        id="failed-pgs",
        op="health/pgs",
        kind="job",
        status="failed",
        params={
            "input": str(source),
            "outdir": str(destination),
            "build": "GRCh37",
            "trait": "height",
        },
        output_fallback={
            "reason": "not_writable",
            "lab_folder": str(lab),
            "destination": str(destination),
        },
    )
    saved = tmp_path / "state" / "jobs"
    saved.mkdir(parents=True)
    save_record(saved, original.record())
    # The real worker rechecks the digest; only the scientific operation after
    # that check is stubbed so no test traffic reaches the public catalogue.
    worker = recorded_worker(
        tmp_path / "traffic.json",
        """
from dataclasses import replace
from wgsextract_cli.server import operations
from wgsextract_cli.core.results import CommandResult
find = operations.find
operations.find = lambda name: replace(find(name), run=lambda *args, **kwargs: CommandResult("health pgs"))
""",
    )
    with _serve(tmp_path, [lab], desktop_session=True, worker_command=worker) as client:
        path = f"/jobs/{original.id}/rerun"
        status, review = client.request("GET", f"{path}?download=1")
        assert status == 200 and review["folders"] == [str(destination / "pgs_catalog")]
        status, approved = client.request(
            "POST", f"{path}?download=1&network=full&plan={review['plan']}"
        )
        assert status == 202, approved
        _, done = client.request("GET", f"/jobs/{approved['id']}?wait=10&full=1")
        assert done["status"] == "succeeded", done
        assert done["params"]["outdir"] == str(destination)
    assert read_worker_access(tmp_path / "traffic.json").fetched_urls == set()


def _pause(
    server: RangeServer, name: str, prefix: int = 512 * 1024
) -> tuple[threading.Event, threading.Event]:
    started, release = threading.Event(), threading.Event()
    server.body_pauses[name] = (prefix, started, release)
    return started, release


@pytest.fixture(scope="module")
def reference_archive() -> bytes:
    rng = random.Random(2002)
    records = "".join(rng.choices("ACGT", k=4_000_000))
    fasta = ">chr1\n" + "".join(
        records[i : i + 80] + "\n" for i in range(0, len(records), 80)
    )
    return gzip.compress(fasta.encode())


@needs_library_tools
def test_2002_running_transfers_do_not_fill_analysis_slots(tmp_path, reference_archive):
    with serving() as source:
        catalog = [
            _genome(source, key, data=reference_archive)
            for key in ("first", "second", "third")
        ]
        for entry in catalog:
            entry.pop("md5")
        source.body_pause_timeout = 25
        first_started, first_release = _pause(source, catalog[0]["description"])
        second_started, second_release = _pause(source, catalog[1]["description"])
        library, other, separate = [
            tmp_path / name for name in ("library", "other", "separate")
        ]
        for root in (library, other, separate):
            (root / "genomes").mkdir(parents=True)
        local = library / "genomes" / "local.fa"
        local.write_text(">chr1\nACNNGT\n", encoding="utf-8")
        # A configured FASTA in another library takes precedence over the library setting.
        with get_config_path().open("a", encoding="utf-8") as settings:
            settings.write(
                f'\nreference_library = "{other.as_posix()}"\n'
                f'reference_fasta = "{local.as_posix()}"\n'
                f'output_directory = "{(separate / "analysis").as_posix()}"\n'
            )
        reload_settings()
        with _serve(
            tmp_path,
            [tmp_path],
            max_downloads=2,
            worker_command=_worker(catalog),
            allow_destructive=True,
        ) as client:

            def submit(key, destination=None):
                params = {"install": key}
                if destination:
                    params["ref"] = str(destination)
                status, job = client.request(
                    "POST",
                    "/ops/ref/library",
                    params,
                )
                assert status == 202
                assert job["lane"] == "download"
                return job

            try:
                first = submit("first")
                second = submit("second", other)
                assert first_started.wait(10) and second_started.wait(10)

                same = submit("third", library)
                queued = submit("third", separate)
                assert same["status"] == queued["status"] == "queued"

                status, delete = client.request(
                    "POST", "/ops/ref/library-delete", {"genome": "first"}
                )
                assert (status, delete["error"]["code"]) == (409, "in_use")

                _, shared = client.request(
                    "POST",
                    "/ops/ref/count-ns",
                    {"ref": str(local), "outdir": str(local.parent)},
                )
                assert shared["status"] == "queued" and "lane" not in shared
                _, nested = client.request(
                    "POST",
                    "/ops/ref/count-ns",
                    {
                        "ref": str(local),
                        "outdir": str(library / "downloads" / "analysis"),
                    },
                )
                assert nested["status"] == "queued" and "lane" not in nested
                _, analysis = client.request(
                    "POST",
                    "/ops/ref/count-ns?wait=10",
                    {"ref": str(local), "outdir": str(separate / "analysis")},
                )
                assert analysis["status"] == "succeeded"

                assert client.request("DELETE", f"/jobs/{second['id']}")[0] in (
                    200,
                    202,
                )
                for detail in ("", "?detail=1"):
                    response = client.request("GET", f"/jobs{detail}")[1]
                    assert {
                        row["id"]
                        for row in response["jobs"]
                        if row.get("lane") == "download"
                    } == {first["id"], second["id"], same["id"], queued["id"]}
                _, done = client.request("GET", f"/jobs/{queued['id']}?wait=10")
                assert done["status"] == "succeeded"
                assert (
                    client.request("DELETE", f"/jobs/{same['id']}")[1]["status"]
                    == "cancelled"
                )
                assert source.get_paths.count(catalog[2]["description"]) == 1
                assert (
                    client.request("GET", f"/jobs/{first['id']}")[1]["status"]
                    == "running"
                )
            finally:
                first_release.set()
                second_release.set()


@needs_library_tools
def test_2002_cancelling_one_transfer_keeps_concurrent_progress_separate(
    tmp_path: Path, reference_archive: bytes
) -> None:
    fasta = gzip.decompress(reference_archive)
    archives = {
        "stop": gzip.compress(fasta[:3_000_000].rsplit(b"\n", 1)[0] + b"\n"),
        "keep": reference_archive,
    }
    with serving(None) as source:
        catalog: list[dict[str, str]] = [
            _genome(source, key, data=data)  # type: ignore[no-untyped-call]
            for key, data in archives.items()
        ]
        for entry in catalog:
            entry.pop("md5")
        source.etags = True
        source.body_chunk_delay = 0.15
        source.body_pause_timeout = 60
        keep_prefix = 640 * 1024
        stopped, stop_release = _pause(source, catalog[0]["description"])
        kept, keep_release = _pause(source, catalog[1]["description"], keep_prefix)
        source.resume_body_paths.add(catalog[1]["description"])

        with _serve(
            tmp_path,
            [tmp_path],
            max_downloads=2,
            worker_command=_worker(catalog),
            allow_large_download=True,
        ) as client:
            ids: dict[str, str] = {}
            try:
                for entry in catalog:
                    key = entry["code"]
                    library = tmp_path / key
                    library.mkdir()
                    status, job = client.request(
                        "POST",
                        "/ops/ref/library",
                        {"install": key, "ref": str(library), "network": "low"},
                    )
                    assert status == 202 and job["lane"] == "download"
                    ids[key] = job["id"]
                assert stopped.wait(15) and kept.wait(15)

                observed = {}
                for key, job_id in ids.items():
                    deadline = time.monotonic() + 5
                    while True:
                        _, state = client.request("GET", f"/jobs/{job_id}")
                        assert state["status"] == "running"
                        progress = state.get("progress", {})
                        if progress.get("bytes_done", 0) > 0:
                            break
                        assert time.monotonic() < deadline, state
                        time.sleep(0.02)
                    assert progress["step"] == f"download:{key}.fa.gz"
                    assert progress["bytes_total"] == len(archives[key])
                    assert 0 < progress["bytes_done"] < progress["bytes_total"]
                    observed[key] = progress["bytes_done"]

                stop_job = f"/jobs/{ids['stop']}"
                keep_job = f"/jobs/{ids['keep']}"
                assert client.request("DELETE", stop_job)[0] in (200, 202)
                assert client.request("GET", f"{stop_job}?wait=10")[1]["status"] == (
                    "cancelled"
                )
                assert client.request("GET", keep_job)[1]["status"] == "running"

                keep_release.set()
                assert client.request("GET", f"{keep_job}?wait=15")[1]["status"] == (
                    "succeeded"
                )
            finally:
                stop_release.set()
                keep_release.set()

            for key, job_id in ids.items():
                events = client.events(job_id)
                transfers = [
                    event for event in events if event.get("stage") == "download"
                ]
                assert {event["step"] for event in transfers} == {
                    f"download:{key}.fa.gz"
                }
                total = len(archives[key])
                assert {event["bytes_total"] for event in transfers} == {total}
                counts = [event["bytes_done"] for event in transfers]
                assert counts == sorted(counts)
                assert 0 <= counts[0] and counts[-1] <= total
                assert observed[key] in counts
                assert [event["fraction"] for event in transfers] == pytest.approx(
                    [count / total for count in counts]
                )
                installed = tmp_path / key / "genomes" / f"{key}.fa.gz"
                partial = installed.with_suffix(".gz.partial")
                if key == "stop":
                    assert events[-1]["status"] == "cancelled"
                    assert not installed.exists()
                    retained = partial.read_bytes()
                    assert counts[-1] <= len(retained) < total
                    assert retained == archives[key][: len(retained)]
                else:
                    assert events[-1]["status"] == "succeeded"
                    assert any(keep_prefix < count < total for count in counts)
                    assert counts[-1] == total
                    assert not partial.exists()
                    assert gzip.decompress(installed.read_bytes()) == fasta


@pytest.mark.parametrize("library", ["implicit", "configured", "external"])
def test_2060_fresh_workspace_can_review_an_example_before_mygenomes_exists(
    tmp_path: Path, library: str
) -> None:
    config = get_config_path()
    destination = (
        config.parent / "mygenomes"
        if library == "implicit"
        else (tmp_path if library == "external" else config.parent) / "samples"
    )
    if library != "implicit":
        with config.open("a", encoding="utf-8") as stream:
            stream.write(f"\nmygenomes_library = {json.dumps(str(destination))}\n")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    assert not destination.exists()
    with subprocess.Popen(
        [
            *get_cli_command(),
            "--config",
            str(config),
            "serve",
            "--allow",
            str(allowed),
            "--port",
            "0",
            "--ready-json",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    ) as proc:
        try:
            assert proc.stdout is not None
            ready = json.loads(proc.stdout.readline())
            request = Client(ready["url"].removesuffix("/v1"))
            status, plan = request.request(
                "POST",
                "/downloads",
                {"kind": "example", "id": "phase3-chrmt-vcf"},
                token=ready["token"],
            )
            if library == "external":
                assert (status, plan["error"]["code"]) == (403, "path_not_allowed")
            else:
                assert status == 200, plan
                assert plan["folders"] == [
                    str(destination / "test-1000genomes" / "phase3-chrmt-vcf")
                ]
            assert not destination.exists()
        finally:
            proc.terminate()
            proc.wait(timeout=15)


@pytest.mark.parametrize(
    ("scheme", "host", "github"),
    [
        ("https", "github.com:443", True),
        ("https", "github.com.example.org", False),
        ("http", "github.com", False),
        ("https", "github.com:8443", False),
    ],
)
def test_2009_download_review_only_adds_release_origins_for_exact_https_github(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
    host: str,
    github: bool,
) -> None:
    monkeypatch.setattr(
        mini_genome, "URL", f"{scheme}://{host}/repo/releases/fixture.zip"
    )
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f'\nmygenomes_library = "{(tmp_path / "datasets").as_posix()}"\n')
    reload_settings()
    with _serve(tmp_path, [tmp_path]) as client:
        status, plan = client.request(
            "POST", "/downloads", {"kind": "resource", "id": "test-genome"}
        )
        assert status == 200, plan
        expected = {(scheme, host)}
        if github:
            expected.update(
                {
                    ("https", "api.github.com"),
                    ("https", "release-assets.githubusercontent.com"),
                }
            )
        assert {
            (url.scheme, url.netloc) for url in map(urlsplit, plan["origins"])
        } == expected


def test_reference_resource_and_tag_download_reviews_stay_offline(tmp_path):
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f'\nmygenomes_library = "{(tmp_path / "datasets").as_posix()}"\n')
    reload_settings()
    with _serve(tmp_path, [tmp_path]) as client:
        test_genome = {"kind": "resource", "id": "test-genome"}
        status, plan = client.request("POST", "/downloads", test_genome)
        assert status == 200, plan
        assert plan["download_bytes"] == 84_000_000
        assert ("https", "github.com") in {
            (url.scheme, url.netloc) for url in map(urlsplit, plan["origins"])
        }
        assert any(name.endswith("hg19-mini.zip") for name in plan["files"])

        request = {"kind": "example-tag", "id": "pacbio"}
        status, plan = client.request("POST", "/downloads", request)
        assert status == 200 and len(plan["folders"]) > 1
        assert plan["download_bytes"] > 1_000_000_000
        switched = {**request, "options": {"force": True}}
        status, replacement = client.request("POST", "/downloads", switched)
        assert status == 200 and replacement["plan"] != plan["plan"]
        status, error = client.request(
            "POST",
            "/downloads",
            {
                **switched,
                "plan": plan["plan"],
                "network": "full",
                "allow_large_download": True,
            },
            headers={"X-WGSE-Job-ID": str(uuid4())},
        )
        assert (status, error["error"]["code"]) == (409, "download_plan_changed")
        status, error = client.request(
            "POST",
            "/downloads",
            {**test_genome, "options": {"target_root": str(tmp_path)}},
        )
        assert (status, error["error"]["code"]) == (400, "usage")
        assert not client.request("GET", "/jobs")[1]["jobs"]


@needs_library_tools
def test_1993_first_download_is_reviewed_offline_and_cannot_change_selection(
    tmp_path, reference_archive, monkeypatch
):
    input_library = tmp_path / "input-library" / "genomes"
    input_library.mkdir(parents=True)
    fasta = input_library / "input.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    genomes = tmp_path / "configured-genomes"
    with serving() as source:
        catalog = [
            _genome(source, key, data=reference_archive) for key in ("first", "second")
        ]
        for entry in catalog:
            entry.pop("md5")
        monkeypatch.setattr(library_commands, "get_available_genomes", lambda: catalog)
        with get_config_path().open("a", encoding="utf-8") as settings:
            settings.write(
                f'\nreference_library = "{tmp_path.as_posix()}"\n'
                f'reference_genome_library = "{genomes.as_posix()}"\n'
                f'reference_fasta = "{fasta.as_posix()}"\n'
            )
        reload_settings()
        trace = tmp_path / "consent-access.json"
        first_url = source.url_for("first/first.fa.gz")
        worker = recorded_worker(
            trace,
            "from wgsextract_cli.commands.ref import library_commands\n"
            f"library_commands.get_available_genomes = lambda: {catalog!r}",
            online_only=[fasta],
        )
        with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
            selector = {"kind": "reference", "id": "first"}
            status, plan = client.request("POST", "/downloads", selector)
            assert status == 200
            url = urlsplit(source.url)
            assert plan["origins"] == [f"{url.scheme}://{url.netloc}"]
            assert plan["folders"] == [str(genomes)]
            assert plan["files"] == ["first.fa.gz"]
            assert plan["download_bytes"] is None
            # A same-origin URL change must invalidate approval even when
            # everything displayed in the review is unchanged.
            with monkeypatch.context() as changed_url:
                changed_url.setitem(
                    catalog[0], "url", source.url_for("alternate/first.fa.gz")
                )
                status, changed_plan = client.request("POST", "/downloads", selector)
            assert status == 200 and changed_plan["plan"] != plan["plan"]
            assert {**changed_plan, "plan": plan["plan"]} == plan
            request = {
                "op": "ref/library",
                "params": {"install": "first", "ref": str(tmp_path)},
            }
            status, estimate = client.request("POST", "/estimate", request)
            assert status == 200 and estimate["download_bytes"] is None
            assert "download_bytes" in estimate["unknown"]
            assert not client.request("GET", "/jobs")[1]["jobs"]
            (tmp_path / CACHE_FILE).write_text(
                json.dumps(
                    {
                        catalog[0]["url"]: {
                            "bytes": len(reference_archive),
                            "fetched_at": time.time(),
                        }
                    }
                ),
                encoding="utf-8",
            )
            status, plan = client.request("POST", "/downloads", selector)
            assert status == 200 and plan["download_bytes"] == len(reference_archive)
            status, estimate = client.request("POST", "/estimate", request)
            assert (
                status == 200 and estimate["download_bytes"] == plan["download_bytes"]
            )
            assert source.requests == [] and not genomes.exists()
            headers = {"X-WGSE-Job-ID": str(uuid4())}
            launch = {
                **selector,
                "plan": plan["plan"],
                "network": "low",
                "allow_large_download": True,
            }
            for override, expected in (
                ({"url": catalog[0]["url"]}, (400, "usage")),
                ({"network": "off"}, (400, "usage")),
                ({"allow_large_download": False}, (403, "download_network_blocked")),
                ({"id": "second"}, (409, "download_plan_changed")),
            ):
                status, error = client.request(
                    "POST", "/downloads", {**launch, **override}, headers=headers
                )
                assert (status, error["error"]["code"]) == expected
            assert not source.requests

            status, job = client.request("POST", "/downloads", launch, headers=headers)
            assert (status, job["id"], job["lane"]) == (
                202,
                headers["X-WGSE-Job-ID"],
                "download",
            )
            status, duplicate = client.request(
                "POST", "/downloads", launch, headers=headers
            )
            assert (status, duplicate["error"]["code"]) == (409, "job_id_in_use")
            _, done = client.request("GET", f"/jobs/{job['id']}?wait=25")
            assert done["status"] == "succeeded", done
            assert_reviewed_download(
                trace, origins=plan["origins"], fixture_urls=[first_url]
            )
            assert (genomes / "first.fa.gz.fai").is_file()
            assert not (genomes / "second.fa.gz").exists()
            assert not (input_library / "first.fa.gz").exists()


@needs_library_tools
def test_2060_download_uses_config_edits_without_restarting_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = get_config_path()
    initial = config.read_text(encoding="utf-8")
    old, current, genomes = (
        tmp_path / "old-library",
        tmp_path / "new-library",
        tmp_path / "new-genomes",
    )
    old.mkdir()
    current.mkdir()

    def configure(library: Path, genome_directory: Path) -> None:
        config.write_text(
            initial
            + f'\nreference_library = "{library.as_posix()}"\n'
            + f'reference_genome_library = "{genome_directory.as_posix()}"\n',
            encoding="utf-8",
        )

    configure(old, old / "genomes")
    reload_settings()
    with serving() as source:
        catalog = [_genome(source, "tiny")]
        monkeypatch.setattr(library_commands, "get_available_genomes", lambda: catalog)
        with _serve(tmp_path, [tmp_path], worker_command=_worker(catalog)) as client:
            selector = {"kind": "reference", "id": "tiny"}
            status, old_plan = client.request("POST", "/downloads", selector)
            assert status == 200 and old_plan["folders"] == [str(old / "genomes")]

            configure(current, genomes)
            status, inventory = client.request(
                "POST",
                "/ops/ref/status?wait=25",
                {"inventory_only": True, "network": "off"},
            )
            assert status == 200 and inventory["status"] == "succeeded", inventory
            details = inventory["result"]["details"]
            assert details["referenceLibrary"]["path"] == str(current)
            assert details["referenceGenomeLibrary"]["path"] == str(genomes)

            headers = {"X-WGSE-Job-ID": str(uuid4())}
            launch = {**selector, "network": "full", "allow_large_download": False}
            status, error = client.request(
                "POST",
                "/downloads",
                {**launch, "plan": old_plan["plan"]},
                headers=headers,
            )
            assert (status, error["error"]["code"]) == (409, "download_plan_changed")
            status, plan = client.request("POST", "/downloads", selector)
            assert status == 200 and plan["folders"] == [str(genomes)]
            assert not source.requests

            status, job = client.request(
                "POST", "/downloads", {**launch, "plan": plan["plan"]}, headers=headers
            )
            assert status == 202, job
            _, done = client.request("GET", f"/jobs/{job['id']}?wait=25")
            assert done["status"] == "succeeded", done
            assert (genomes / "tiny.fa.gz.fai").is_file()
            assert not (old / "genomes").exists()


@needs_library_tools
@pytest.mark.parametrize(
    ("selector", "use_fasta"),
    [("tiny", False), ("1", True)],
    ids=["code-and-new-library", "index-and-fasta"],
)
def test_2002_stopped_download_requires_new_consent_and_resumes_partial(
    tmp_path, reference_archive, monkeypatch, selector, use_fasta
):
    library = tmp_path if use_fasta else tmp_path / "new" / "library"
    ref = library
    if use_fasta:
        ref = library / "genomes" / "local.fa"
        ref.parent.mkdir()
        ref.write_text(">local\nACGT\n", encoding="utf-8")
    else:
        assert not library.exists()
    with serving() as source, serving() as mirror:
        entry = _genome(source, "tiny", data=reference_archive)
        catalog = [entry, _genome(mirror, "tiny", data=reference_archive)]
        for genome in catalog:
            genome.pop("md5")
        monkeypatch.setattr(library_commands, "get_available_genomes", lambda: catalog)
        source.etags = True
        path = entry["description"]
        started, release = _pause(source, path)
        with _serve(
            tmp_path,
            [library],
            worker_command=_worker(catalog),
            allow_large_download=True,
        ) as client:
            body = {"install": selector, "ref": str(ref), "network": "low"}
            try:
                _, job = client.request("POST", "/ops/ref/library", body)
                job_path = f"/jobs/{job['id']}"
                assert started.wait(10)

                def no_ref_probe(check):
                    def probe(path, *args, **kwargs):
                        if path == ref:
                            raise AssertionError(
                                "Listing probed the running reference job's path"
                            )
                        return check(path, *args, **kwargs)

                    return probe

                with monkeypatch.context() as fs:
                    fs.setattr(Path, "is_file", no_ref_probe(Path.is_file))
                    fs.setattr(Path, "stat", no_ref_probe(Path.stat))
                    status, snapshot = client.request("GET", "/jobs?detail=1")
                    assert status == 200
                    (running,) = snapshot["jobs"]
                    assert running["id"] == job["id"] and running["status"] == "running"
                    assert running["reference_download"] == {
                        "code": "tiny",
                        "library": str(library),
                    }

                partial = library / "genomes" / "tiny.fa.gz.partial"
                deadline = time.monotonic() + 5
                while (
                    not partial.exists() or not partial.stat().st_size
                ) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert 0 < partial.stat().st_size < len(reference_archive)
                assert client.request("DELETE", job_path)[0] in (200, 202)
                assert (
                    client.request("GET", f"{job_path}?wait=10")[1]["status"]
                    == "cancelled"
                )
                kept = partial.stat().st_size
                assert 0 < kept < len(reference_archive)
            finally:
                release.set()
            del source.body_pauses[path]

            _, snapshot = client.request("GET", "/jobs?detail=1")
            stopped = next(row for row in snapshot["jobs"] if row["id"] == job["id"])
            assert stopped["reference_download"] == {
                "code": "tiny",
                "library": str(library),
            }

            before = list(source.requests)
            for query in ("", "?resume=1", "?resume=1&download=1&offline=1"):
                status, refused = client.request("POST", f"{job_path}/rerun{query}")
                assert (status, refused["error"]["code"]) == (
                    403,
                    "download_confirmation_required",
                )

            resume = f"{job_path}/rerun?resume=1&download=1"
            _, unconfirmed = client.request("POST", resume)
            assert (
                client.request("GET", f"/jobs/{unconfirmed['id']}?wait=10")[1]["status"]
                == "failed"
            )
            assert source.requests == before

            status, plan = client.request("GET", f"{job_path}/rerun")
            assert status == 200 and plan["kind"] == "public-download"
            assert plan["files"] == ["tiny.fa.gz"]
            assert plan["folders"] == [str(partial.parent)]
            origins = {f"http://{urlsplit(source.url).netloc}"}
            if selector == "tiny":
                origins.add(f"http://{urlsplit(mirror.url).netloc}")
            assert set(plan["origins"]) == origins
            assert source.requests == before
            approved = (
                f"{resume}&network=low&plan={plan['plan']}&allow_large_download=1"
            )
            status, new_job = client.request("POST", approved)
            assert status == 202 and new_job["rerun_of"] == job["id"]
            _, completed = client.request(
                "GET", f"/jobs/{new_job['id']}?wait=20&full=1"
            )
            assert completed["status"] == "succeeded"
            assert completed["params"]["install"] == selector
            assert completed["params"]["ref"] == str(ref)
            assert (library / "genomes" / "tiny.fa.gz.fai").is_file()
            assert not partial.exists()
            assert f"bytes={kept}-" in source.gets()
            transfers = [
                event
                for event in client.events(new_job["id"])
                if event.get("step") == "download:tiny.fa.gz"
            ]
            assert transfers[0]["bytes_done"] == kept
            assert (
                transfers[-1]["bytes_done"]
                == transfers[-1]["bytes_total"]
                == len(reference_archive)
            )
            assert transfers[-1]["eta_s"] == 0


@pytest.mark.parametrize(
    "reason", ["readable", "permissions", "outside-roots", "not-a-directory"]
)
def test_2067_saved_reference_restores_only_available_metadata_without_breaking_jobs(
    tmp_path: Path, reason: str
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    parent = (
        tmp_path / "outside" if reason == "outside-roots" else allowed
    ) / "genomes"
    fasta = parent / "saved.fa"
    if reason == "not-a-directory":
        parent.write_text("not a directory\n", encoding="utf-8")
    else:
        parent.mkdir(parents=True)
        fasta.write_text(">local\nACGT\n", encoding="utf-8")
    saved = Job(
        id="saved-reference",
        op="ref/library",
        kind="job",
        status="interrupted",
        started="2026-01-01T00:00:00+00:00",
        params={"install": "hs38", "ref": str(fasta), "network": "low"},
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    save_record(records, saved.record())
    try:
        if reason == "permissions":
            parent.chmod(0)
            try:
                fasta.stat()
            except PermissionError:
                pass
            else:
                pytest.skip("chmod does not restrict this process")
        with _serve(tmp_path, [allowed]) as client:
            status, details = client.request("GET", "/jobs?detail=1")
            assert status == 200
            (job,) = details["jobs"]
            assert job["id"] == saved.id and job["status"] == "interrupted"
            if reason == "readable":
                assert job["reference_download"] == {
                    "code": "hs38",
                    "library": str(allowed),
                }
            else:
                assert "reference_download" not in job
            status, full = client.request("GET", f"/jobs/{saved.id}?full=1")
            assert status == 200 and full["params"]["ref"] == str(fasta)
    finally:
        if reason == "permissions":
            parent.chmod(0o700)


@pytest.mark.skipif(
    sys.platform != "linux", reason="simulates APFS case handling on Linux"
)
def test_2076_missing_reference_library_preserves_alias_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    canonical = tmp_path / "Sample"
    alias = tmp_path / "sAMpLe"
    canonical.mkdir()
    alias.mkdir()
    ref = alias / "new" / "library"
    canonical_info, alias_info = canonical.stat(), alias.stat()
    same_stat = os.path.samestat
    real_fcntl = fcntl.fcntl
    getpath = -1

    def case_insensitive_stat(left, right):
        return same_stat(left, right) or (
            same_stat(left, alias_info) and same_stat(right, canonical_info)
        )

    def apple_fcntl(fd, command, arg=0):
        if command == getpath:
            assert same_stat(os.fstat(fd), alias_info)
            return os.fsencode(canonical) + b"\0"
        return real_fcntl(fd, command, arg)

    # realpath keeps the entered spelling; APFS identifies the open directory as Sample.
    monkeypatch.setattr(os.path, "samestat", case_insensitive_stat)
    monkeypatch.setattr(fcntl, "F_GETPATH", getpath, raising=False)
    monkeypatch.setattr(fcntl, "fcntl", apple_fcntl)
    for module in (library_lineage, library_browse):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))

    saved = Job(
        id="alias-reference",
        op="ref/library",
        kind="job",
        status="interrupted",
        started="2026-01-01T00:00:00+00:00",
        params={"install": "hs38", "ref": str(ref), "network": "low"},
    )
    records = tmp_path / "state" / "jobs"
    records.mkdir(parents=True)
    save_record(records, saved.record())
    with _serve(tmp_path, [alias]) as client:
        status, details = client.request("GET", "/jobs?detail=1")
        assert status == 200
        (job,) = details["jobs"]
        assert job["reference_download"] == {"code": "hs38", "library": str(ref)}
    assert not ref.exists()


@needs_library_tools
def test_1992_download_approval_cannot_follow_a_changed_plan_or_unlisted_redirect(
    tmp_path, monkeypatch
):
    with serving(data=None) as source, serving() as other:
        entry = _genome(source, "tiny", data=None)
        monkeypatch.setattr(library_commands, "get_available_genomes", lambda: [entry])
        with _serve(tmp_path, [tmp_path], worker_command=_worker([entry])) as client:
            _, failed = client.request(
                "POST",
                "/ops/ref/library?wait=10",
                {"install": "tiny", "ref": str(tmp_path)},
            )
            assert failed["status"] == "failed"
            route = f"/jobs/{failed['id']}/rerun"
            status, plan = client.request("GET", route)
            assert status == 200
            approved = f"{route}?resume=1&download=1&network=full&plan={plan['plan']}"
            before = list(source.requests)
            original = entry["url"]
            entry["url"] = other.url_for("new-reference.fa.gz")
            status, error = client.request("POST", approved)
            assert (status, error["error"]["code"]) == (409, "download_plan_changed")
            assert source.requests == before and not other.requests

            entry["url"] = original
            source.redirects[entry["description"]] = other.url_for(
                "new-reference.fa.gz"
            )
            status, retry = client.request("POST", approved)
            assert status == 202
            _, done = client.request("GET", f"/jobs/{retry['id']}?wait=10")
            assert done["status"] == "failed"
            assert source.requests != before and not other.requests


@needs_library_tools
def test_1992_download_guard_refuses_a_destination_changed_before_worker_start(
    tmp_path, monkeypatch
):
    with serving(data=None) as source:
        entry = _genome(source, "tiny", data=None)
        monkeypatch.setattr(library_commands, "get_available_genomes", lambda: [entry])
        with _serve(tmp_path, [tmp_path], worker_command=_worker([entry])) as client:
            _, failed = client.request(
                "POST",
                "/ops/ref/library?wait=10",
                {"install": "tiny", "ref": str(tmp_path)},
            )
            assert failed["status"] == "failed"
            route = f"/jobs/{failed['id']}/rerun"
            status, plan = client.request("GET", route)
            assert status == 200 and plan["folders"] == [str(tmp_path / "genomes")]
            before = list(source.requests)
            other = tmp_path / "new-library"
            with get_config_path().open("a", encoding="utf-8") as settings:
                settings.write(f'\nreference_genome_library = "{other.as_posix()}"\n')
            approved = f"{route}?resume=1&download=1&network=full&plan={plan['plan']}"
            status, retry = client.request("POST", approved)
            assert status == 202
            _, done = client.request("GET", f"/jobs/{retry['id']}?wait=10")
            assert done["status"] == "failed"
            assert not other.exists() and source.requests == before


@needs_library_tools
def test_2002_offline_install_does_not_contact_public_source(tmp_path):
    with serving() as source:
        entry = _genome(source, "tiny")
        with _serve(tmp_path, [tmp_path], worker_command=_worker([entry])) as client:
            _, job = client.request(
                "POST",
                "/ops/ref/library?wait=10",
                {"install": "tiny", "ref": str(Path(tmp_path)), "network": "off"},
            )
            assert job["status"] == "failed"
            assert source.requests == []


def test_2002_ybrowse_uses_download_lane_only_for_remote_install(tmp_path):
    source = tmp_path / "snapshot.vcf"
    source.touch()
    chain = ybrowse_grch37.library_chain(tmp_path)
    chain.parent.mkdir()
    chain.write_bytes(b"synthetic chain placeholder")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[chain])
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        for options, lane in (
            ({}, "download"),
            ({"snapshot": str(source)}, None),
            ({"grch37": True}, None),
        ):
            status, job = client.request(
                "POST",
                "/ops/ref/ybrowse?wait=10",
                {"ref": str(tmp_path), "network": "off", **options},
            )
            assert status == 200
            assert job.get("lane") == lane
            read_worker_access(trace).assert_disclosed()
            trace.unlink()


def test_2002_failed_forced_download_is_not_replayed_as_a_non_forced_resume(tmp_path):
    example_id = "phase3-chrmt-vcf"
    dest = tmp_path / COLLECTION_DIR / example_id
    dest.mkdir(parents=True)
    cached = dest / Path(EXAMPLES_BY_ID[example_id].files[0].url_path).name
    cached.write_bytes(b"synthetic cached payload")
    trace = tmp_path / "consent-access.json"
    worker = recorded_worker(trace, online_only=[cached])
    with _serve(tmp_path, [tmp_path], worker_command=worker) as client:
        _, refused = client.request(
            "POST",
            "/ops/example-genome/download?wait=10",
            {
                "example_ids": [example_id],
                "target_root": str(tmp_path),
                "force": True,
                "network": "off",
            },
        )
        assert refused["status"] == "failed" and refused["lane"] == "download"
        read_worker_access(trace).assert_disclosed()
        assert cached.read_bytes() == b"synthetic cached payload"
        status, response = client.request(
            "POST",
            f"/jobs/{refused['id']}/rerun?resume=1&download=1",
        )
        assert (status, response["error"]["code"]) == (409, "resume_unavailable")


def test_1998_estimate_sizes_pinned_annotations_without_installing(tmp_path):
    library = tmp_path / "new-library"
    with _serve(tmp_path, [tmp_path], network="off") as client:
        status, estimate = client.request(
            "POST",
            "/estimate",
            {"op": "ref/clinvar", "params": {"ref": str(library)}},
        )
        assert status == 200
        assert estimate["download_bytes"] == 403_173_321
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not library.exists()


def test_2194_annotation_bootstrap_and_ancestry_download_reviews_stay_offline(
    tmp_path: Path,
) -> None:
    library = tmp_path / "reference"
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f'\nreference_library = "{library.as_posix()}"\n')
    reload_settings()
    cases = [
        ("bootstrap", {}, "https://github.com", True),
        ("ancestry", {}, "https://github.com", True),
        ("clinvar", {}, "https://ftp.ncbi.nlm.nih.gov", True),
        ("revel", {}, "https://www.openbioinformatics.org", True),
        ("gnomad", {"release": "2.1.1"}, "https://storage.googleapis.com", True),
        ("gnomad", {"release": "4.1"}, "https://storage.googleapis.com", True),
        ("cadd", {"build": "hg38"}, "https://krishna.gs.washington.edu", True),
        ("cadd", {"build": "hg19"}, "https://krishna.gs.washington.edu", True),
        ("gerp", {"build": "hg38"}, "https://ftp.ensembl.org", True),
        ("gerp", {"build": "hg19"}, "https://hgdownload.soe.ucsc.edu", True),
        ("phylop", {"build": "hg38"}, "https://hgdownload.soe.ucsc.edu", True),
        ("spliceai", {}, "https://ftp.ensembl.org", True),
        ("alphamissense", {}, "https://storage.googleapis.com", True),
        ("pharmgkb", {}, "https://api.clinpgx.org", False),
    ]
    with _serve(tmp_path, [tmp_path], network="off") as client:
        plans: dict[tuple[str, str], dict[str, object]] = {}
        for resource_id, options, expected_origin, sized in cases:
            body: dict[str, object] = {"kind": "resource", "id": resource_id}
            if options:
                body["options"] = options
            status, plan = client.request("POST", "/downloads", body)
            assert status == 200, (resource_id, options, plan)
            assert plan["kind"] == "public-download"
            assert expected_origin in plan["origins"], (resource_id, plan["origins"])
            assert plan["files"] and plan["folders"]
            if sized:
                assert isinstance(plan["download_bytes"], int)
                assert plan["download_bytes"] > 0
            else:
                assert plan["download_bytes"] is None
            plans[(resource_id, json.dumps(options, sort_keys=True))] = plan

        # Distinct build / release options yield distinct reviewed plans.
        gnomad_41_plan = plans[("gnomad", '{"release": "4.1"}')]
        assert (
            plans[("gnomad", '{"release": "2.1.1"}')]["plan"] != gnomad_41_plan["plan"]
        )
        assert str((library / "downloads").resolve()) in gnomad_41_plan["folders"]
        assert (
            plans[("cadd", '{"build": "hg38"}')]["plan"]
            != plans[("cadd", '{"build": "hg19"}')]["plan"]
        )
        assert (
            plans[("gerp", '{"build": "hg38"}')]["plan"]
            != plans[("gerp", '{"build": "hg19"}')]["plan"]
        )
        # Disallowed options are rejected without starting jobs.
        for bad in (
            {"kind": "resource", "id": "clinvar", "options": {"delete": True}},
            {"kind": "resource", "id": "gnomad", "options": {"release": "9.9"}},
            {"kind": "resource", "id": "bootstrap", "options": {"ref": str(tmp_path)}},
        ):
            status, error = client.request("POST", "/downloads", bad)
            assert (status, error["error"]["code"]) == (400, "usage")
        assert client.request("GET", "/jobs")[1]["jobs"] == []
        assert not library.exists()


def test_2194_gnomad_v4_refuses_symlinked_legacy_ref_outside_scope(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.gnomad_af import GNOMAD_AF_TABLE, build_gnomad_af
    from wgsextract_cli.core.utils import WGSExtractError

    allowed = tmp_path / "allowed"
    library = allowed / "reference"
    outside = tmp_path / "outside"
    library.mkdir(parents=True)
    outside.mkdir(parents=True)
    legacy_table = outside / GNOMAD_AF_TABLE
    legacy_table.write_bytes(b"pre-faf-placeholder")
    (library / "ref").symlink_to(outside, target_is_directory=True)
    with get_config_path().open("a", encoding="utf-8") as config:
        config.write(f'\nreference_library = "{library.as_posix()}"\n')
    reload_settings()

    with _serve(allowed, [allowed], network="full") as client:
        status, error = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "gnomad", "options": {"release": "4.1"}},
        )
        assert (status, error["error"]["code"]) == (403, "path_not_allowed")

        status, error = client.request(
            "POST",
            "/ops/ref/gnomad",
            {
                "ref": str(library),
                "release": "4.1",
                "download": True,
                "network": "full",
            },
        )
        assert (status, error["error"]["code"]) == (403, "path_not_allowed")
        assert client.request("GET", "/jobs")[1]["jobs"] == []

    with read_scope.limited_to_folders([allowed]):
        with pytest.raises(WGSExtractError, match="outside the allowed folders"):
            build_gnomad_af(str(library), download=True)

    # An in-scope legacy ref/ holding an existing table is disclosed in plan folders.
    (library / "ref").unlink()
    in_scope_ref = library / "ref"
    in_scope_ref.mkdir()
    (in_scope_ref / GNOMAD_AF_TABLE).write_bytes(b"pre-faf-placeholder")
    with _serve(allowed, [allowed], network="off") as client:
        status, plan = client.request(
            "POST",
            "/downloads",
            {"kind": "resource", "id": "gnomad", "options": {"release": "4.1"}},
        )
        assert status == 200, plan
        assert str(in_scope_ref.resolve()) in plan["folders"]

    # A symlinked per-contig .partial inside the parts folder pointing outside
    # allowed roots is refused at both /ops and /downloads admission and runtime.
    from wgsextract_cli.core.gnomad_af import gnomad_v4_parts_dir

    parts_dir = gnomad_v4_parts_dir(library)
    parts_dir.mkdir(parents=True, exist_ok=True)
    secret = outside / "secret.txt"
    secret.write_bytes(b"untouched")
    (parts_dir / "chr1.tsv.gz.partial").symlink_to(secret)
    with _serve(allowed, [allowed], network="full") as client:
        for path, body in (
            (
                "/downloads",
                {"kind": "resource", "id": "gnomad", "options": {"release": "4.1"}},
            ),
            (
                "/ops/ref/gnomad",
                {
                    "ref": str(library),
                    "release": "4.1",
                    "download": True,
                    "network": "full",
                },
            ),
        ):
            status, error = client.request("POST", path, body)
            assert (status, error["error"]["code"]) == (403, "path_not_allowed")
    with read_scope.limited_to_folders([allowed]):
        with pytest.raises(
            WGSExtractError, match="symbolic link|outside the allowed folders"
        ):
            build_gnomad_af(str(library), download=True)
    assert secret.read_bytes() == b"untouched"
