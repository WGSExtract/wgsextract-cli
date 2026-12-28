"""#1225: an interrupted download resumes only the version of the file it
started, against a real local HTTP server. Nothing here reaches the network."""

import hashlib
import json
import os

import pytest

from tests.http_server import RangeServer
from tests.online_only_helpers import _forbid_reads, _offline
from tests.test_online_only_files_remaining import _write_download_manifest
from wgsextract_cli.core import download_progress
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.execution_context import bound
from wgsextract_cli.core.ref_library import downloads, segmented
from wgsextract_cli.core.ref_library.segmented import ranged_revision

DATA = os.urandom(600_000)


@pytest.fixture
def server(monkeypatch):
    """One-connection downloads (no GitHub lookup, no sleeping)."""
    srv = RangeServer(DATA)
    monkeypatch.setattr(
        downloads, "resolve_github_release_asset_sha256", lambda u, **kwargs: None
    )
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)
    yield srv
    srv.close()


@pytest.fixture
def segmented_server(server, monkeypatch):
    """Ranged downloads in 1000-byte pieces, one attempt each."""
    server.data = DATA[:10_000]
    monkeypatch.setattr(download_progress, "SEGMENTED_SIZE_PROBES_ENABLED", True)
    monkeypatch.setattr(segmented, "ranged_revision", ranged_revision)
    monkeypatch.setattr(segmented, "SEGMENTED_MIN_SIZE", 1)
    monkeypatch.setattr(segmented, "SEGMENT_SIZE", 1000)
    monkeypatch.setattr(segmented, "ATTEMPTS", 1)
    return server


# #1225: a partial was resumed by its URL alone, so a file replaced at that URL
# by same-sized bytes was installed as the old version's head and the new one's
# tail. Same size: only the version tells the two apart.
NEW = os.urandom(len(DATA))


def _validators(server: RangeServer, kind: str) -> None:
    server.etags = kind.startswith("etag")
    server.dates = kind == "date"
    server.ignore_if_range = kind == "etag, If-Range ignored"


@pytest.mark.parametrize("kind", ["etag", "date", "etag, If-Range ignored", "none"])
def test_1225_a_resume_after_the_file_changed_installs_only_the_new_version(
    server, tmp_path, kind
):
    _validators(server, kind)
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    server.data = NEW

    assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == NEW


def test_1225_a_weak_etag_on_a_resumed_reply_shows_the_file_changed(server, tmp_path):
    """A server ignoring If-Range answers with the new version's weak ETag:
    it can't vouch for a match, but it does show a change."""
    _validators(server, "etag, If-Range ignored")
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    server.data, server.weak_etags = NEW, True

    assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == NEW


@pytest.mark.parametrize("skew", [0, 2])
def test_1225_a_last_modified_as_recent_as_the_reply_is_no_validator(
    server, tmp_path, skew
):
    """Two versions share a modification second, even if a proxy is ahead."""
    _validators(server, "date")
    server.fixed_date = f"Sun, 22 Nov 2026 03:00:{skew:02d} GMT"
    if skew:
        server.dates = False
        server.headers["hs38.fa.gz"] = {
            "Last-Modified": "Sun, 22 Nov 2026 03:00:00 GMT"
        }
        server.ignore_if_range = True
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    server.data = NEW

    assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == NEW


def test_legacy_modified_date_without_original_response_date_cannot_resume():
    revision = segmented.Revision.from_json(
        {"size": 100, "last_modified": "Sun, 22 Nov 2026 03:00:00 GMT"}
    )
    assert revision is None or not revision.validator


@pytest.mark.parametrize("bare_416", [False, True])
def test_1225_a_partial_as_long_as_a_shorter_new_version_is_not_taken_as_done(
    server, tmp_path, bare_416
):
    """The old version stopped where the new, shorter one ends: the server,
    ignoring If-Range, says the range starts past the end (416)."""
    _validators(server, "etag, If-Range ignored")
    server.bare_416 = bare_416
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    server.data = new = NEW[: len(DATA) // 2]

    assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == new


@pytest.mark.parametrize("kind", ["etag", "date"])
def test_1225_an_unchanged_file_still_resumes_where_it_stopped(server, tmp_path, kind):
    _validators(server, kind)
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])

    assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == DATA
    assert server.gets() == [f"bytes={len(DATA) // 2}-"]


def test_download_file_reports_online_only_partial_at_commit(
    server, tmp_path, monkeypatch
):
    dest = tmp_path / "asset.bin"
    partial = tmp_path / "asset.bin.partial"
    server.etags = True
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    with monkeypatch.context() as patch, bound(server_job=True):
        attempts: list[str] | None = None

        def received(count, total, rate):
            nonlocal attempts
            if count == len(DATA) and attempts is None:
                # The partial is now complete but commit has not opened it.
                _offline(patch, partial)
                attempts = _forbid_reads(patch, {partial})

        with pytest.raises(OnlineOnlyError, match="Make .*asset.bin.partial available"):
            downloads.download_file(server.url, str(dest), received)
        assert attempts == []
    assert not dest.exists()
    assert partial.read_bytes() == DATA


def test_download_file_reports_online_only_receipt_before_resuming(
    server, tmp_path, monkeypatch
):
    dest = tmp_path / "asset.bin"
    dest.write_bytes(DATA)
    receipt = _write_download_manifest(dest)
    _offline(monkeypatch, receipt)
    attempts = _forbid_reads(monkeypatch, {receipt})
    with (
        bound(server_job=True),
        pytest.raises(OnlineOnlyError, match="Make .* available"),
    ):
        downloads.download_file(server.url, str(dest))
    assert attempts == []
    assert server.gets() == []
    assert dest.read_bytes() == DATA


def test_2001_content_range_gives_resumed_progress_without_content_length(
    server, tmp_path
):
    server.etags = server.close_delimited_ranges = True
    dest = tmp_path / "hs38.fa.gz"
    halfway = len(DATA) // 2
    server.leave_partial(server.url, dest, DATA[:halfway])
    events = []
    with bound(progress=events.append):
        assert downloads.download_file(server.url, str(dest))

    assert dest.read_bytes() == DATA
    assert (events[0].bytes_done, events[0].bytes_total) == (halfway, len(DATA))
    assert events[0].fraction == 0.5
    assert events[-1].fraction == 1


@pytest.mark.parametrize("changed", [False, True])
def test_1225_without_validators_only_a_pinned_checksum_allows_a_resume(
    server, tmp_path, monkeypatch, changed
):
    """Nothing names the version the partial came from, but a mix can't pass
    the checksum: it fails, leaving the installed file as it was."""
    _validators(server, "none")
    digest = hashlib.sha256(DATA).hexdigest()
    monkeypatch.setattr(
        downloads, "resolve_github_release_asset_sha256", lambda _, **kwargs: digest
    )
    dest = tmp_path / "hs38.fa.gz"
    server.leave_partial(server.url, dest, DATA[: len(DATA) // 2])
    dest.write_bytes(b"installed earlier")
    if changed:
        server.data = NEW

    assert downloads.download_file(server.url, str(dest)) is not changed

    assert dest.read_bytes() == (b"installed earlier" if changed else DATA)
    assert server.gets() == [f"bytes={len(DATA) // 2}-"]


@pytest.mark.parametrize("kind", ["etag", "date", "etag, If-Range ignored"])
def test_1225_a_segmented_resume_after_the_file_changed_installs_only_the_new_version(
    segmented_server, tmp_path, kind
):
    srv = segmented_server
    _validators(srv, kind)
    srv.drop_starts = {5000}
    dest = tmp_path / "hs38.fa.gz"
    assert not downloads.download_file(srv.url, str(dest))
    srv.drop_starts = set()
    srv.data = new = NEW[: len(srv.data)]

    assert downloads.download_file(srv.url, str(dest))

    assert dest.read_bytes() == new


def test_1225_a_file_that_changes_between_pieces_is_never_installed(
    segmented_server, tmp_path
):
    """The size probe fails, so the pieces left are fetched by the version the
    first run recorded: the server's newer file is refused, not mixed in."""
    srv = segmented_server
    srv.etags = True
    srv.drop_starts = {5000}
    dest = tmp_path / "hs38.fa.gz"
    assert not downloads.download_file(srv.url, str(dest))
    srv.drop_starts = set()
    srv.data = new = NEW[: len(srv.data)]
    srv.head_status = 405

    assert not downloads.download_file(srv.url, str(dest))
    assert not dest.exists()

    srv.head_status = None
    assert downloads.download_file(srv.url, str(dest))
    assert dest.read_bytes() == new


def test_1225_an_unchanged_segmented_download_resumes_only_its_missing_pieces(
    segmented_server, tmp_path
):
    srv = segmented_server
    srv.dates = True
    srv.drop_starts = {5000}
    dest = tmp_path / "hs38.fa.gz"
    assert not downloads.download_file(srv.url, str(dest))
    state = json.loads(
        (tmp_path / "hs38.fa.gz.partial.segments").read_text(encoding="utf-8")
    )
    srv.drop_starts = set()
    srv.requests.clear()

    assert downloads.download_file(srv.url, str(dest))

    assert dest.read_bytes() == srv.data
    missing = [
        f"bytes={int(start) + count}-{int(start) + 999}"
        for start, count in state["received"].items()
        if count < 1000
    ]
    assert "bytes=5500-5999" in missing
    assert sorted(r for r in srv.gets() if r) == sorted(missing)
