"""#1591: network mode limits transfers independently of their usual opt-ins."""

import functools
import gzip
import hashlib
import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import needs_tools, write_fasta
from tests.http_server import serving
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import bwa_mem2, cpic_data, gene_lists
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.network_policy import NetworkRestricted, network_options
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.core.ref_library.processing import download_and_process_genome
from wgsextract_cli.core.ref_library.removal import remove_genome
from wgsextract_cli.server import plan_helper
from wgsextract_cli.server.operation_specs import find_spec as find
from wgsextract_cli.server.path_guard import params_from_json

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


@functools.cache
def _gzip_bytes(payload: bytes) -> bytes:
    """Cache ordinary gzip-compressed fixture payloads across parametrized cases."""
    return gzip.compress(payload)


def test_1591_help_exposes_network_options_to_cli_callers() -> None:
    rc, stdout, stderr = run_cli_in_process(["help", "--all", "--json"])
    assert rc == 0, stderr
    index = json.loads(stdout)
    options = {option["dest"]: option for option in index["global_options"]}
    assert options["network"]["choices"] == ["full", "low", "off"]
    assert "--allow-large-download" in options["allow_large_download"]["flags"]

    rc, stdout, stderr = run_cli_in_process(["help", "ref", "get", "--json"])
    assert rc == 0, stderr
    props = json.loads(stdout)["commands"][0]["input_schema"]["properties"]
    assert props["network"]["x-cli-flag"] == "--network"
    assert props["allow_large_download"]["x-cli-flag"] == "--allow-large-download"


@pytest.mark.parametrize(
    ("configured", "flags", "refusal"),
    [
        ("off", ["--allow-large-download"], "--network off"),
        ("low", [], "--allow-large-download"),
        ("full", ["--network", "off"], "--network off"),
        ("off", ["--network", "full"], None),
        ("low", ["--allow-large-download"], None),
    ],
)
def test_1591_cli_limits_reference_transfers(
    tmp_path: Path, configured: str, flags: list[str], refusal: str | None
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f"network_mode = {json.dumps(configured)}\n"
        f"state_directory = {json.dumps((tmp_path / 'state').as_posix())}\n",
        encoding="utf-8",
    )
    dest = tmp_path / "ref.fa"
    with serving(data=b">chr1\nACGT\n") as http:
        args = [
            "--config", str(config), "--json", "ref", "get",
            "--url", http.url_for("ref.fa"), "--out", str(dest), *flags,
        ]  # fmt: skip
        rc, stdout, _ = run_cli_in_process(args)
        if refusal:
            assert rc == 2
            assert refusal in json.loads(stdout)["error"]["message"]
            assert not dest.exists()
            assert not http.requests
        else:
            assert rc == 0
            assert json.loads(stdout)["status"] == "ok"
            assert dest.read_bytes() == b">chr1\nACGT\n"
            assert "ref.fa" in http.get_paths


def test_1591_server_params_allow_small_probes_in_low_but_not_off(
    tmp_path: Path, monkeypatch
) -> None:
    from wgsextract_cli.commands.ref import core_commands

    op = find("ref/list")
    with serving(data=b">chr1\nACGT\n") as http:
        monkeypatch.setattr(
            core_commands,
            "get_available_genomes",
            lambda: [
                {"code": "test", "final": "test.fa", "source": "test",
                 "label": "test", "url": http.url_for("test.fa")}
            ],
        )  # fmt: skip
        off = params_from_json(
            op, {"ref": str(tmp_path), "remote_sizes": True, "network": "off",
                 "allow_large_download": True},
        )  # fmt: skip
        assert isinstance(off, api.RefListParams)
        blocked = api.ref.list(off, check=False)
        assert blocked.exit_code == 2
        assert blocked.error and "--network off" in blocked.error.message
        assert not http.requests

        low = params_from_json(
            op, {"ref": str(tmp_path), "remote_sizes": True, "network": "low"}
        )
        assert isinstance(low, api.RefListParams)
        allowed = api.ref.list(low)
        assert allowed.details["genomes"][0]["remote_bytes"] == 11
        assert ("HEAD", None) in http.requests
        assert not http.get_paths


@pytest.mark.parametrize("mode", ["low", "off"])
def test_1591_realign_checks_mode_before_remote_input_preflight(
    tmp_path: Path, mode: str
) -> None:
    with serving(data=b"not a BAM") as http:
        rc, stdout, _ = run_cli_in_process(
            [
                "--network",
                mode,
                "--json",
                "reads",
                "realign",
                "--input",
                http.url_for("reads.bam"),
                "--outdir",
                str(tmp_path),
            ]  # fmt: skip
        )
        assert rc == 2
        assert f"--network {mode}" in json.loads(stdout)["error"]["message"]
        assert not http.requests


def test_1741_local_alignment_command_does_not_read_an_http_input(tmp_path):
    with serving(data=b"not a BAM") as http:
        rc, _, _ = run_cli_in_process(
            [
                "reads",
                "convert",
                "--to",
                "bam",
                "-i",
                http.url_for("reads.bam"),
                "-o",
                str(tmp_path),
            ]  # fmt: skip
        )
        assert rc != 0
        assert not http.requests


def test_1591_server_worker_cannot_relax_operator_mode(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("PYTHONVERBOSE", "2")
    with serving(data=b"reference") as http:
        catalog = [
            {
                "code": "test",
                "final": "test.fa",
                "source": "test",
                "label": "test",
                "url": http.url_for("test.fa"),
            }
        ]
        prepared = plan_helper.handle_request(
            {
                "action": "prepare",
                "op": "ref/list",
                "params": {
                    "ref": str(tmp_path),
                    "remote_sizes": True,
                    "network": "full",
                },
                "context": {"allowed": [str(tmp_path)], "network": "off"},
            }
        )
        assert prepared["ok"] is True, prepared
        assert prepared["data"]["params"]["network"] == "off"
        worker_req = json.dumps(
            {
                "op": "ref/list",
                "params": prepared["data"]["params"],
                "config": None,
                "allowed": [str(tmp_path)],
                "network": "off",
            }
        )
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "from wgsextract_cli.commands.ref import core_commands\n"
                    "from wgsextract_cli.server.worker import main\n"
                    f"core_commands.get_available_genomes = lambda: {catalog!r}\n"
                    "raise SystemExit(main())",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=diagnostics,
                text=True,
                encoding="utf-8",
            )
            timed_out = threading.Event()

            def expire():
                timed_out.set()
                proc.kill()

            watchdog = threading.Timer(15, expire)
            watchdog.start()
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(worker_req + "\n")
                proc.stdin.flush()
                out_lines = list(proc.stdout)
                proc.stdin.close()
                rc = proc.wait(timeout=15)
            finally:
                watchdog.cancel()
                watchdog.join()
                if proc.stdin is not None:
                    proc.stdin.close()
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            assert not timed_out.is_set(), "worker did not finish within 15 seconds"
        assert rc == 0
        messages = [json.loads(line) for line in out_lines if line.strip()]
        result_msg = next(msg for msg in messages if msg.get("event") == "result")
        assert result_msg["result"]["status"] == "failed"
        assert result_msg["result"]["exit_code"] == 2
        assert "--network off" in result_msg["result"]["error"]["message"]
        assert not http.requests


@needs_tools("samtools", "bwa-mem2")
def test_1591_prebuilt_index_reports_low_mode_as_usage(tmp_path, monkeypatch):
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 100})
    body = b"index"
    with serving(data=body) as http:
        fixture = bwa_mem2.PrebuiltIndex(
            "fixture index",
            http.url_for("index"),
            {".0123": (len(body), hashlib.sha256(body).hexdigest())},
        )
        monkeypatch.setitem(
            bwa_mem2.PREBUILT_INDEXES, bwa_mem2.contig_fingerprint(str(ref)), fixture
        )
        result = api.ref.index(
            api.RefIndexParams(
                ref=ref, aligner="bwa-mem2", download=True, network="low"
            ),
            check=False,
        )
        assert result.exit_code == 2
        assert result.error and "--allow-large-download" in result.error.message
        assert not http.requests


@needs_tools("samtools", "bgzip")
@pytest.mark.parametrize("cached", [True, False])
def test_1591_reference_restart_reuses_cache_or_preserves_installed_fasta(
    tmp_path, monkeypatch, cached
):
    monkeypatch.setitem(settings, "dev", {"download_cache": cached})
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    library = tmp_path / "library"
    name = "fixture.fa.gz"
    old = b">chr1\nACGT\n"
    new = b">chr1\nTGCA\n"
    archive = _gzip_bytes(new)
    with serving(data=archive) as http:
        genome = {
            "label": "fixture", "source": "loopback", "final": name,
            "url": http.url_for(name), "sha256": hashlib.sha256(archive).hexdigest(),
        }  # fmt: skip
        assert download_and_process_genome(genome, str(library))
        # Restore an older installed reference at the target location.
        fasta = library / "genomes" / name
        fasta.write_bytes(_gzip_bytes(old))
        http.requests.clear()
        with network_options("off", False):
            if cached:
                assert download_and_process_genome(genome, str(library), restart=True)
            else:
                with pytest.raises(NetworkRestricted, match="--network off"):
                    download_and_process_genome(genome, str(library), restart=True)
        assert gzip.decompress(fasta.read_bytes()) == (new if cached else old)
        assert not http.requests


def test_1591_report_resources_propagate_network_mode_refusal(tmp_path, monkeypatch):
    with serving(data=b"test") as http:
        url = http.url_for("resource")
        monkeypatch.setitem(cpic_data.PIN, "url", url)
        list_id = gene_lists.default_id()
        monkeypatch.setitem(gene_lists.MANIFEST["lists"][list_id], "download", url)
        with network_options("off", False):
            with pytest.raises(NetworkRestricted, match="--network off"):
                cpic_data.ensure(tmp_path)
            monkeypatch.setitem(settings, "reference_library", str(tmp_path))
            with pytest.raises(NetworkRestricted, match="--network off"):
                gene_lists.load(list_id)
        assert not http.requests


@needs_tools("samtools", "bgzip")
@pytest.mark.parametrize("discard", [False, True], ids=["resume", "discard"])
def test_1591_interrupted_reference_replacement_preserves_fasta_and_staging(
    tmp_path, monkeypatch, discard
):
    library = tmp_path / "library"
    name = "fixture.fa.gz"
    old = _gzip_bytes(b">chr1\nACGT\n")
    new_fasta = b">chr1\n" + b"TGCA" * 50_000 + b"\n"
    replacement = _gzip_bytes(new_fasta)
    monkeypatch.setattr(downloads, "DOWNLOAD_ATTEMPTS", 1)
    with serving(files={"old": old, "new": replacement}) as http:
        http.etags = True
        genome = {"label": "fixture", "source": "loopback", "final": name}
        assert download_and_process_genome(
            {**genome, "url": http.url_for("old")}, str(library)
        )
        genomes = library / "genomes"
        installed = genomes / name
        previous = installed.read_bytes()
        index = (genomes / f"{name}.fai").read_bytes()
        genome |= {
            "url": http.url_for("new"),
            "sha256": hashlib.sha256(replacement).hexdigest(),
        }
        http.drop_paths.add("new")

        assert not download_and_process_genome(genome, str(library), restart=True)
        assert installed.read_bytes() == previous
        assert (genomes / f"{name}.fai").read_bytes() == index
        (partial,) = genomes.rglob(f"{name}.partial")
        assert partial.read_bytes() == replacement[: len(replacement) // 2]
        stage = partial.parent.parent
        if discard:
            remove_genome(genomes, name)
            assert not installed.exists()
        else:
            http.requests.clear()
            assert download_and_process_genome(genome, str(library), restart=True)
            # contract: a retry requests only bytes beyond the confirmed prefix.
            assert http.requests == [("GET", f"bytes={len(replacement) // 2}-")]
            assert gzip.decompress(installed.read_bytes()) == new_fasta
        assert not stage.exists()
