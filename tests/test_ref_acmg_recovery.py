"""ACMG data builds distinguish failed sources from a cancelled run."""

import gc
import threading
import warnings
from collections.abc import Iterator
from http.client import HTTPResponse
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib, needs_tools
from tests.http_server import RangeServer, serving
from wgsextract_cli import api
from wgsextract_cli.core import _acmg_data_plan
from wgsextract_cli.core._acmg_data_build import build
from wgsextract_cli.core._acmg_data_plan import Plan, Step
from wgsextract_cli.core._acmg_data_tools import stream_reduced
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [needs_htslib]
needs_fastvep = needs_tools("fastvep")


@pytest.fixture
def _http_publisher(monkeypatch: pytest.MonkeyPatch) -> Iterator[RangeServer]:
    """Minimal function-scoped HTTP server for stream/cancel tests that do not
    need the full 18-file bgzip/tabix ACMG publisher dataset."""
    with serving(files={"ensembl/CHECKSUMS": b"00000 1 genes.gff3.gz\n"}) as server:
        monkeypatch.setattr(_acmg_data_plan, "ENSEMBL", server.url_for("ensembl/"))
        yield server


@pytest.fixture
def publishers(monkeypatch: pytest.MonkeyPatch) -> Iterator[RangeServer]:
    """Fresh function-scoped HTTP server populated with the ACMG publisher
    dataset (lazily loaded only when ``@needs_fastvep`` tests actually run)."""
    from tests.acmg_test_helpers import put_fastvep_on_path
    from tests.test_ref_acmg_data import _PUBLISHER_ATTRS, _base_publisher_data

    put_fastvep_on_path(monkeypatch)
    base_files, base_headers = _base_publisher_data()
    with serving(None, {}) as server:
        server.files = dict(base_files)
        server.headers = dict(base_headers)
        for name, path in _PUBLISHER_ATTRS.items():
            monkeypatch.setattr(_acmg_data_plan, name, server.url_for(path))
        yield server


@pytest.fixture
def library(tmp_path: Path) -> tuple[Path, Path]:
    """Lazy wrapper for the one-gene ACMG library fixture."""
    import shutil

    from tests.test_ref_acmg_data import GENE, _write_cached_spliceai

    lib = tmp_path / "lib"
    (lib / "genomes").mkdir(parents=True)
    shutil.copy(GENE / "genome.fa", lib / "genomes" / "genome.fa")
    return lib, _write_cached_spliceai(tmp_path)


@needs_fastvep
def test_a_failed_source_is_reported_and_a_rerun_builds_only_it(
    publishers: RangeServer, library: tuple[Path, Path]
) -> None:
    from tests.test_ref_acmg_data import _gets, _manifest, _md5, _params

    publishers.files["phylop/md5sum.txt"] = (
        b"0" * 32 + b"  chr1.phyloP100way.wigFix.gz\n"
    )

    with pytest.raises(api.CommandFailed, match="phylop_chr1"):
        api.data.get(_params(library))
    built = _manifest(library)["databases"]
    assert "phylop_chr1" not in built and "gnomad_chr1" in built

    phylop = publishers.files["phylop/chr1.phyloP100way.wigFix.gz"]
    publishers.files["phylop/md5sum.txt"] = (
        f"{_md5(phylop)}  chr1.phyloP100way.wigFix.gz\n".encode()
    )
    publishers.requests.clear()
    api.data.get(_params(library))
    assert "phylop_chr1" in _manifest(library)["databases"]
    # Only phyloP's checksum list and file were fetched again.
    assert _gets(publishers) == 2

    publishers.requests.clear()
    result = api.data.get(_params(library))
    assert _gets(publishers) == 0
    assert "nothing to do" in result.text


@needs_fastvep
def test_1844_cancelled_revel_read_does_not_report_a_failed_build(
    publishers: RangeServer,
    library: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests.test_ref_acmg_data import _params

    cancel = api.CancelToken()
    streaming, release = threading.Event(), threading.Event()
    publishers.body_pause_timeout = None
    publishers.body_pauses["gnomad/chr1.vcf.bgz"] = (1, streaming, release)
    read = HTTPResponse.read

    def reset_on_cancel(response: HTTPResponse, amt: int | None = None) -> bytes:
        if getattr(response, "url", None) == publishers.url_for("revel.zip"):
            assert streaming.wait(30), "gnomAD never started streaming"
            cancel.cancel()
            raise OSError(10054, "Connection reset", None, 10054)
        return read(response, amt)

    monkeypatch.setattr(HTTPResponse, "read", reset_on_cancel)
    gc.collect()
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            result = api.data.get(
                _params(library, threads=1), cancel=cancel, check=False
            )
            gc.collect()
    finally:
        release.set()

    assert result.status == "cancelled"
    assert "revel failed" not in caplog.text
    assert not [w.message for w in caught if issubclass(w.category, ResourceWarning)]


def test_1760_stream_reduced_cancels_stalled_http_stream(
    _http_publisher: RangeServer, tmp_path: Path
) -> None:
    cancel = threading.Event()
    streaming, release, disconnected = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    _http_publisher.files["gnomad/stalled.vcf.bgz"] = b"#" * 100
    # Neither side may time out before a delayed stream starts: only client
    # cancellation (or the explicit cleanup below) should end this stall.
    _http_publisher.body_pause_timeout = None
    _http_publisher.body_pauses["gnomad/stalled.vcf.bgz"] = (1, streaming, release)
    _http_publisher.body_disconnects["gnomad/stalled.vcf.bgz"] = disconnected

    def trigger_cancel() -> None:
        streaming.wait()
        cancel.set()

    canceller = threading.Thread(target=trigger_cancel, daemon=True)
    canceller.start()
    try:
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with pytest.raises(WGSExtractError, match="Cancelled"):
                stream_reduced(
                    _http_publisher.url_for("gnomad/stalled.vcf.bgz"),
                    100,
                    tmp_path / "out.vcf.gz",
                    cancel,
                    attempts=1,
                )
            gc.collect()
        # Observe the real client disconnect before cleanup releases the server.
        assert disconnected.wait(5), "cancellation left the HTTP stream open"
    finally:
        release.set()
        streaming.set()  # Unblock the canceller even if no request started.
        canceller.join(timeout=5)
        assert not canceller.is_alive(), "cancellation thread did not stop"

    assert not [w.message for w in caught if issubclass(w.category, ResourceWarning)]


def test_1844_build_prefers_cancellation_over_transfer_failure(
    _http_publisher: RangeServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from wgsextract_cli.core.operation_signals import Cancelled

    cancel = threading.Event()
    checksums_url = _http_publisher.url_for("ensembl/CHECKSUMS")
    read = HTTPResponse.read

    def reset_on_cancel(response: HTTPResponse, amt: int | None = None) -> bytes:
        if getattr(response, "url", None) == checksums_url:
            cancel.set()
            raise OSError(10054, "Connection reset", None, 10054)
        return read(response, amt)

    monkeypatch.setattr(HTTPResponse, "read", reset_on_cancel)
    plan = Plan(
        reflib=tmp_path / "ref",
        sa_dir=tmp_path / "sa",
        release="114",
        chromosomes=["chr1"],
        spliceai=None,
        steps=[Step("gff3", "gff3")],
    )
    with pytest.raises(Cancelled):
        build(plan, workers=1, cancel=cancel, on_output=lambda _path: None)
    assert "gff3 failed" not in caplog.text


@pytest.mark.parametrize("spawn_failure", [True, False])
def test_3157_spliceai_cut_reaps_producer_on_compressor_failure(
    tmp_path, monkeypatch, spawn_failure
):
    import subprocess
    import sys
    from types import SimpleNamespace

    from wgsextract_cli.core import _acmg_data_build as module

    producer = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.PIPE,
    )
    compressor = SimpleNamespace()

    def launch(argv, **kwargs):
        if argv[0] == "tabix":
            return producer
        if spawn_failure:
            raise OSError("compressor cannot start")
        return compressor

    monkeypatch.setattr(module, "popen", launch)
    monkeypatch.setattr(module, "tabix_contigs", lambda path: ["chr1"])
    monkeypatch.setattr(module, "wait_with_cancel", lambda proc, cancel: False)
    builder = SimpleNamespace(
        spliceai=tmp_path / "input.vcf.gz", staging=tmp_path, cancel=None
    )
    step = SimpleNamespace(chromosome="chr1", name="cut")
    try:
        with pytest.raises((OSError, WGSExtractError)):
            module._Build.step_spliceai(builder, step)
        assert producer.poll() is not None
        assert producer.stdout.closed
    finally:
        producer.kill()
        producer.wait()
        producer.stdout.close()


@pytest.fixture
def gnomad_stream(tmp_path):
    from wgsextract_cli.core.utils import run_command

    plain = (
        b"##fileformat=VCFv4.2\n##contig=<ID=chr1,length=20>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        b"chr1\t1\t.\tA\tC\t.\tPASS\t.\n"
    )
    source = tmp_path / "fixture.vcf"
    source.write_bytes(plain)
    bgzf = tmp_path / "fixture.vcf.gz"
    with bgzf.open("wb") as output:
        run_command(["bgzip", "-c", str(source)], stdout=output)
    return plain, bgzf.read_bytes()


@pytest.mark.parametrize("get_length", [False, True])
@pytest.mark.parametrize("checksum", ["valid", "invalid", "absent"])
def test_3157_gnomad_unknown_head_length_keeps_integrity_and_receipt(
    tmp_path, monkeypatch, get_length, checksum, gnomad_stream
):
    import base64
    import gzip
    import hashlib
    from types import SimpleNamespace

    from wgsextract_cli.core import _acmg_data_build as module

    plain, data = gnomad_stream
    digest = hashlib.md5(data, usedforsecurity=False).digest()
    begin = HTTPResponse.begin

    def without_length(response):
        begin(response)
        if response._method == "HEAD" or not get_length:
            del response.headers["Content-Length"]
            if response._method != "HEAD":
                response.length = None

    monkeypatch.setattr(HTTPResponse, "begin", without_length)
    regions = dict.fromkeys(module.REGION_FLAGS, "track")
    monkeypatch.setattr(module, "region_tracks", lambda *args: regions)
    monkeypatch.setattr(module, "add_region_flags", lambda path, *args: path)
    receipts = []
    built = []
    builder = SimpleNamespace(
        plan=SimpleNamespace(sa_dir=tmp_path),
        manifest={"databases": {}},
        staging=tmp_path,
        cancel=None,
        record_source=lambda *args: receipts.append(args[-1]),
        database=lambda step, path, **kwargs: built.append(path),
    )
    with serving(files={"input.vcf": data}) as server:
        if checksum != "absent":
            value = digest if checksum == "valid" else b"\x00" * 16
            server.headers["input.vcf"] = {
                "x-goog-hash": "md5=" + base64.b64encode(value).decode()
            }
        monkeypatch.setattr(
            module, "source_url", lambda *args: server.url_for("input.vcf")
        )
        step = Step("gnomad_chr1", "gnomad", chromosome="chr1")
        if checksum == "invalid":
            with pytest.raises(WGSExtractError, match="didn't match the MD5"):
                module._Build.step_gnomad(builder, step)
            assert not receipts and not built
            assert not (tmp_path / "gnomad_chr1.vcf.gz").exists()
        else:
            module._Build.step_gnomad(builder, step)
            assert receipts[0]["bytes"] == len(data)
            assert receipts[0]["md5"] == digest.hex()
            assert receipts[0]["verified"] == (
                f"MD5 {digest.hex()}" if checksum == "valid" else "none published"
            )
            with gzip.open(built[0], "rb") as stream:
                assert stream.read().splitlines()[-1] == plain.splitlines()[-1]


@pytest.fixture
def retry_delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record stream retry backoff without replacing other modules' clocks."""
    from types import SimpleNamespace

    from wgsextract_cli.core import _acmg_data_tools

    delays: list[float] = []
    monkeypatch.setattr(_acmg_data_tools, "time", SimpleNamespace(sleep=delays.append))
    return delays


@pytest.mark.parametrize("known_size", [False, True])
@pytest.mark.parametrize("range_kind", ["valid", "earlier", "short", "missing"])
def test_3157_gnomad_resume_requires_exact_remaining_range(
    tmp_path, monkeypatch, known_size, range_kind, retry_delays
):
    import hashlib

    data = (
        b"##fileformat=VCFv4.2\n##contig=<ID=chr1,length=20>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        b"chr1\t1\t.\tA\tC\t.\tPASS\t.\n"
    )
    read = HTTPResponse.read
    begin = HTTPResponse.begin
    reads = 0

    def interrupt(response, amount=None):
        nonlocal reads
        if response.status == 200:
            reads += 1
            if reads == 2:
                raise ConnectionError("interrupted initial response")
            amount = 32
        return read(response, amount)

    def headers(response):
        begin(response)
        del response.headers["Content-Length"]
        if response.status == 206 and range_kind != "valid":
            del response.headers["Content-Range"]
            if range_kind == "earlier":
                response.headers["Content-Range"] = (
                    f"bytes 0-{len(data) - 33}/{len(data)}"
                )
            elif range_kind == "short":
                response.headers["Content-Range"] = (
                    f"bytes 32-{len(data) - 2}/{len(data)}"
                )

    monkeypatch.setattr(HTTPResponse, "read", interrupt)
    monkeypatch.setattr(HTTPResponse, "begin", headers)
    dest = tmp_path / "reduced.vcf.gz"
    with serving(files={"input.vcf": data}) as server:
        args = (
            server.url_for("input.vcf"),
            len(data) if known_size else None,
            dest,
            None,
        )
        if range_kind == "valid":
            assert stream_reduced(*args) == (
                hashlib.md5(data, usedforsecurity=False).hexdigest(),
                len(data),
            )
            assert dest.is_file()
        else:
            with pytest.raises(WGSExtractError, match="Content-Range"):
                stream_reduced(*args)
            assert not dest.exists()
        assert ("GET", "bytes=32-") in server.requests
    assert retry_delays == [2]


@pytest.mark.parametrize(
    "body_kind", ["complete", "block_boundary", "mid_block", "plain"]
)
def test_3157_unknown_length_stream_requires_independent_completion_proof(
    tmp_path, monkeypatch, gnomad_stream, body_kind, retry_delays
):
    plain, bgzf = gnomad_stream
    bodies = {
        "complete": bgzf,
        "block_boundary": bgzf[:-28],
        "mid_block": bgzf[: (len(bgzf) - 28) // 2],
        "plain": plain,
    }
    data = bodies[body_kind]
    begin = HTTPResponse.begin

    def without_length(response):
        begin(response)
        del response.headers["Content-Length"]
        response.length = None

    monkeypatch.setattr(HTTPResponse, "begin", without_length)
    dest = tmp_path / "reduced.vcf.gz"
    with serving(files={"input.vcf.gz": data}) as server:
        args = (server.url_for("input.vcf.gz"), None, dest, None)
        if body_kind == "complete":
            stream_reduced(*args, attempts=2)
            assert dest.is_file()
            assert server.requests == [("GET", None)]
        else:
            with pytest.raises(WGSExtractError):
                stream_reduced(*args, attempts=2)
            assert not dest.exists()
            assert ("GET", f"bytes={len(data)}-") in server.requests
    assert retry_delays == ([] if body_kind == "complete" else [2])


def test_3157_unknown_length_plain_stream_accepts_matching_checksum(
    tmp_path, monkeypatch, gnomad_stream
):
    import hashlib

    plain, _ = gnomad_stream
    digest = hashlib.md5(plain, usedforsecurity=False).hexdigest()
    begin = HTTPResponse.begin

    def without_length(response):
        begin(response)
        del response.headers["Content-Length"]
        response.length = None

    monkeypatch.setattr(HTTPResponse, "begin", without_length)
    with serving(files={"input.vcf": plain}) as server:
        assert stream_reduced(
            server.url_for("input.vcf"),
            None,
            tmp_path / "reduced.vcf.gz",
            None,
            expected_md5=digest,
        ) == (digest, len(plain))
        assert server.requests == [("GET", None)]


def test_3157_unknown_length_block_boundary_cut_resumes_with_strict_total(
    tmp_path, monkeypatch, gnomad_stream, retry_delays
):
    import hashlib

    _, bgzf = gnomad_stream
    boundary = len(bgzf) - 28
    begin, read = HTTPResponse.begin, HTTPResponse.read
    done = 0

    def without_length(response):
        begin(response)
        del response.headers["Content-Length"]
        response.length = None

    def cut(response, amount=None):
        nonlocal done
        if response.status == 200:
            if done == boundary:
                return b""
            chunk = read(response, boundary - done)
            done += len(chunk)
            return chunk
        return read(response, amount)

    monkeypatch.setattr(HTTPResponse, "begin", without_length)
    monkeypatch.setattr(HTTPResponse, "read", cut)
    with serving(files={"input.vcf.gz": bgzf}) as server:
        assert stream_reduced(
            server.url_for("input.vcf.gz"), None, tmp_path / "reduced.vcf.gz", None
        ) == (hashlib.md5(bgzf, usedforsecurity=False).hexdigest(), len(bgzf))
        assert server.requests == [("GET", None), ("GET", f"bytes={boundary}-")]
    assert retry_delays == [2]
