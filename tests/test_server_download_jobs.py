"""Dedicated transfer slots (#2002), with real HTTP workers and public test data."""

import gzip
import random
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.http_server import RangeServer, serving
from tests.server_helpers import _serve
from tests.test_ref_commands import _genome, needs_library_tools
from wgsextract_cli.core.config import get_config_path, reload_settings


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


def _pause(server: RangeServer, name: str) -> tuple[threading.Event, threading.Event]:
    started, release = threading.Event(), threading.Event()
    server.body_pauses[name] = (512 * 1024, started, release)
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

                _, delete = client.request(
                    "POST", "/ops/ref/library-delete", {"genome": "first"}
                )
                assert delete["status"] == "queued"
                assert (
                    client.request("DELETE", f"/jobs/{delete['id']}")[1]["status"]
                    == "cancelled"
                )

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
def test_2002_stopped_download_requires_new_consent_and_resumes_partial(
    tmp_path, reference_archive
):
    with serving() as source:
        entry = _genome(source, "tiny", data=reference_archive)
        entry.pop("md5")
        source.etags = True
        path = entry["description"]
        started, release = _pause(source, path)
        with _serve(
            tmp_path,
            [tmp_path],
            worker_command=_worker([entry]),
            allow_large_download=True,
        ) as client:
            body = {"install": "tiny", "ref": str(tmp_path), "network": "low"}
            try:
                _, job = client.request("POST", "/ops/ref/library", body)
                job_path = f"/jobs/{job['id']}"
                assert started.wait(10)
                partial = tmp_path / "genomes" / "tiny.fa.gz.partial"
                deadline = time.monotonic() + 5
                while (
                    not partial.exists() or not partial.stat().st_size
                ) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert partial.stat().st_size > 0
                assert client.request("DELETE", job_path)[0] in (200, 202)
                assert (
                    client.request("GET", f"{job_path}?wait=10")[1]["status"]
                    == "cancelled"
                )
                assert 0 < (kept := partial.stat().st_size) < len(reference_archive)
            finally:
                release.set()
            del source.body_pauses[path]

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

            status, new_job = client.request("POST", f"{resume}&allow_large_download=1")
            assert status == 202 and new_job["rerun_of"] == job["id"]
            _, completed = client.request("GET", f"/jobs/{new_job['id']}?wait=20")
            assert completed["status"] == "succeeded"
            assert (tmp_path / "genomes" / "tiny.fa.gz.fai").is_file()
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
    with _serve(tmp_path, [tmp_path]) as client:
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


def test_2002_failed_forced_download_is_not_replayed_as_a_non_forced_resume(tmp_path):
    with _serve(tmp_path, [tmp_path]) as client:
        _, refused = client.request(
            "POST",
            "/ops/example-genome/download?wait=10",
            {"target_root": str(tmp_path), "force": True, "network": "off"},
        )
        assert refused["status"] == "failed" and refused["lane"] == "download"
        status, response = client.request(
            "POST",
            f"/jobs/{refused['id']}/rerun?resume=1&download=1",
        )
        assert (status, response["error"]["code"]) == (409, "resume_unavailable")
