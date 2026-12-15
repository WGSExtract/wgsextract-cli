from __future__ import annotations

import io
import json
import logging
import threading
from dataclasses import asdict
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core import download_progress, operation_signals
from wgsextract_cli.core.download_progress import (
    DownloadCancelled,
    PercentProgressLogger,
    TransferRateTracker,
    copy_response_to_file,
    format_download_progress,
    format_transfer_rate,
    require_http_url,
)
from wgsextract_cli.core.execution_context import bound

_RESPONSES_SCHEMA = (
    Path(__file__).resolve().parents[1]
    / "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json"
)


@cache
def _contract_schema_doc() -> dict[str, Any]:
    return json.loads(_RESPONSES_SCHEMA.read_text(encoding="utf-8"))


@cache
def _contract_validator(name: str) -> Any:
    from jsonschema import Draft202012Validator

    return Draft202012Validator({**_contract_schema_doc(), "$ref": f"#/$defs/{name}"})


def _validate_server_contract(value: object, name: str) -> None:
    _contract_validator(name).validate(value)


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


def test_transfer_rate_tracker_excludes_resumed_bytes_and_initial_burst():
    resumed = 500_000_000  # 500 MB already on disk
    tracker = TransferRateTracker(initial_bytes=resumed, started_at=100.0)

    # Initial 0ms tick and sub-0.25s ticks never report bogus Infinity/0 B/s.
    assert tracker.update(resumed, now=100.0) is None
    assert tracker.update(resumed + 250_000, now=100.10) is None
    assert tracker.update(resumed, now=100.50) is None

    # Steady 10 MB/s over freshly transferred bytes ignores the 500 MB resumed prefix.
    rate_1 = tracker.update(resumed + 5_000_000, now=100.50)
    assert rate_1 == pytest.approx(10_000_000.0, rel=1e-6)
    rate_2 = tracker.update(resumed + 10_000_000, now=101.00)
    assert rate_2 == pytest.approx(10_000_000.0, rel=1e-6)


def test_transfer_rate_tracker_smooths_rate_changes_over_sliding_window():
    tracker = TransferRateTracker(
        initial_bytes=0, started_at=0.0, window_seconds=4.0, ema_alpha=0.5
    )
    # 4 seconds at 10 MB/s
    for second in range(1, 5):
        rate = tracker.update(second * 10_000_000, now=float(second))
        assert rate == pytest.approx(10_000_000.0, rel=1e-6)

    # Speed jumps to 30 MB/s for the next 4 seconds; EMA moves smoothly toward 30 MB/s.
    rates = []
    for offset in range(1, 5):
        total = 40_000_000 + offset * 30_000_000
        rate = tracker.update(total, now=float(4 + offset))
        assert rate is not None
        rates.append(rate)
    assert rates[0] > 10_000_000.0
    assert rates[0] < rates[-1] <= 30_000_000.0
    assert rates[-1] > 25_000_000.0


@pytest.mark.parametrize(
    ("rate", "expected"),
    [
        (0.0, "0 B/s"),
        (-10.0, "0 B/s"),
        (float("nan"), "0 B/s"),
        (float("inf"), "0 B/s"),
        (512.0, "512 B/s"),
        (1_500.0, "1.5 KB/s"),
        (42_300_000.0, "42.3 MB/s"),
        (1_250_000_000.0, "1.2 GB/s"),
        (2_500_000_000_000.0, "2.5 TB/s"),
    ],
)
def test_format_transfer_rate_across_units(rate: float, expected: str) -> None:
    assert format_transfer_rate(rate) == expected


def test_format_download_progress_includes_bytes_and_speed() -> None:
    assert (
        format_download_progress(
            512 * 1024 * 1024, 1024 * 1024 * 1024, 42_300_000.0, label="ref.fa.gz"
        )
        == "512.0 MiB / 1.0 GiB · 42.3 MB/s"
    )
    assert (
        format_download_progress(512 * 1024, None, 1_500_000.0)
        == "512.0 KiB · 1.5 MB/s"
    )
    assert format_download_progress(None, None, 42_300_000.0) == "42.3 MB/s"
    assert format_download_progress(None, None, None, label="ref.fa.gz") == "ref.fa.gz"
    assert format_download_progress(1024, 2048, 0.0) == "1.0 KiB / 2.0 KiB"


def test_copy_response_to_file_emits_smoothed_bytes_per_second_on_progress_events(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Start at t=10.0, three 1 MB chunks at 10.1 (sub-0.25s), 10.6, 11.1, finish at 11.1.
    clock = iter([10.0, 10.1, 10.6, 11.1, 11.1])
    monkeypatch.setattr(download_progress.time, "monotonic", lambda: next(clock))

    chunk = b"x" * 1_000_000
    response = FakeDownloadResponse(
        chunk * 3, len(chunk) * 3, content_range="bytes 500000000-502999999/503000000"
    )
    events = []
    caplog.set_level(logging.INFO)
    with bound(progress=events.append):
        copy_response_to_file(
            response,
            io.BytesIO(),
            initial_size=500_000_000,
            resource_size=503_000_000,
            progress_label="hs38.fa.gz",
            chunk_size=len(chunk),
        )

    # First two ticks (t=10.0 initial, t=10.1 < 0.25s) withhold bytes_per_second.
    assert events[0].bytes_per_second is None
    assert events[1].bytes_per_second is None
    # Ticks at t=10.6 (2 MB in 0.6s -> ~3.33 MB/s) and t=11.1 (3 MB in 1.1s -> ~2.73 MB/s)
    # reflect only the newly transferred bytes, never the 500 MB resumed prefix.
    measured = [event for event in events if event.bytes_per_second is not None]
    assert len(measured) >= 2
    for event in measured:
        assert 2_000_000.0 <= event.bytes_per_second <= 4_000_000.0
        serialized = {k: v for k, v in asdict(event).items() if v is not None}
        assert serialized["bytes_per_second"] == event.bytes_per_second
    assert any("MB/s" in record.getMessage() for record in caplog.records)


def test_transfer_rate_tracker_expires_rate_after_full_stalled_window() -> None:
    tracker = TransferRateTracker(
        initial_bytes=0, started_at=0.0, window_seconds=5.0, ema_alpha=0.35
    )
    for second in range(1, 6):
        rate = tracker.update(second * 10_000_000, now=float(second))
        assert rate == pytest.approx(10_000_000.0, rel=1e-6)

    # Partial quiet spell (< 5s) still smooths, then >= 5s with zero new bytes expires cleanly to None.
    assert tracker.update(50_000_000, now=9.0) is not None
    assert tracker.update(50_000_000, now=10.0) is None
    assert tracker.update(50_000_000, now=15.0) is None

    # Resuming after a stall seeds cleanly from the new transfer rate without pre-stall EMA bias.
    resumed = tracker.update(54_000_000, now=17.0)
    assert resumed == pytest.approx(2_000_000.0, rel=1e-6)


def test_copy_response_to_file_expires_rate_and_eta_while_read_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock_lock = threading.Lock()
    current_time = 10.0

    def fake_monotonic() -> float:
        with clock_lock:
            return current_time

    def advance_to(value: float) -> None:
        nonlocal current_time
        with clock_lock:
            current_time = value

    monkeypatch.setattr(download_progress.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(download_progress, "RATE_MIN_ELAPSED_SECONDS", 0.25)
    monkeypatch.setattr(download_progress, "RATE_WINDOW_SECONDS", 1.0)
    monkeypatch.setattr(download_progress, "STALL_CHECK_INTERVAL_SECONDS", 0.001)

    release_stall = threading.Event()
    saw_measured = threading.Event()
    saw_expired = threading.Event()
    events: list[operation_signals.ProgressEvent] = []

    def on_progress(event: operation_signals.ProgressEvent) -> None:
        events.append(event)
        if event.bytes_per_second is not None and event.eta_s is not None:
            saw_measured.set()
        elif (
            saw_measured.is_set()
            and event.bytes_per_second is None
            and event.eta_s is None
        ):
            saw_expired.set()
            release_stall.set()

    class StallingResponse:
        def __init__(self) -> None:
            self._step = 0

        def info(self) -> dict[str, str]:
            return {"Content-Length": "4000"}

        def read(self, size: int = -1) -> bytes:
            self._step += 1
            if self._step == 1:
                return b"a" * 1000
            if self._step == 2:
                advance_to(10.5)
                return b"b" * 1000
            if self._step == 3:
                assert saw_measured.is_set()
                # Advance past the stall window so the real watchdog expires rate + ETA while read() is blocked.
                advance_to(12.0)
                assert release_stall.wait(timeout=5.0), (
                    "stall watchdog never expired rate"
                )
                return b"c" * 2000
            return b""

    threads_before = set(threading.enumerate())
    output = io.BytesIO()
    with bound(progress=on_progress):
        copy_response_to_file(
            StallingResponse(),
            output,
            progress_label="stalled.fa.gz",
            chunk_size=1000,
        )

    assert output.getvalue() == (b"a" * 1000 + b"b" * 1000 + b"c" * 2000)
    assert saw_measured.is_set()
    assert saw_expired.is_set()
    # Stall expiry event happened mid-transfer while read() was blocked at 2000/4000 bytes.
    stalled_events = [
        event
        for event in events
        if event.bytes_done == 2000
        and event.bytes_per_second is None
        and event.eta_s is None
    ]
    assert stalled_events
    # Watchdog thread is always joined cleanly before returning.
    assert set(threading.enumerate()) <= threads_before


def test_worker_progress_frame_sanitizes_invalid_bytes_per_second_and_validates_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from jsonschema import ValidationError

    from wgsextract_cli.core.results import CommandResult
    from wgsextract_cli.server import worker as server_worker

    def fake_run(
        _params: object, *, progress: object, cancel: object, check: bool = False
    ) -> object:
        assert callable(progress)
        with bound(progress=progress):
            for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
                operation_signals.report(
                    "download",
                    "hs38.fa.gz",
                    0.25,
                    step="download:hs38.fa.gz",
                    bytes_done=250,
                    bytes_total=1000,
                    bytes_per_second=bad,
                )
            operation_signals.report(
                "download",
                "hs38.fa.gz",
                0.5,
                step="download:hs38.fa.gz",
                bytes_done=500,
                bytes_total=1000,
                bytes_per_second=42_300_000.0,
                eta_s=18.0,
            )
        return CommandResult("ref download")

    fake_op = type(
        "_FakeOp",
        (),
        {
            "name": "ref/download",
            "command": "ref download",
            "run": staticmethod(fake_run),
        },
    )()
    monkeypatch.setattr(
        "wgsextract_cli.server.job_invocation.recorded_invocation",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("wgsextract_cli.server.operations.find", lambda _name: fake_op)
    monkeypatch.setattr(
        "wgsextract_cli.server.operations.params_from_json",
        lambda _op, raw: raw,
    )
    monkeypatch.setattr(
        "wgsextract_cli.server.operations.resolved_fastq_outputs",
        lambda *_args, **_kwargs: (),
    )

    control_out = io.StringIO()
    exit_code = server_worker._run(
        {
            "op": "ref/download",
            "params": {},
            "allowed": [str(tmp_path)],
            "card": False,
        },
        io.StringIO(""),
        control_out,
    )
    assert exit_code == 0

    def forbid_non_standard_json(token: str) -> object:
        raise AssertionError(f"worker emitted invalid JSON token {token!r}")

    frames = [
        json.loads(line, parse_constant=forbid_non_standard_json)
        for line in control_out.getvalue().splitlines()
        if line.strip()
    ]
    downloads = [
        frame
        for frame in frames
        if frame.get("event") == "progress" and frame.get("stage") == "download"
    ]
    assert len(downloads) == 5
    for bad_frame in downloads[:4]:
        assert "bytes_per_second" not in bad_frame
    assert downloads[4]["bytes_per_second"] == 42_300_000.0

    # Every emitted progress frame conforms to the JobEvent contract (including minimum: 0).
    for seq, frame in enumerate(downloads, 1):
        event_payload = {
            "seq": seq,
            "type": "progress",
            "time": "2026-12-15T00:00:00+00:00",
            **{k: v for k, v in frame.items() if k != "event"},
        }
        _validate_server_contract(event_payload, "JobEvent")

    # Negative bytes_per_second is rejected by the regenerated JobProgress schema.
    with pytest.raises(ValidationError):
        _validate_server_contract(
            {"stage": "download", "bytes_per_second": -1.0}, "JobProgress"
        )
