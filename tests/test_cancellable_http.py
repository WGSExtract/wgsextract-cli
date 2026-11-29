"""Verify the download redirect policy against loopback servers."""

import threading
from urllib.error import URLError
from urllib.request import Request

import pytest

from tests.http_server import serving
from wgsextract_cli.core.cancellable_http import cancellable_http, open_http
from wgsextract_cli.core.ref_library.downloads import download_file


@pytest.mark.parametrize("cancellable", [False, True])
def test_1712_cross_origin_redirect_keeps_ranges_but_not_credentials(cancellable):
    with serving() as source, serving(b"0123456789extra") as target:
        source.redirects["file.bin"] = source.url_for("same-origin")
        source.redirects["same-origin"] = target.url
        request = Request(
            source.url_for("file.bin"),
            headers={
                "Authorization": "Bearer test-token",
                "Cookie": "test-cookie=1",
                "Range": "bytes=0-9",
            },
        )
        response_cm = (
            cancellable_http(request, timeout=5, cancel=threading.Event())
            if cancellable
            else open_http(request, timeout=5)
        )
        with response_cm as response:
            assert response.read() == b"0123456789"

        assert source.raw_requests[-1][2]["Authorization"] == "Bearer test-token"
        received = {
            key.lower(): value for key, value in target.raw_requests[-1][2].items()
        }
        assert "authorization" not in received
        assert "cookie" not in received


def test_1712_release_metadata_does_not_follow_cross_origin_redirect():
    with serving() as source, serving(b'{"assets": []}') as target:
        source.redirects["file.bin"] = target.url
        with pytest.raises(URLError, match="cross-origin"):
            open_http(source.url_for("file.bin"), timeout=5, allow_cross_origin=False)
        assert not target.requests


def test_1712_download_rejects_non_http_redirect(tmp_path):
    with serving(b"unexpected response") as source:
        source.redirects["file.bin"] = source.url.replace("http://", "ftp://", 1)
        dest = tmp_path / "asset"
        assert not download_file(source.url_for("file.bin"), str(dest), use_cache=False)
        assert not dest.exists()
