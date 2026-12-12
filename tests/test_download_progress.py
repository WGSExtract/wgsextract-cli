from __future__ import annotations

import io
import logging

import pytest

from wgsextract_cli.core import download_progress
from wgsextract_cli.core.download_progress import (
    DownloadCancelled,
    PercentProgressLogger,
    copy_response_to_file,
    require_http_url,
)
from wgsextract_cli.core.execution_context import bound


@pytest.mark.parametrize("resource_size", [150, None])
def test_2001_resumed_transfer_reports_bytes_and_does_not_guess_total(
    resource_size,
):
    events = []
    response = FakeDownloadResponse(
        b"x" * 100, 100, content_range=f"bytes 50-149/{resource_size or '*'}"
    )
    with bound(progress=events.append):
        copy_response_to_file(
            response, io.BytesIO(), initial_size=50, resource_size=resource_size
        )
    assert events[0].bytes_done == 50 and events[0].eta_s is None
    assert events[-1].bytes_done == 150
    if resource_size is None:
        assert events[-1].bytes_total is events[-1].fraction is events[-1].eta_s is None
    else:
        assert events[-1].bytes_total == 150 and events[-1].fraction == 1


class FakeDownloadResponse:
    def __init__(
        self, payload: bytes, content_length: int | None, *, content_range: str = ""
    ) -> None:
        self._payload = io.BytesIO(payload)
        self._headers = {}
        if content_length is not None:
            self._headers["Content-Length"] = str(content_length)
        if content_range:
            self._headers["Content-Range"] = content_range

    def read(self, size: int = -1) -> bytes:
        return self._payload.read(size)

    def info(self) -> dict[str, str]:
        return self._headers


class CancelAfterFirstCheck:
    def __init__(self) -> None:
        self._checks = 0

    def is_set(self) -> bool:
        self._checks += 1
        return self._checks > 1


def test_copy_response_to_file_logs_newline_progress_every_ten_percent(caplog):
    response = FakeDownloadResponse(b"x" * 100, 100)
    output = io.BytesIO()

    caplog.set_level(logging.INFO)
    copy_response_to_file(
        response,
        output,
        progress_label="reference.fa.gz",
        chunk_size=10,
    )

    messages = [record.getMessage() for record in caplog.records]
    assert output.getvalue() == b"x" * 100
    assert any("reference.fa.gz download progress: 10%" in msg for msg in messages)
    assert any("reference.fa.gz download progress: 100%" in msg for msg in messages)


def test_copy_response_to_file_logs_unknown_size_progress(caplog):
    response = FakeDownloadResponse(b"x" * 100, None)
    output = io.BytesIO()

    caplog.set_level(logging.INFO)
    copy_response_to_file(
        response,
        output,
        progress_label="dataset.zip",
        chunk_size=50,
    )

    messages = [record.getMessage() for record in caplog.records]
    assert output.getvalue() == b"x" * 100
    assert any(
        "dataset.zip download progress: 50 B downloaded" in msg for msg in messages
    )
    assert any(
        "dataset.zip download complete: 100 B downloaded" in msg for msg in messages
    )


def test_progress_logger_rejects_invalid_step_percent():
    with pytest.raises(ValueError, match="step_percent"):
        PercentProgressLogger(step_percent=0)


def test_copy_response_to_file_rejects_invalid_chunk_size():
    response = FakeDownloadResponse(b"x" * 100, 100)
    output = io.BytesIO()

    with pytest.raises(ValueError, match="chunk_size"):
        copy_response_to_file(response, output, chunk_size=0)


def test_copy_response_to_file_raises_when_cancelled_after_partial_write():
    response = FakeDownloadResponse(b"x" * 100, 100)
    output = io.BytesIO()

    with pytest.raises(DownloadCancelled):
        copy_response_to_file(
            response,
            output,
            cancel_event=CancelAfterFirstCheck(),
            chunk_size=10,
        )

    assert output.getvalue() == b"x" * 10


def test_2661_copy_response_to_file_reports_first_partial_chunk_before_throttle_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = iter([10.0, 10.05, 10.10, 10.60, 10.65, 10.70])
    monkeypatch.setattr(download_progress.time, "monotonic", lambda: next(clock))

    cancelled_events = []
    with (
        bound(progress=cancelled_events.append),
        pytest.raises(DownloadCancelled),
    ):
        copy_response_to_file(
            FakeDownloadResponse(b"x" * 30, 30),
            io.BytesIO(),
            cancel_event=CancelAfterFirstCheck(),
            chunk_size=10,
        )
    assert [event.bytes_done for event in cancelled_events] == [0, 10]

    clock = iter([20.0, 20.05, 20.10, 20.60, 20.65, 20.70])
    completed_events = []
    with bound(progress=completed_events.append):
        copy_response_to_file(
            FakeDownloadResponse(b"x" * 40, 40),
            io.BytesIO(),
            chunk_size=10,
        )
    assert [event.bytes_done for event in completed_events] == [0, 10, 30, 40]

    clock = iter([30.0, 30.05, 30.10])
    single_chunk_events = []
    with bound(progress=single_chunk_events.append):
        copy_response_to_file(
            FakeDownloadResponse(b"x" * 10, 10),
            io.BytesIO(),
            chunk_size=10,
        )
    assert [event.bytes_done for event in single_chunk_events] == [0, 10]


def test_require_http_url_rejects_non_network_schemes():
    with pytest.raises(ValueError, match="Unsupported download URL scheme"):
        require_http_url("file:///tmp/reference.fa.gz")
