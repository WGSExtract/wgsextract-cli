"""Focused server jobs regressions."""

import json
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from tests.htslib_helpers import needs_htslib, vcf_calls
from tests.server_data import fake_data as fake_data
from tests.server_data import slow_coverage as slow_coverage
from tests.server_fast_runtime import hold_worker_command, install_fast_server_workers
from tests.server_helpers import FAKE_DIR, _serve
from tests.server_helpers import client as client
from tests.server_helpers import work as work
from tests.test_server_contracts import validate
from tests.test_server_library import _inventory
from tests.test_vep_run import _vcf, ensembl_test_cache
from tests.test_vep_run import fake_vep as fake_vep
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.core import results
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.workspace_activity import desktop_data_dir
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import (
    PathGuard,
    RequestError,
    find,
    params_from_json,
)

pytestmark = pytest.mark.shared_fake_data

CLI_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    install_tool_version_cache(monkeypatch)
    yield


VALIDATOR = Draft202012Validator(results.load_schema())
JOB_VALIDATOR = Draft202012Validator(
    {
        **json.loads(
            (
                CLI_ROOT
                / "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json"
            ).read_text(encoding="utf-8")
        ),
        "$ref": "#/$defs/Job",
    }
)


def test_1992_library_associates_live_realign_only_with_its_unchanged_input(
    tmp_path: Path, work: Path
) -> None:
    source = work / "source.bam"
    source.write_bytes(b"fixture")
    (work / "existing.cram").touch()
    worker = hold_worker_command()
    with _serve(tmp_path, [work], worker_command=worker) as http:
        status, job = http.request(
            "POST", "/ops/reads/realign", {"input": str(source), "outdir": str(work)}
        )
        assert status == 202
        assert job["status"] == "running"
        status, later = http.request(
            "POST", "/ops/reads/realign", {"input": str(source), "outdir": str(work)}
        )
        assert status == 202 and later["status"] == "queued"
        local = _inventory(http, including_unlisted=True)
        validate(local, "Library")
        files = {f["name"]: f for p in local["people"] for f in p["files"]}
        assert files["source.bam"]["active_job"] == job["id"]
        assert "active_job" not in files["existing.cram"]
        assert all(
            "active_job" not in f
            for p in _inventory(http)["people"]
            for f in p["files"]
        )

        source.write_bytes(b"new input")
        local = _inventory(http, including_unlisted=True)
        assert all("active_job" not in f for p in local["people"] for f in p["files"])
        assert (
            http.request("DELETE", f"/jobs/{later['id']}")[1]["status"] == "cancelled"
        )
        assert http.request("DELETE", f"/jobs/{job['id']}")[0] == 202


def test_1209_cancel_wins_when_worker_exits_before_cancel_thread(tmp_path, monkeypatch):
    workers = []
    spawn = subprocess.Popen

    def capture_worker(*args, **kwargs):
        worker = spawn(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(subprocess, "Popen", capture_worker)
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline(); "
            'print(\'{"event":"progress","stage":"ready"}\', flush=True); '
            "sys.stdin.readline()",
        ],
    )
    delayed = []
    start = threading.Thread.start

    def postpone(thread):
        delayed.append(thread)

    try:
        job = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}
        )
        events, _ = manager.events(job.id, 2, 10)
        assert events and events[0]["stage"] == "ready"
        # Delay scheduling the stop thread while the real worker exits without a result.
        with monkeypatch.context() as schedule:
            schedule.setattr(threading.Thread, "start", postpone)
            manager.cancel(job.id)
        workers[-1].terminate()
        done = manager.wait(job.id, 10)
        assert done is not None
        assert (done.status, done.exit_code) == ("cancelled", 130)
    finally:
        for thread in delayed:
            start(thread)
            thread.join(timeout=10)
        manager.shutdown()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signal exit codes")
@pytest.mark.parametrize(
    ("signal_name", "status", "reason"),
    [("SIGTERM", "interrupted", "Run it again"), ("SIGKILL", "failed", "memory")],
)
def test_2009_signalled_worker_reports_why_it_stopped(
    tmp_path, signal_name, status, reason
):
    # Restarting the app's service signals every process at once, so a worker can
    # die from SIGTERM before the server knows it is shutting down.
    manager = JobManager(
        tmp_path / "jobs",
        config_path=None,
        worker_command=[
            sys.executable,
            "-c",
            "import os, signal, sys; sys.stdin.readline(); "
            f"os.kill(os.getpid(), signal.{signal_name})",
        ],
    )
    try:
        job = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}
        )
        done = manager.wait(job.id, 10)
        assert done is not None and done.status == status
        assert done.error is not None
        message = done.error["message"]
        assert signal_name in message and reason in message
        assert "/v1/jobs" not in message
        log = manager.log_path(job.id).read_text()
        assert "WGS Extract:" in log and signal_name in log
    finally:
        manager.shutdown()


def test_1322_failed_worker_start_does_not_keep_workspace_busy(tmp_path):
    (desktop_data_dir() / "workspace-activity").mkdir(parents=True)
    manager = JobManager(tmp_path / "jobs", config_path=None)
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    manager.log_path(job_id).mkdir()  # An OS error when opening the log.
    try:
        job = manager.submit(
            find("example-genome/list"), {"target_root": str(tmp_path)}, job_id=job_id
        )
        job = manager.wait(job.id, 10)
        assert job is not None
        assert job.status == "failed"
        assert job.error and "job log" in job.error["message"]
        assert not list((desktop_data_dir() / "workspace-activity").iterdir())
    finally:
        manager.shutdown()


def test_1235_client_job_id_recovers_original_job_and_refuses_duplicate(client, work):
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    headers = {"X-WGSE-Job-ID": job_id}
    path = "/ops/example-genome/list"
    params = {"target_root": str(work)}
    assert client.request("POST", path, params, headers=headers)[0] in (200, 202)

    status, job = client.request("GET", f"/jobs/{job_id}?wait=30")
    assert (status, job["id"], job["status"]) == (200, job_id, "succeeded")
    status, error = client.request("POST", path, params, headers=headers)
    assert (status, error["error"]["code"]) == (409, "job_id_in_use")
    status, error = client.request("POST", path, {"unknown": True}, headers=headers)
    assert (status, error["error"]["code"]) == (409, "job_id_in_use")
    status, error = client.request(
        "POST", path, params, headers={"X-WGSE-Job-ID": f"../{job_id}"}
    )
    assert (status, error["error"]["code"]) == (400, "invalid_job_id")
    assert [job["id"] for job in client.request("GET", "/jobs")[1]["jobs"]] == [job_id]


def test_2009_job_id_does_not_reuse_a_dangling_record(
    tmp_path: Path, work: Path
) -> None:
    job_id = "86f82f25-86e5-423f-acec-1c996d97e259"
    record = tmp_path / "state" / "jobs" / f"{job_id}.json"
    outside = tmp_path / "outside.json"
    with _serve(tmp_path, [work]) as client:
        try:
            record.symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("File symlinks are unavailable")
        status, error = client.request(
            "POST",
            "/ops/example-genome/list",
            {"target_root": str(work)},
            headers={"X-WGSE-Job-ID": job_id},
        )
        assert (status, error["error"]["code"]) == (409, "job_id_in_use")
        assert record.is_symlink()
        assert not outside.exists()


def test_jobs_writing_to_one_folder_run_one_at_a_time(tmp_path, work, fake_data):
    # PR #422 review: with --max-jobs 2, two jobs saving the same fixed file
    # names in one folder ran at once and overwrote each other's outputs.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    params = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
    with _serve(
        tmp_path,
        [work, other, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        first = client.request("POST", "/ops/info/calculate-coverage", params)[1]
        same = client.request("POST", "/ops/info/calculate-coverage", params)[1]
        apart = client.request(
            "POST", "/ops/info/calculate-coverage", {**params, "outdir": str(other)}
        )[1]
        assert (first["status"], same["status"], apart["status"]) == (
            "running",
            "queued",
            "running",
        )
        with pytest.raises(WGSExtractError, match="Another wgsextract server"):
            JobManager(tmp_path / "state" / "jobs", config_path=None)


def test_1087_inferred_and_explicit_wgse_outputs_share_a_job_lock(
    tmp_path, work, fake_data
):
    bam, ref = fake_data
    params = {"input": str(bam), "ref": str(ref)}
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        status, first = client.request("POST", "/ops/info/calculate-coverage", params)
        assert status == 202, first
        status, second = client.request(
            "POST",
            "/ops/info/calculate-coverage",
            {**params, "outdir": str(bam.parent / "WGSEv6")},
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_1087_server_transport_keeps_explicit_bam_over_configured_archive_profile(
    tmp_path, monkeypatch
):
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.commands.alignment.common import AlignJob
    from wgsextract_cli.core.config import settings

    monkeypatch.setitem(settings, "output_profile", "archive")
    op = find("reads/align")
    params = params_from_json(
        op, {"r1": str(tmp_path / "reads.fastq"), "format": "BAM"}
    )
    checked = PathGuard([tmp_path]).check(params)
    worker = with_config_defaults(params_from_json(op, op.request_values(checked)))
    assert AlignJob.of(worker).format == "BAM"


def test_an_example_download_into_a_busy_library_waits(tmp_path, work, fake_data):
    # #478: example-genome download writes into <target_root>/test-1000genomes,
    # not an outdir, so that folder is locked.
    bam, ref = fake_data
    collection = work / "test-1000genomes"
    collection.mkdir()
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(collection)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/example-genome/download",
            {"target_root": str(work), "dry_run": True},
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_hla_typing_building_its_library_index_waits_for_a_busy_library(
    tmp_path, work, fake_data
):
    # #478: `health hla` without --hla-index builds its T1K index in the
    # reference library, outside its outdir, so that folder is locked too.
    bam, ref = fake_data
    library = work / "library"
    index = library / "downloads" / "t1k_hla"
    index.mkdir(parents=True)
    (library / "genomes").mkdir()
    shutil.copy(ref, library / "genomes" / "ref.fa")
    other = tmp_path / "other"
    other.mkdir()
    with _serve(
        tmp_path,
        [work, other, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(index)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/health/hla",
            {
                "input": str(bam),
                "ref": str(library / "genomes" / "ref.fa"),
                "outdir": str(other),
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_qc_ancestry_fetching_its_library_reference_waits_for_a_busy_folder(
    tmp_path, work, fake_data
):
    # #683 review: the first `ancestry admixture` downloads its reference into
    # <library>/ancestry; two such jobs at once raced on one .partial file.
    bam, ref = fake_data
    library = work / "library"
    (library / "ancestry").mkdir(parents=True)
    (library / "genomes").mkdir()
    shutil.copy(ref, library / "genomes" / "ref.fa")
    other = tmp_path / "other"
    other.mkdir()
    with _serve(
        tmp_path,
        [work, other, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(library / "ancestry")}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/ancestry/admixture",
            {
                "input": str(bam),
                "ref": str(library / "genomes" / "ref.fa"),
                "outdir": str(other),
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_a_methylation_run_waits_while_its_reference_folder_is_busy(
    tmp_path, work, fake_data
):
    # #493 review: an unindexed reference is indexed beside itself.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy(ref, work / "ref.fa")
    with _serve(
        tmp_path,
        [work, other, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        request = {"input": str(bam), "ref": str(work / "ref.fa")}
        status, second = client.request(
            "POST", "/ops/methylation/pileup", {**request, "outdir": str(other)}
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_a_vep_run_on_a_vcf_in_a_busy_folder_waits(tmp_path, work, fake_data):
    # #478: VEP indexes an unindexed VCF beside itself, outside its outdir.
    bam, ref = fake_data
    other = tmp_path / "other"
    other.mkdir()
    vcf = work / "s.vcf.gz"
    shutil.copy(FAKE_DIR / "fake.vcf.gz", vcf)
    with _serve(
        tmp_path,
        [work, other, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST", "/ops/annotate/vep", {"input": str(vcf), "outdir": str(other)}
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_a_vep_download_into_a_busy_cache_folder_waits(tmp_path, work, fake_data):
    # #478: `vep download` unpacks into its cache folder, not an outdir.
    bam, ref = fake_data
    cache = work / "vep"
    cache.mkdir()
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(cache)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST", "/ops/vep/download", {"vep_cache": str(cache)}
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_an_example_download_waits_for_a_job_in_its_example_folder(
    tmp_path, work, fake_data
):
    # PR #494 review: a forced download deletes files in the example folder,
    # and folder locks match exactly, so locking the collection alone let a
    # job writing in that example folder run alongside it.
    bam, ref = fake_data
    example = work / "test-1000genomes" / "phase3-chrmt-vcf"
    example.mkdir(parents=True)
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(example)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request(
            "POST",
            "/ops/example-genome/download",
            {
                "target_root": str(work),
                "example_ids": ["phase3-chrmt-vcf"],
                "dry_run": True,
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


@pytest.mark.parametrize("op", ["vep/download", "vep/verify"])
def test_a_vep_cache_request_checks_the_cache_it_falls_back_to(
    tmp_path, work, monkeypatch, op
):
    # #478: with no vep_cache, the configured cache (else ~/.vep) is the one
    # read or written, so it must be an allowed folder too.
    from wgsextract_cli.core.config import settings

    outside = tmp_path / "outside"
    monkeypatch.setitem(settings, "vep_cache_directory", str(outside))
    with _serve(tmp_path, [work]) as client:
        status, body = client.request("POST", f"/ops/{op}", {})
        assert (status, body["error"]["code"]) == (403, "path_not_allowed"), body
    assert not outside.exists()
    # Naming an allowed cache passes (checked directly: a job would download).
    PathGuard([work]).check(params_from_json(find(op), {"vep_cache": str(work)}))


@pytest.mark.parametrize("op", ["vep/download", "vep/verify"])
def test_a_vep_cache_request_checks_the_configured_fasta_library_cache(
    tmp_path, work, monkeypatch, op
):
    # PR #498 review: with only reference_fasta configured, the cache is in
    # that FASTA's library, as on the CLI, so that is the folder checked.
    from wgsextract_cli.core.config import settings

    genomes = tmp_path / "lib" / "genomes"
    genomes.mkdir(parents=True)
    (genomes / "hg38.fa").write_text(">chr1\nA\n", encoding="utf-8")
    monkeypatch.setitem(settings, "reference_fasta", str(genomes / "hg38.fa"))
    with pytest.raises(RequestError, match="outside the folders"):
        PathGuard([work]).check(params_from_json(find(op), {}))
    PathGuard([tmp_path / "lib"]).check(params_from_json(find(op), {}))


@pytest.mark.parametrize("escape", [None, "test-1000genomes", "phase3-chrmt-vcf"])
def test_an_example_download_stays_in_the_allowed_folders(
    client, tmp_path, work, escape
):
    # PR #494 review: the guard saw only target_root, so an omitted one (the
    # configured or built-in library) or a symlinked collection or example
    # folder inside an allowed one sent the download elsewhere.
    body: dict = {"example_ids": ["phase3-chrmt-vcf"], "dry_run": True}
    if escape is not None:
        outside = tmp_path / "outside"
        outside.mkdir()
        link = work / "test-1000genomes"
        if escape != link.name:
            link.mkdir()
            link = link / escape
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("can't create symlinks here")
        body["target_root"] = str(work)
    status, response = client.request("POST", "/ops/example-genome/download", body)
    assert (status, response["error"]["code"]) == (403, "path_not_allowed")


def test_example_genome_list_answers_with_the_catalog(tmp_path, work):
    with _serve(tmp_path, [work]) as client:
        status, body = client.request(
            "POST",
            "/ops/example-genome/list?wait=60",
            {"target_root": str(work), "tag": ["pacbio"]},
        )
    assert (status, body["status"]) == (200, "succeeded"), body
    details = body["result"]["details"]
    assert details["collection"] == str(work.resolve() / "test-1000genomes")
    assert details["examples"]
    assert all("pacbio" in example["tags"] for example in details["examples"])


def test_a_vep_folder_run_refuses_a_link_out_of_the_allowed_folders(
    tmp_path, work, fake_data
):
    # Copilot review of #491: the guard checks the folder, not the files
    # VEP finds in it.
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.copy(FAKE_DIR / "fake.vcf.gz", outside / "secret.vcf.gz")
    batch = work / "batch"
    batch.mkdir()
    shutil.copy(FAKE_DIR / "fake.vcf.gz", batch / "a.vcf.gz")
    try:
        (batch / "b.vcf.gz").symlink_to(outside / "secret.vcf.gz")
    except OSError:
        pytest.skip("symlinks are not available")
    request = {"input": str(batch), "outdir": str(work)}
    with _serve(tmp_path, [work]) as client:
        status, job = client.request("POST", "/ops/annotate/vep?wait=120", request)
    assert (status, job["status"], job["exit_code"]) == (200, "failed", 1), job
    assert "b.vcf.gz leads outside" in job["error"]["message"]
    assert not list(work.glob("*_vep*"))


def test_a_server_request_cannot_pass_raw_vep_arguments():
    # #478: --vep-args can name files VEP reads or writes (--custom, -o),
    # which the path guard can't see.
    with pytest.raises(RequestError, match="can't be set by a server request"):
        params_from_json(
            find("annotate/vep"), {"input": "a.vcf.gz", "vep_args": "-o x"}
        )


@needs_htslib
@pytest.mark.skipif(sys.platform == "win32", reason="Ensembl VEP is not on Windows")
def test_1238_server_ensembl_requires_local_cache(
    tmp_path, work, fake_vep, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    vcf = _vcf(work / "s.vcf.gz")
    cache = work / "cache"
    request = {
        "input": vcf,
        "outdir": str(work),
        "engine": "ensembl",
        "vep_cache": str(cache),
        "vep_assembly": "GRCh38",
    }
    with _serve(tmp_path, [work]) as client:
        status, job = client.request("POST", "/ops/annotate/vep?wait=60", request)
        assert (status, job["status"], job["exit_code"]) == (200, "failed", 1), job
        JOB_VALIDATOR.validate(job)
        assert job["error"]["code"] == "vep_cache_missing"
        assert str(cache) in job["error"]["message"]
        assert "vep download --engine ensembl" in job["error"]["message"]
        assert not fake_vep()

        ensembl_test_cache(cache)
        status, job = client.request("POST", "/ops/annotate/vep?wait=60", request)

    assert (status, job["status"]) == (200, "succeeded"), job
    [args] = fake_vep()
    # contract: annotation must not send sample-derived queries to Ensembl.
    assert "--offline" in args and "--database" not in args
    assert vcf_calls(work / "s_vep.vcf.gz") == [("1", "10", "A", "G", "0/1")]


def test_home_relative_paths_reach_the_job_expanded(
    tmp_path, work, fake_data, monkeypatch
):
    # PR #463 review: the guard approved ~/x as the home folder's; the job
    # must write there too, not in a `~` folder in its working folder.
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(work.parent))
    shutil.copy(FAKE_DIR / "fake.bam", work / "s1.bam")
    request = {"directory": f"~/{work.name}", "output": f"~/{work.name}/b.csv"}
    with _serve(tmp_path, [work]) as client:
        status, job = client.request("POST", "/ops/analyze/batch-gen?wait=120", request)
    assert (status, job["status"]) == (200, "succeeded"), job
    assert "s1" in (work / "b.csv").read_text(encoding="utf-8")


def test_a_trio_saving_beside_its_proband_waits_for_that_folder(
    tmp_path, work, fake_data
):
    # PR #452 review: the scheduler ignored `proband`, so a trio saving beside
    # its child ran alongside a job writing the same folder.
    bam, ref = fake_data
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work / "WGSEv6")}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        family = {r: str(work / f"{r}.vcf.gz") for r in ("proband", "mother", "father")}
        status, trio = client.request("POST", "/ops/vcf/trio", family)
        assert status == 202, trio
        assert (first["status"], trio["status"]) == ("running", "queued")


def test_a_ref_job_saving_beside_its_fasta_waits_for_that_folder(
    tmp_path, work, fake_data
):
    # PR #458 review: ref count-ns saves beside its FASTA, yet the server
    # wanted an outdir and didn't serialise the FASTA's folder.
    bam, ref = fake_data
    fasta = work / "ref.fa"
    shutil.copy(ref, fasta)
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, count = client.request("POST", "/ops/ref/count-ns", {"ref": str(fasta)})
        assert status == 202, count
        assert (first["status"], count["status"]) == ("running", "queued")


def test_a_phase_job_saving_beside_its_reads_waits_for_that_folder(
    tmp_path, work, fake_data
):
    # PR #464 review: call phase writes beside its BAM, but the lock took the
    # VCF's folder, so it ran alongside a job writing the BAM's folder.
    bam, ref = fake_data
    reads = work / "reads.bam"
    shutil.copy(bam, reads)
    calls_dir = tmp_path / "calls"
    calls_dir.mkdir()
    calls = calls_dir / "calls.vcf.gz"
    calls.write_bytes(b"")
    with _serve(
        tmp_path,
        [work, calls_dir, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(work / "WGSEv6")}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, phase = client.request(
            "POST",
            "/ops/call/phase",
            {"input": str(reads), "vcf_input": str(calls), "ref": str(ref)},
        )
        assert status == 202, phase
        assert (first["status"], phase["status"]) == ("running", "queued")


@pytest.mark.parametrize(
    ("op", "params"),
    [
        ("ref/gene-map", lambda library: {"ref": str(library), "delete": True}),
        ("ref/verify", lambda library: {"ref": str(library)}),
    ],
    ids=["installer", "library-folder-fasta"],
)
def test_a_library_job_waits_for_a_job_writing_its_genomes(
    tmp_path, work, fake_data, op, params
):
    # PR #458 review: installers locked the default output folder, not their
    # library, and `ref verify` of a library folder writes .fai/.gzi into its
    # genomes/, so they ran alongside jobs writing those folders.
    bam, ref = fake_data
    library = work / "library"
    (library / "genomes").mkdir(parents=True)
    shutil.copy(ref, library / "genomes" / "ref.fa")
    # The installer deletes, which downloads nothing.
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        allow_destructive=True,
        worker_command=hold_worker_command(),
    ) as client:
        busy = {"input": str(bam), "ref": str(ref), "outdir": str(library / "genomes")}
        first = client.request("POST", "/ops/info/calculate-coverage", busy)[1]
        status, second = client.request("POST", f"/ops/{op}", params(library))
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")


def test_1999_reference_removal_refuses_when_an_existing_job_may_need_it(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path]
) -> None:
    bam, ref = fake_data
    genomes = work / "genomes"
    genomes.mkdir()
    installed = genomes / "hs38.fa.gz"
    installed.write_bytes(b"fixture")
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        allow_destructive=True,
        worker_command=hold_worker_command(),
    ) as server:
        running = {"input": str(bam), "ref": str(ref), "outdir": str(work)}
        status, job = server.request("POST", "/ops/info/calculate-coverage", running)
        assert (status, job["status"]) == (202, "running"), job
        removal = {"ref": str(work), "genome": "hs38"}
        status, refused = server.request("POST", "/ops/ref/library-delete", removal)
        assert (status, refused["error"]["code"]) == (409, "in_use")
        assert installed.is_file()


def test_operations_and_openapi_follow_the_typed_api(client):
    status, body = client.request("GET", "/ops")
    ops = {op["op"]: op["kind"] for op in body["ops"]}
    assert status == 200
    assert ops["info"] == "query" and ops["call/small"] == "job"
    status, body = client.request("GET", "/ops/call/small")
    assert {"input", "ref", "region", "ploidy"} <= set(body["params"]["properties"])
    assert body["params"]["required"] == ["input"]
    # Settings that name a program to run stay out of reach of requests.
    _, body = client.request("GET", "/ops/lineage/mt")
    assert "haplogrep_path" not in body["params"]["properties"]

    status, document = client.request("GET", "/openapi.json")
    assert status == 200 and document["openapi"].startswith("3.1")
    assert {f"/v1/ops/{op}" for op in ops} <= set(document["paths"])
    run = document["paths"]["/v1/ops/call/small"]["post"]
    schema = run["requestBody"]["content"]["application/json"]["schema"]
    assert document["components"]["schemas"][schema["$ref"].split("/")[-1]][
        "properties"
    ]["region"]


def test_2001_vcf_snp_reports_scoped_job_progress_and_a_manifest(
    client, work, fake_data
):
    bam, ref = fake_data
    params = {
        "input": str(bam),
        "ref": str(ref),
        "outdir": str(work),
        "region": "chrM",
        "ploidy": "1",
    }
    status, job = client.request("POST", "/ops/call/small", params)
    JOB_VALIDATOR.validate(job)
    assert status == 202 and job["status"] in ("queued", "running")

    events = client.events(job["id"])
    event_validator = JOB_VALIDATOR.evolve(
        schema={**JOB_VALIDATOR.schema, "$ref": "#/$defs/JobEvent"}
    )
    for event in events:
        event_validator.validate(event)
    statuses = [e["status"] for e in events if e["type"] == "status"]
    assert statuses[0] == "queued" and statuses[-1] == "succeeded"
    progress = [e for e in events if e["type"] == "progress"]
    assert all(e.get("step") for e in progress)
    assert [
        (e["stage"], e["step"], e["fraction"])
        for e in progress
        if e.get("fraction_scope") == "job"
    ] == [("start", "call/small", 0), ("finish", "call/small", 1)]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))

    status, job = client.request("GET", f"/jobs/{job['id']}")
    JOB_VALIDATOR.validate(job)
    assert (status, job["status"], job["exit_code"]) == (200, "succeeded", 0)
    assert job["progress"]["fraction"] == 1
    vcf = work / f"{Path(bam).stem}_snp.vcf.gz"
    assert str(vcf) in [o["path"] for o in job["result"]["outputs"]]
    calls = subprocess.run(
        ["bcftools", "view", "-H", str(vcf)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert calls.returncode == 0 and calls.stdout.startswith("chrM")
    manifest = json.loads(results.manifest_path_for(vcf).read_text(encoding="utf-8"))
    VALIDATOR.validate(manifest)
    assert manifest["status"] == "ok"
    # Compact by default; provenance with full=1.
    assert "provenance" not in job["result"]
    _, full = client.request("GET", f"/jobs/{job['id']}?full=1")
    JOB_VALIDATOR.validate(full)
    assert full["result"]["provenance"]["params"]["region"] == "chrM"


def test_info_query_waits_and_reports_failures_as_failed_jobs(client, work, fake_data):
    bam, _ = fake_data
    status, job = client.request(
        "POST", "/ops/info?wait=120", {"input": str(bam), "outdir": str(work)}
    )
    assert (status, job["status"]) == (200, "succeeded")
    assert job["result"]["metrics"]["sorted"] is True

    status, job = client.request(
        "POST", "/ops/info?wait=120", {"input": str(work / "missing.bam")}
    )
    assert (status, job["status"], job["exit_code"]) == (200, "failed", 1)
    JOB_VALIDATOR.validate(job)
    assert "missing.bam" in job["error"]["message"]


def test_a_manifest_written_into_a_busy_folder_waits(tmp_path, work, fake_data):
    # #478: sign create --output writes outside its outdir, so the output's
    # folder is locked too.
    bam, ref = fake_data
    busy, outdir = work / "busy", work / "manifests"
    busy.mkdir()
    with _serve(
        tmp_path,
        [work, FAKE_DIR],
        max_jobs=2,
        worker_command=hold_worker_command(),
    ) as client:
        request = {"input": str(bam), "ref": str(ref), "outdir": str(busy)}
        first = client.request("POST", "/ops/info/calculate-coverage", request)[1]
        status, second = client.request(
            "POST",
            "/ops/sign/create",
            {
                "paths": [str(bam)],
                "output": str(busy / "SHA256SUMS"),
                "outdir": str(outdir),
            },
        )
        assert status == 202, second
        assert (first["status"], second["status"]) == ("running", "queued")
