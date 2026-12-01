"""ACMG data builds distinguish failed sources from a cancelled run."""

import gc
import threading
import warnings
from http.client import HTTPResponse
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_htslib
from tests.http_server import RangeServer
from tests.test_ref_acmg_data import _gets, _manifest, _md5, _params, needs_fastvep
from tests.test_ref_acmg_data import library as library
from tests.test_ref_acmg_data import publishers as publishers
from wgsextract_cli import api

pytestmark = [needs_htslib, needs_fastvep]


def test_a_failed_source_is_reported_and_a_rerun_builds_only_it(
    publishers: RangeServer, library: tuple[Path, Path]
) -> None:
    publishers.files["phylop/md5sum.txt"] = (
        b"0" * 32 + b"  chr1.phyloP100way.wigFix.gz\n"
    )

    with pytest.raises(api.CommandFailed, match="phylop_chr1"):
        api.ref.acmg_data(_params(library))
    built = _manifest(library)["databases"]
    assert "phylop_chr1" not in built and "gnomad_chr1" in built

    phylop = publishers.files["phylop/chr1.phyloP100way.wigFix.gz"]
    publishers.files["phylop/md5sum.txt"] = (
        f"{_md5(phylop)}  chr1.phyloP100way.wigFix.gz\n".encode()
    )
    publishers.requests.clear()
    api.ref.acmg_data(_params(library))
    assert "phylop_chr1" in _manifest(library)["databases"]
    # Only phyloP's checksum list and file were fetched again.
    assert _gets(publishers) == 2

    publishers.requests.clear()
    result = api.ref.acmg_data(_params(library))
    assert _gets(publishers) == 0
    assert "nothing to do" in result.text


def test_1844_cancelled_revel_read_does_not_report_a_failed_build(
    publishers: RangeServer,
    library: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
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
            result = api.ref.acmg_data(
                _params(library, threads=1), cancel=cancel, check=False
            )
            gc.collect()
    finally:
        release.set()

    assert result.status == "cancelled"
    assert "revel failed" not in caplog.text
    assert not [w.message for w in caught if issubclass(w.category, ResourceWarning)]
