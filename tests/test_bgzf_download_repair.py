"""Exercise repair through the shared downloader with real BGZF and HTTP."""

import gzip
import hashlib
import json
import logging
import os
import random
import shutil
import ssl
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_tools
from tests.http_server import RangeServer, serving
from tests.test_online_only_reference_checksums import _verify_with_consent
from wgsextract_cli.core import download_progress, execution_context
from wgsextract_cli.core.bgzf import ensure_bgzf, is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library import downloads, segmented
from wgsextract_cli.core.ref_library.bgzf_repair import repair_bgzf
from wgsextract_cli.core.ref_library.segmented import ranged_revision
from wgsextract_cli.core.utils import run_command

pytestmark = needs_tools("bgzip")

Panel = tuple[bytes, list[tuple[int, int]]]


@pytest.fixture(scope="module")
def _threaded_bgzf_fasta() -> tuple[str, bytes]:
    bases = "".join(random.Random(1722).choices("ACGT", k=200_000))
    fasta = (
        ">chrA\n"
        + "\n".join(bases[i : i + 80] for i in range(0, len(bases), 80))
        + "\n"
    ).encode()
    return bases, fasta


def _parse_bgzf_blocks(data: bytes) -> list[tuple[int, int]]:
    blocks: list[tuple[int, int]] = []
    start = 0
    while start < len(data):
        end = start + int.from_bytes(data[start + 16 : start + 18], "little") + 1
        blocks.append((start, end))
        start = end
    return blocks


@needs_tools("samtools")
@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
def test_1722_threaded_bgzf_preserves_bytes_and_fasta_index(
    tmp_path: Path, compressed: bool, _threaded_bgzf_fasta: tuple[str, bytes]
) -> None:
    bases, fasta = _threaded_bgzf_fasta
    payload = gzip.compress(fasta, compresslevel=1) if compressed else fasta
    extension = ".fa.gz" if compressed else ".fa"
    outputs = []
    for threads in (1, 2):
        source = tmp_path / f"ref-{threads}{extension}"
        source.write_bytes(payload)
        path = ensure_bgzf(str(source), threads=threads)
        assert path is not None
        assert is_bgzf(path)
        outputs.append(Path(path))
    serial, threaded = outputs
    assert serial.read_bytes() == threaded.read_bytes()
    assert gzip.decompress(threaded.read_bytes()) == fasta

    run_command(["samtools", "faidx", threaded])
    region = run_command(
        ["samtools", "faidx", threaded, "chrA:65000-66000"], capture_output=True
    )
    assert "".join(region.stdout.splitlines()[1:]) == bases[64_999:66_000]


@pytest.fixture(scope="module")
def _shared_bgzf_panel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "bgzf_download_repair")
    panel_path = cache_dir / "panel.bgz"
    if not panel_path.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(panel_path) + ".lock"):
            if not panel_path.is_file():
                bgzip = get_tool_path("bgzip")
                assert bgzip
                built = subprocess.run(
                    [bgzip, "-c"],
                    input=os.urandom(160_000),
                    capture_output=True,
                    check=True,
                ).stdout
                staging = panel_path.with_name(f"panel.{os.getpid()}.tmp")
                try:
                    staging.write_bytes(built)
                    staging.replace(panel_path)
                finally:
                    staging.unlink(missing_ok=True)
    return panel_path


@pytest.fixture
def bgzf_panel(_shared_bgzf_panel: Path, tmp_path: Path) -> Panel:
    local_panel = tmp_path / "bgzf-panel.bgz"
    shutil.copy2(_shared_bgzf_panel, local_panel)
    data = local_panel.read_bytes()
    return data, _parse_bgzf_blocks(data)


@pytest.fixture
def server(bgzf_panel: Panel) -> Iterator[RangeServer]:
    with serving(bgzf_panel[0]) as srv:
        srv.etags = True
        yield srv


def _flip_bytes(start: int, body: bytes, *positions: int) -> bytes:
    damaged = bytearray(body)
    for pos in positions:
        if start <= pos < start + len(body):
            damaged[pos - start] ^= 1
    return bytes(damaged)


@pytest.mark.parametrize("kind", ["urllib", "segmented"])
def test_1619_repairs_only_damaged_bgzf_blocks(
    server: RangeServer,
    bgzf_panel: Panel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    segment = 100_000
    if kind == "segmented":
        monkeypatch.setattr(download_progress, "SEGMENTED_SIZE_PROBES_ENABLED", True)
        monkeypatch.setattr(segmented, "ranged_revision", ranged_revision)
        monkeypatch.setattr(segmented, "SEGMENTED_MIN_SIZE", 1)
        monkeypatch.setattr(segmented, "SEGMENT_SIZE", segment)

    data, (_, (first, first_end), (second, second_end), *_) = bgzf_panel
    failed_once = False

    def corrupt(start: int, body: bytes) -> bytes:
        nonlocal failed_once
        if start not in {first, second}:
            # The initial full file or segments damage one CRC and one header.
            return _flip_bytes(start, body, first_end - 8, second)
        if start == first and not failed_once:
            failed_once = True
            return _flip_bytes(start, body, first_end - 8)
        return body

    server.transform_get = corrupt
    dest = tmp_path / "panel.vcf.gz"
    with execution_context.bound(server_job=True):
        assert downloads.download_file(
            server.url, str(dest), expected_sha256=hashlib.sha256(data).hexdigest()
        )
    assert dest.read_bytes() == data
    gets = server.gets()
    if kind == "segmented":
        assert set(gets[:2]) == {
            f"bytes=0-{segment - 1}",
            f"bytes={segment}-{len(data) - 1}",
        }
        gets = gets[2:]
    else:
        assert gets.pop(0) is None
    assert gets == [
        f"bytes={first}-{first_end - 1}",
        f"bytes={first}-{first_end - 1}",
        f"bytes={second}-{second + 17}",
        f"bytes={second}-{second_end - 1}",
    ]


def test_repair_bgzf_requires_exact_partial_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    server: RangeServer,
    bgzf_panel: Panel,
) -> None:
    data, (_, (_, end), *_) = bgzf_panel
    damaged = _flip_bytes(0, data, end - 8)
    partial = tmp_path / "asset.partial"
    partial.write_bytes(damaged)
    revision = ranged_revision(server.url)
    assert revision is not None
    digest = hashlib.sha256(data).hexdigest()

    def repair() -> bytes:
        assert repair_bgzf(str(partial), server.url, revision, digest, None)
        repaired = partial.read_bytes()
        partial.write_bytes(damaged)
        return repaired

    _verify_with_consent(monkeypatch, partial, repair, data)


def test_1712_pinned_bgzf_repair_rejects_https_downgrade(
    server, bgzf_panel, tmp_path, monkeypatch, caplog
):
    # Keep the HTTPS URL for redirect evaluation but use a loopback socket
    # without TLS so the test needs no certificates or installed trust roots.
    class PlainLoopbackSocket:
        def __init__(self, sock):
            self.sock = sock

        def do_handshake(self):
            pass

        def __getattr__(self, name):
            return getattr(self.sock, name)

    monkeypatch.setattr(
        ssl.SSLContext,
        "wrap_socket",
        lambda _context, sock, **_kwargs: PlainLoopbackSocket(sock),
    )
    caplog.set_level(logging.DEBUG)
    data, blocks = bgzf_panel

    with serving(data) as target:

        def corrupt(start, body):
            server.redirects["panel"] = target.url
            return _flip_bytes(start, body, blocks[0][1] - 8)

        server.transform_get = corrupt
        url = server.url_for("panel").replace("http://", "https://", 1)
        dest = tmp_path / "panel.vcf.gz"
        assert not downloads.download_file(
            url,
            str(dest),
            progress_callback=lambda *_: None,
            expected_sha256=hashlib.sha256(data).hexdigest(),
            use_cache=False,
        )
        assert not target.requests
        assert not dest.exists()
        assert "HTTPS redirect to unencrypted HTTP" in caplog.text


@pytest.mark.parametrize("corruption", ["BSIZE", "XLEN", "truncated"])
def test_1619_retries_a_corrupted_header_probe_at_eof(
    server: RangeServer, bgzf_panel: Panel, tmp_path: Path, corruption: str
) -> None:
    data, blocks = bgzf_panel
    eof, end = blocks[-1]
    probe = f"bytes={eof}-{eof + 17}"

    def corrupt(start: int, body: bytes) -> bytes:
        if len(body) == len(data):
            # Damage both magic values, leaving BC intact in the opening block.
            return _flip_bytes(start, body, 0, eof)
        if start == eof:
            server.drop_starts.discard(eof)
            if server.gets()[-1] == probe and server.gets().count(probe) == 1:
                if corruption == "BSIZE":
                    return body[:16] + b"\xff\xff"
                if corruption == "XLEN":
                    return body[:10] + b"\x14" + body[11:]
                server.drop_starts.add(eof)
        return body

    server.transform_get = corrupt
    dest = tmp_path / "panel.vcf.gz"
    assert downloads.download_file(
        server.url, str(dest), expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert dest.read_bytes() == data
    assert server.gets() == [
        None,
        "bytes=0-17",
        f"bytes=0-{blocks[0][1] - 1}",
        probe,
        probe,
        f"bytes={eof}-{end - 1}",
    ]


@pytest.mark.parametrize("damaged_members", [1, 2])
def test_1619_recognizes_bgzf_when_opening_bc_fields_are_corrupt(
    server: RangeServer, bgzf_panel: Panel, tmp_path: Path, damaged_members: int
) -> None:
    data, blocks = bgzf_panel
    damaged = blocks[:damaged_members]

    def corrupt(start: int, body: bytes) -> bytes:
        if len(body) == len(data):
            return _flip_bytes(start, body, *(offset + 12 for offset, _ in damaged))
        return body

    server.transform_get = corrupt
    dest = tmp_path / "panel.vcf.gz"
    assert downloads.download_file(
        server.url, str(dest), expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert dest.read_bytes() == data
    assert server.gets() == [
        None,
        *(
            span
            for start, end in damaged
            for span in (f"bytes={start}-{start + 17}", f"bytes={start}-{end - 1}")
        ),
    ]


def test_1619_persistently_corrupt_bgzf_is_not_installed(
    server: RangeServer,
    bgzf_panel: Panel,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data, (_, (start, end), *_) = bgzf_panel
    server.transform_get = lambda offset, body: _flip_bytes(offset, body, end - 8)
    dest = tmp_path / "panel.vcf.gz"
    dest.write_bytes(b"previous verified panel")
    assert not downloads.download_file(
        server.url, str(dest), expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert dest.read_bytes() == b"previous verified panel"
    assert not Path(f"{dest}.partial").exists()
    assert server.gets() == [None, *([f"bytes={start}-{end - 1}"] * 3)]
    assert server.url in caplog.text
    assert f"bytes {start}-{end - 1}" in caplog.text
    assert "Retry the download" in caplog.text


def test_1619_repair_stops_if_the_remote_revision_changes(
    server: RangeServer,
    bgzf_panel: Panel,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data, (_, (start, end), *_) = bgzf_panel

    def corrupt(offset: int, body: bytes) -> bytes:
        if server.gets() == [None]:
            server.data = _flip_bytes(0, data, 4)
            return _flip_bytes(offset, body, end - 4)
        return body

    server.transform_get = corrupt
    dest = tmp_path / "panel.vcf.gz"
    assert not downloads.download_file(
        server.url, str(dest), expected_sha256=hashlib.sha256(data).hexdigest()
    )
    assert not dest.exists()
    assert server.gets() == [None, f"bytes={start}-{end - 1}"]
    assert "changed the file" in caplog.text


@pytest.mark.parametrize("pinned", [True, False])
def test_1619_crc_valid_bgzf_uses_agreement_only_when_pinned(
    server: RangeServer, bgzf_panel: Panel, tmp_path: Path, pinned: bool
) -> None:
    data, (_, (start, _), *_) = bgzf_panel
    # gzip's MTIME is not covered by the CRC of the decompressed payload.
    changed = _flip_bytes(0, data, start + 4)
    server.transform_get = lambda offset, body: (
        changed if server.gets() == [None] else body
    )
    dest = tmp_path / "panel.vcf.gz"
    assert downloads.download_file(
        server.url,
        str(dest),
        expected_sha256=hashlib.sha256(data).hexdigest() if pinned else None,
    )
    assert dest.read_bytes() == (data if pinned else changed)
    whole_range = f"bytes=0-{len(data) - 1}"
    assert server.gets() == ([None, whole_range, whole_range] if pinned else [None])


def _link_or_skip(link: Path, target: Path, kind: str) -> None:
    try:
        if kind == "symlink":
            link.symlink_to(target)
        else:
            os.link(target, link)
    except OSError:
        pytest.skip(f"{kind}s are unavailable")


@pytest.mark.parametrize("kind", ["symlink", "hard link"])
def test_2364_bgzf_repair_never_writes_through_a_linked_partial(
    server: RangeServer,
    bgzf_panel: Panel,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    kind: str,
) -> None:
    data, (_, (_, first_end), *_) = bgzf_panel
    damaged = _flip_bytes(0, data, first_end - 8)
    outside = tmp_path_factory.mktemp("outside") / "panel.vcf.gz"
    outside.write_bytes(damaged)
    partial = tmp_path / "panel.vcf.gz.partial"
    _link_or_skip(partial, outside, kind)
    revision = ranged_revision(server.url)
    assert revision is not None

    expected = hashlib.sha256(data).hexdigest()
    assert not repair_bgzf(str(partial), server.url, revision, expected, None)

    assert outside.read_bytes() == damaged


@pytest.mark.parametrize("kind", ["symlink", "hard link"])
@pytest.mark.parametrize("pin", ["mismatched", "matching"])
@pytest.mark.parametrize("finish", ["single-stream 416", "segmented all received"])
def test_2364_a_complete_linked_partial_is_neither_repaired_nor_published(
    server: RangeServer,
    bgzf_panel: Panel,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    pin: str,
    finish: str,
) -> None:
    data, (_, (_, first_end), *_) = bgzf_panel
    # Another copy of the file, damaged where BGZF repair would rewrite it.
    elsewhere = data if pin == "matching" else _flip_bytes(0, data, first_end - 8)
    outside = tmp_path_factory.mktemp("outside") / "panel.vcf.gz"
    outside.write_bytes(elsewhere)
    dest = tmp_path / "panel.vcf.gz"
    partial = Path(f"{dest}.partial")
    if finish == "segmented all received":
        monkeypatch.setattr(download_progress, "SEGMENTED_SIZE_PROBES_ENABLED", True)
        monkeypatch.setattr(segmented, "ranged_revision", ranged_revision)
        monkeypatch.setattr(segmented, "SEGMENTED_MIN_SIZE", 1)
        remote = ranged_revision(server.url)
        assert remote is not None
        # A segment record saying every piece arrived skips straight to commit.
        Path(f"{partial}.segments").write_text(
            json.dumps(
                {
                    "url_sha256": hashlib.sha256(server.url.encode()).hexdigest(),
                    **remote.to_json(),
                    "received": {"0": len(data)},
                }
            ),
            encoding="utf-8",
        )
    else:
        # The source record makes the next run resume, and the server answer 416.
        server.leave_partial(server.url, dest, b"")
        partial.unlink()
    _link_or_skip(partial, outside, kind)
    server.requests.clear()

    assert not downloads.download_file(
        server.url,
        str(dest),
        expected_sha256=hashlib.sha256(data).hexdigest(),
        use_cache=False,
    )

    assert outside.read_bytes() == elsewhere
    assert not dest.exists() and not dest.is_symlink()
    if finish == "single-stream 416":
        assert server.gets() == [f"bytes={len(data)}-"]
    else:
        assert server.gets() == []


def test_2424_bgzf_repair_refuses_a_partial_other_than_the_held_one(
    server: RangeServer, bgzf_panel: Panel, tmp_path: Path
) -> None:
    data, (_, (_, first_end), *_) = bgzf_panel
    damaged = _flip_bytes(0, data, first_end - 8)
    partial = tmp_path / "panel.vcf.gz.partial"
    partial.write_bytes(damaged)
    held = tmp_path / "held"
    held.write_bytes(damaged)
    revision = ranged_revision(server.url)
    assert revision is not None

    expected = hashlib.sha256(data).hexdigest()
    assert not repair_bgzf(
        str(partial), server.url, revision, expected, None, held=os.stat(held)
    )

    assert partial.read_bytes() == damaged
    assert server.gets() == []
