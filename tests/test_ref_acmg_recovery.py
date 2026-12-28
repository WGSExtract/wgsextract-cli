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
