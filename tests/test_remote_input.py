"""Byte ranges of a remote CRAM (#655): the unplaced reads' containers of
a CRAM read over https are copied by range, and must arrive whole."""

import io
import os

import pytest

from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.http_server import serving
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.remote_input import (
    check_url,
    copy_range,
    fetch_index,
    remote_file,
)
from wgsextract_cli.core.utils import WGSExtractError


@pytest.mark.parametrize("length", ["not-a-number", "-1"])
def test_1210_malformed_content_length_reports_remote_file_error(length):
    with serving(b"bytes") as srv:
        srv.headers["sample.bam"] = {"Content-Length": length}
        url = srv.url_for("sample.bam")

        with pytest.raises(WGSExtractError, match="Content-Length") as failure:
            remote_file(url)

    assert srv.url_for("sample.bam") in str(failure.value)


def test_1741_index_fetch_refuses_signed_input_before_contact(tmp_path):
    with serving() as srv:
        url = srv.url_for("sample.bam") + "?sig=fixture-signature"
        with pytest.raises(WGSExtractError, match="public") as failure:
            fetch_index(url, tmp_path)
        assert "fixture-signature" not in str(failure.value)
        assert not srv.requests


def test_1741_head_and_index_fetch_follow_public_redirects(tmp_path):
    with serving() as entry, serving(b"fixture") as target:
        entry.redirects["sample.bam"] = target.url_for("sample.bam")
        entry.redirects["sample.bam.bai"] = target.url_for("sample.bam.bai")
        target.files.update({"sample.bam": b"alignment", "sample.bam.bai": b"index"})
        url = entry.url_for("sample.bam")
        assert remote_file(url).size == len(b"alignment")
        fetch_index(url, tmp_path)
        assert (tmp_path / ".sample.bam.bai").read_bytes() == b"index"
        assert [(method, path) for method, path, _ in target.raw_requests] == [
            ("HEAD", target.prefix + "sample.bam"),
            ("GET", target.prefix + "sample.bam.bai"),
        ]


def test_1210_clearing_tool_caches_rechecks_samtools_url_support(tmp_path, monkeypatch):
    require_bare_name_fakes()
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    python_tool(tmp_path, "samtools", "print('libcurl=no')")
    clear_tool_caches()
    try:
        with pytest.raises(WGSExtractError, match="libcurl"):
            check_url("https://example.org/sample.bam")

        python_tool(tmp_path, "samtools", "print('libcurl=yes')")
        clear_tool_caches()
        check_url("https://example.org/sample.bam")
    finally:
        clear_tool_caches()


DATA = bytes(range(256)) * 4096


@pytest.mark.parametrize("end", [None, 300_000])
def test_a_range_is_copied_whole(end):
    with serving(DATA) as server:
        output = io.BytesIO()
        copy_range(server.url, 1000, end, output)
    assert output.getvalue() == DATA[1000:end]


def test_a_range_cut_short_fails():
    """#655 review: a body cut off mid-transfer was accepted, losing the
    unplaced reads after the cut."""
    with serving(DATA) as server:
        server.drop_starts = {1000}
        with pytest.raises(WGSExtractError):
            copy_range(server.url, 1000, None, io.BytesIO())


def test_a_server_ignoring_the_range_fails():
    with serving(DATA) as server:
        server.ignore_ranges = True
        with pytest.raises(WGSExtractError, match="range"):
            copy_range(server.url, 1000, None, io.BytesIO())


def test_3157_short_index_is_not_published(tmp_path):
    with serving(b"x" * 100) as server:
        server.drop_paths.add("sample.bam.bai")
        with pytest.raises(WGSExtractError):
            fetch_index(server.url_for("sample.bam"), tmp_path)
    assert not (tmp_path / ".sample.bam.bai").exists()


def test_3157_impossible_content_range_is_rejected():
    from wgsextract_cli.core.remote_input import _content_range

    assert _content_range("bytes 0-199/150") is None
    assert _content_range("bytes 0-149/150") == (0, 149, 150)


def test_3157_chunked_index_ignores_inapplicable_content_length(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from http.client import HTTPResponse

    from wgsextract_cli.core import cancellable_http

    class ResponseSocket:
        def makefile(self, mode):
            return io.BytesIO(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                b"Content-Length: 100\r\n\r\n3\r\nbai\r\n0\r\n\r\n"
            )

    @contextmanager
    def response(*args, **kwargs):
        with HTTPResponse(ResponseSocket()) as reply:
            reply.begin()
            yield reply

    monkeypatch.setattr(cancellable_http, "http_response", response)
    downloaded = fetch_index("https://example.org/sample.bam", tmp_path)
    assert downloaded == str(tmp_path / ".sample.bam.bai")
    assert (tmp_path / ".sample.bam.bai").read_bytes() == b"bai"
