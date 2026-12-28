"""Failure-path regressions for core modules from audit package M10 (#3157)."""

import errno
import gzip
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_builds_conflicting_chr1_aliases():
    from wgsextract_cli.core.builds import build_from_chry_length

    assert (
        build_from_chry_length({"chr1": 248956422, "1": 249250621, "chrY": 57227415})
        is None
    )


@pytest.mark.parametrize("operation", ["record", "forget", "using"])
def test_cache_records_lock_timeout_is_best_effort(tmp_path, monkeypatch, operation):
    from wgsextract_cli.core import cache_records
    from wgsextract_cli.core.file_lock import LockTimeoutError

    @contextmanager
    def locked(*args, **kwargs):
        raise LockTimeoutError("busy")
        yield

    monkeypatch.setattr(cache_records, "wgsextract_cache_root", lambda: tmp_path)
    monkeypatch.setattr(cache_records, "exclusive_lock", locked)
    folder = tmp_path / "dorado-models"
    entry = folder / "model"
    if operation == "record":
        cache_records.record_cache_use(entry)
    elif operation == "forget":
        cache_records.forget_missing_entry(entry)
    else:
        with cache_records.using_cache_folder(folder) as owned:
            assert owned == frozenset()
        assert folder.is_dir()


def test_cancellable_http_connect_tunnel_deadline(monkeypatch):
    from wgsextract_cli.core import cancellable_http as http

    now = [0.0]
    monkeypatch.setattr(http.time, "monotonic", lambda: now[0])

    class ProxySocket:
        timeout = 2.0
        response = io.BytesIO(b"HTTP/1.0 200 Connection established\r\n\r\n")

        def settimeout(self, value):
            self.timeout = value

        def gettimeout(self):
            return self.timeout

        def setsockopt(self, *args):
            pass

        def setblocking(self, value):
            pass

        def connect_ex(self, address):
            return 0

        def sendall(self, data):
            pass

        def makefile(self, *args, **kwargs):
            return io.BytesIO(self.response.getvalue())

        def recv_into(self, buffer):
            now[0] += 0.6
            data = self.response.read(1)
            buffer[: len(data)] = data
            return len(data)

    monkeypatch.setattr(http.socket, "socket", lambda *a: ProxySocket())
    connection, _ = http._bounded_connections(2, lambda: None, lambda sock: None)
    client = connection("127.0.0.1")
    client.set_tunnel("example.org")
    with pytest.raises(TimeoutError):
        client.connect()


def test_containers_readiness_timeout(monkeypatch):
    from wgsextract_cli.core import containers
    from wgsextract_cli.core.errors import MissingDependencyError

    monkeypatch.setattr(containers, "get_tool_path", lambda name: "docker")

    def stalled(*args, **kwargs):
        raise subprocess.TimeoutExpired("docker", 30)

    monkeypatch.setattr(containers, "engine_call", stalled)
    monkeypatch.setattr(
        containers,
        "run_command",
        lambda *a, **kw: subprocess.CompletedProcess([], 0, "ok"),
    )
    with pytest.raises(MissingDependencyError, match="timed out"):
        containers.docker_info("setup")


def test_chunked_alignment_missing_checkpoint_fields():
    from wgsextract_cli.core.chunked_alignment import ChunkedAlignment

    alignment = object.__new__(ChunkedAlignment)
    assert not alignment._intact({"chunks": {}, "done": False}, 1)


def test_clair3_onnx_worker_requires_tensors(monkeypatch, capsys):
    from wgsextract_cli.core import clair3_onnx_worker as worker

    monkeypatch.setattr(
        sys, "argv", ["worker", "infer", "pileup", "model", "digest", "out"]
    )
    with pytest.raises(SystemExit) as error:
        worker.main()
    assert error.value.code == 2
    assert "--tensors" in capsys.readouterr().err


def test_command_migration_isolated_config_bom(tmp_path):
    from wgsextract_cli.core.command_migration import _read_isolated_config_values

    config = tmp_path / "config.toml"
    config.write_text('output_directory = "results"\n', encoding="utf-8-sig")
    assert _read_isolated_config_values(config)["output_directory"] == "results"


def test_command_migration_damaged_journal_line(tmp_path):
    from wgsextract_cli.core.command_migration import _read_digest_journal

    journal = tmp_path / "journal"
    journal.write_bytes(
        json.dumps({"old": "a" * 64, "new": "b" * 64}).encode() + b"\n\xff\n"
    )
    assert _read_digest_journal(journal) == {"a" * 64: "b" * 64}


def test_command_migration_requires_interruption_marker(tmp_path, monkeypatch):
    from wgsextract_cli.core import atomic_output
    from wgsextract_cli.core import command_migration as migration
    from wgsextract_cli.core.errors import WGSExtractError

    def unwritable(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(atomic_output, "atomic_write", unwritable)
    with pytest.raises(WGSExtractError, match="in-progress"):
        migration.migrate_workspace(
            state_dir=tmp_path / "state", include_ambient_roots=False
        )


@pytest.mark.parametrize("files", [42, "bin/bad", ["bin/bad", 42]])
def test_conda_packages_malformed_file_list(tmp_path, files):
    from wgsextract_cli.core.conda_packages import package_record

    meta = tmp_path / "conda-meta"
    meta.mkdir()
    (meta / "bad.json").write_text(json.dumps({"name": "bad", "files": files}))
    (meta / "good.json").write_text(json.dumps({"name": "good", "files": ["bin/tool"]}))
    assert package_record(str(tmp_path / "bin/tool"), "tool")["name"] == "good"
    assert package_record(str(tmp_path / "bin/bad"), "bad") is None


@pytest.mark.parametrize("value", ["{}", "null", "1", '"text"', "[]"])
def test_containers_inspect_non_array(monkeypatch, value):
    from wgsextract_cli.core import containers

    monkeypatch.setattr(containers, "get_tool_path", lambda name: "docker")
    for name in ("engine_call", "run_command"):
        monkeypatch.setattr(
            containers, name, lambda *a, **kw: subprocess.CompletedProcess([], 0, value)
        )
    assert containers.inspect_image("image") is None


@pytest.mark.parametrize("value", ["inf", "nan", "1.1", 10**400])
def test_contamination_invalid_fraction(monkeypatch, value):
    from wgsextract_cli.core import contamination

    monkeypatch.setattr(contamination, "max_contamination", lambda: 0.05)
    monkeypatch.setattr(
        contamination, "sample_contamination", lambda file: SimpleNamespace(value=value)
    )
    assert contamination.contaminated("sample.bam") is None


@pytest.mark.parametrize("index", ["1" * 4500, "²"])
def test_csq_alleles_invalid_origin_index(index):
    from wgsextract_cli.core.csq_alleles import split_origin

    assert split_origin(f"1|1|A|C,G|{index}") is None


def test_dbsnp_lookup_path_fragment(tmp_path):
    from wgsextract_cli.core.dbsnp import lookup_rsid

    database = tmp_path / "Reference #1.sqlite"
    with sqlite3.connect(database) as db:
        db.executescript(
            "CREATE TABLE chroms (cid INTEGER, name TEXT); CREATE TABLE rsids (rsid INTEGER, cid INTEGER, pos INTEGER); INSERT INTO chroms VALUES (1, 'chr1'); INSERT INTO rsids VALUES (1, 1, 123);"
        )
    assert lookup_rsid(database, "rs1") == ("chr1", 123)


def test_dbsnp_receipt_mismatch_needs_repair(tmp_path, monkeypatch):
    from wgsextract_cli.core import dbsnp
    from wgsextract_cli.core.ref_library.download_manifest import ManifestMismatch

    vcf = tmp_path / "dbsnp.vcf.gz"
    vcf.touch()
    Path(f"{vcf}.tbi").touch()
    monkeypatch.setattr(dbsnp, "vcf_release", lambda path: dbsnp.DBSNP_RELEASE)
    monkeypatch.setattr(dbsnp, "is_superseded_file", lambda *a: False)

    def mismatch(path):
        raise ManifestMismatch("changed index")

    monkeypatch.setattr(dbsnp, "verify_indexed_download", mismatch)
    assert not dbsnp._vcf_ready(vcf, "hg38")


def test_drive_speed_invalid_lsblk_encoding(tmp_path, monkeypatch):
    from wgsextract_cli.core import drive_speed

    monkeypatch.setattr(
        drive_speed,
        "command_bytes",
        lambda *args: b"/dev/sda ext4" if args[0] == "findmnt" else b"\xff",
    )
    assert drive_speed._linux_speed(tmp_path) == "unknown"


@pytest.mark.parametrize(
    "data", [b"#contig\tchr1\toops\n", gzip.compress(b"model")[:-3], b"\xff"]
)
def test_exon_callability_malformed_model(data):
    from wgsextract_cli.core.errors import UsageError
    from wgsextract_cli.core.exon_callability import _parse_model

    with pytest.raises(UsageError, match="Exon model broken"):
        _parse_model("broken", data, None)


def test_folder_scope_dup_failure_closes_root(tmp_path, monkeypatch):
    from wgsextract_cli.core import folder_scope

    descriptor = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(
        folder_scope, "open_anchored_root_fd", lambda *a, **kw: descriptor
    )

    def fail(fd):
        raise OSError(errno.EMFILE, "full")

    monkeypatch.setattr(folder_scope.os, "dup", fail)
    try:
        with (
            pytest.raises(OSError, match="full"),
            folder_scope.open_resolved_dir_in_root(tmp_path, ()),
        ):
            pass
        with pytest.raises(OSError):
            os.fstat(descriptor)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def test_gene_summary_depth_stderr_not_piped(monkeypatch):
    from wgsextract_cli.core import gene_summary

    def launch(*args, **kwargs):
        assert kwargs["stderr"] != subprocess.PIPE
        return SimpleNamespace(stdout=io.StringIO("chr1\t1\t7\n"), wait=lambda: 0)

    monkeypatch.setattr(gene_summary, "popen", launch)
    assert list(gene_summary._depths("sample.bam", None, "chr1", 0, 1)) == [7]


def test_genome_library_fstat_failure_closes_config(tmp_path, monkeypatch):
    from wgsextract_cli.core import genome_library
    from wgsextract_cli.core.errors import WGSExtractError

    config = tmp_path / "genome-config.toml"
    config.write_text("")
    descriptor = os.open(config, os.O_RDONLY)
    folder = SimpleNamespace(
        path=tmp_path, lstat=lambda name: config.stat(), open=lambda *a: descriptor
    )
    real_fstat = os.fstat

    def fail(fd):
        if fd == descriptor:
            raise OSError(errno.EIO, "failed stat")
        return real_fstat(fd)

    monkeypatch.setattr(genome_library.os, "fstat", fail)
    try:
        with pytest.raises(WGSExtractError, match="failed stat"):
            genome_library.read_genome_config_confined(folder)
        with pytest.raises(OSError):
            real_fstat(descriptor)
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def test_gnomad_sv_second_launch_failure_reaps_query(tmp_path, monkeypatch):
    from wgsextract_cli.core import gnomad_sv

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    calls = []

    def launch(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            return child
        raise OSError(errno.EMFILE, "full")

    monkeypatch.setattr(gnomad_sv, "popen", launch)
    monkeypatch.setattr(gnomad_sv, "bgzip_command", lambda *a: ["bgzip", *a])
    try:
        with pytest.raises(OSError, match="full"):
            gnomad_sv.convert_vcf("input", tmp_path / "out.gz", gnomad_sv._SR_V4)
        assert child.poll() is not None
        assert child.stdout.closed
    finally:
        child.kill()
        child.wait()
        child.stdout.close()


def test_hla_calls_empty_tied_allele(tmp_path):
    from wgsextract_cli.core.hla_calls import parse_t1k

    tsv = tmp_path / "hla.tsv"
    tsv.write_text("HLA-A\t1\tHLA-A*02:01,\t10\t30\t.\t0\t0\n")
    with pytest.raises(ValueError, match="line 1.*empty"):
        parse_t1k(str(tsv))


@pytest.mark.parametrize("missing", ["panel.vcf.gz.tbi", "map.plink"])
def test_imputation_panel_missing_artifact(tmp_path, monkeypatch, missing):
    from wgsextract_cli.core import imputation_panel as panel

    (tmp_path / panel._MARKER).write_text(
        json.dumps(
            {
                "layout": panel.LAYOUT_VERSION,
                "panel_sha256": panel._PANEL["chr1"][1],
            }
        )
    )
    for name in ("panel.vcf.gz", "panel.vcf.gz.tbi", "map.gmap.gz", "map.plink"):
        if name != missing:
            (tmp_path / name).touch()
    assert not panel._panel_ready(tmp_path, "chr1")
