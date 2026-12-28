"""Genome download-and-process, deletion, bootstrap, ploidy and gnomAD installs,
with download_file faked by writing small real files to its destination."""

import errno
import gzip
import hashlib
import io
import logging
import random
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
import zlib
from functools import cache
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from tests.bootstrap_fixtures import (
    fake_bootstrap_downloads as fake_bootstrap_downloads,
)
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.http_server import serving
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.commands.ref import genomes
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import ensure_bgzf, is_bgzf
from wgsextract_cli.core.constants import BOOTSTRAP_FILENAME
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library import downloads, ncount_table
from wgsextract_cli.core.ref_library import processing as rp
from wgsextract_cli.core.ref_library import removal as library_removal
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.utils import WGSExtractError, run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


class _FastPollTime:
    """Module-local ``time`` proxy that caps poll sleeps without touching stdlib."""

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(min(seconds, 0.002))

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@pytest.fixture(autouse=True)
def _fast_reference_processing_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_tool_version_cache(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    monkeypatch.setattr(process_registry, "time", _FastPollTime())


_rng = random.Random(11)
CHR_A = "N" * 60 + "".join(_rng.choice("ACGT") for _ in range(3000)) + "N" * 40
CHR_B = "".join(_rng.choice("ACGT") for _ in range(2000))
FASTA = f">chrA\n{CHR_A}\n>chrB\n{CHR_B}\n".encode()


def _genome(final="hs38.fa.gz", url="https://example.org/hs38.fa.gz"):
    return {"final": final, "url": url, "label": final, "source": "test"}


@cache
def _bgzip(data: bytes) -> bytes:
    bgzip = [get_tool_path("bgzip"), "-c"]
    return subprocess.run(bgzip, input=data, capture_output=True, check=True).stdout


@cache
def _razf(data: bytes) -> bytes:
    """data as RAZF, laid out as NIH serves hs37d5: a gzip header whose extra
    field is "RAZF" and a block size, then the deflate data and gzip trailer,
    then RAZF's block index."""
    deflater = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    body = deflater.compress(data) + deflater.flush()
    extra = b"RAZF" + struct.pack(">H", 0x8000)
    header = b"\x1f\x8b\x08\x04" + bytes(6) + struct.pack("<H", len(extra))
    trailer = struct.pack("<II", zlib.crc32(data), len(data))
    index = struct.pack(">IIQQ", 1, 0, len(header + extra), len(data))
    return header + extra + body + trailer + index


@cache
def _compress(kind: str, data: bytes) -> bytes:
    if kind == "razf":
        return _razf(data)
    return _bgzip(data) if kind == "bgzf" else gzip.compress(data)


def _fake_download(monkeypatch, payloads, calls=None):
    """Make download_file write payloads[url] (bytes, or None to fail) to dest."""

    def download(url, dest, progress_callback=None, cancel_event=None, **pin):
        if calls is not None:
            calls.append((url, Path(dest + ".partial").exists()))
        data = payloads[url]
        if data is None:
            return False
        staged = Path(dest + ".staged")
        staged.write_bytes(data)
        staged.replace(dest)
        Path(dest + ".partial").unlink(missing_ok=True)
        return True

    monkeypatch.setattr(rp, "download_file", download)


def _region(fasta: Path, region: str) -> str:
    if _pysam is not None:
        contig, _, span = region.partition(":")
        start_s, _, end_s = span.partition("-")
        if start_s and end_s:
            with _pysam.FastaFile(str(fasta)) as fa:
                return str(fa.fetch(contig, int(start_s) - 1, int(end_s)))
    out = run_command(
        [get_tool_path("samtools"), "faidx", str(fasta), region], capture_output=True
    ).stdout
    return "".join(out.splitlines()[1:])


def _assert_installed(lib: Path, final: str) -> Path:
    path = lib / "genomes" / final
    assert get_genome_status(final, str(lib)) == "installed"
    assert is_bgzf(str(path))
    assert Path(f"{path}.gzi").is_file()
    dict_lines = (
        Path(rp.reference_dict_path(path)).read_text(encoding="utf-8").splitlines()
    )
    assert [line.split("\t")[1] for line in dict_lines[1:]] == ["SN:chrA", "SN:chrB"]
    assert _region(path, "chrA:61-80") == CHR_A[60:80]
    assert _region(path, "chrB:1991-2000") == CHR_B[-10:]
    leftovers = {p.name for p in path.parent.iterdir()} - {
        path.name,
        f"{path.name}.fai",
        f"{path.name}.gzi",
        Path(rp.reference_dict_path(path)).name,
        # The genome's N counts, measured on processing, and their lock.
        "reference_ncounts.tsv",
        ".reference_ncounts.tsv.guard",
    }
    assert not {name for name in leftovers if not name.startswith(".wgse_publish-")}
    return path


# --- download_and_process_genome ---------------------------------------------


@needs_htslib
@pytest.mark.parametrize("kind", ["gzip", "bgzf", "razf"])
def test_download_installs_an_indexed_bgzf_genome(tmp_path, monkeypatch, kind):
    payload = _compress(kind, FASTA)
    _fake_download(monkeypatch, {_genome()["url"]: payload})
    statuses: list[str] = []
    assert rp.download_and_process_genome(
        _genome(), str(tmp_path), status_callback=statuses.append
    )
    path = _assert_installed(tmp_path, "hs38.fa.gz")
    if kind == "bgzf":
        assert path.read_bytes() == payload  # already BGZF: not recompressed
        assert "Processing: Recompressing (BGZF)..." not in statuses
    else:
        assert statuses[0] == "Processing: Recompressing (BGZF)..."
    # The release never measured this genome, so processing counts its Ns.
    assert statuses[-1] == "Processing: Counting N bases..."
    (entry,) = ncount_table.library_table(path.parent)
    assert (entry.reference, entry.sequences) == ("hs38.fa.gz", {"chrA": (3100, 100)})


@needs_htslib
def test_download_installs_a_single_file_zip_served_as_the_genome(
    tmp_path, monkeypatch
):
    # The YSEQ hg19 mirror serves hg19.zip under the final name hg19_yseq.fa.gz.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("hg19.fa", FASTA)
    genome = _genome("hg19_yseq.fa.gz", "https://example.org/hg19.zip")
    _fake_download(monkeypatch, {genome["url"]: buf.getvalue()})
    assert rp.download_and_process_genome(genome, str(tmp_path))
    _assert_installed(tmp_path, "hg19_yseq.fa.gz")


@needs_htslib
def test_download_installs_an_uncompressed_fasta_served_under_a_gz_name(
    tmp_path, monkeypatch
):
    genome = _genome("hs38DH.fa.gz", "https://example.org/hs38DH.fa")
    _fake_download(monkeypatch, {genome["url"]: FASTA})
    assert rp.download_and_process_genome(genome, str(tmp_path))
    _assert_installed(tmp_path, "hs38DH.fa.gz")


@needs_htslib
def test_installed_genome_is_reindexed_without_downloading(tmp_path, monkeypatch):
    calls: list = []
    _fake_download(monkeypatch, {_genome()["url"]: gzip.compress(FASTA)}, calls)
    assert rp.download_and_process_genome(_genome(), str(tmp_path))
    path = tmp_path / "genomes" / "hs38.fa.gz"
    Path(rp.reference_dict_path(path)).unlink()

    statuses: list[str] = []
    assert rp.download_and_process_genome(
        _genome(), str(tmp_path), status_callback=statuses.append
    )
    assert len(calls) == 1
    _assert_installed(tmp_path, "hs38.fa.gz")
    assert "Processing: Counting N bases..." not in statuses  # already measured


@needs_htslib
@pytest.mark.parametrize("restart", [False, True], ids=["in-place", "restart"])
def test_process_bgz_writes_canonical_dictionary_with_legacy_present(
    tmp_path, monkeypatch, restart
):
    directory = tmp_path / "genomes"
    directory.mkdir()
    ref = directory / "ref.fa.bgz"
    ref.write_bytes(_bgzip(FASTA))
    run_command(["samtools", "dict", str(ref), "-o", f"{ref}.dict"])
    canonical = directory / "ref.dict"
    assert not canonical.exists()

    if restart:
        genome = _genome(final=ref.name)
        _fake_download(monkeypatch, {genome["url"]: ref.read_bytes()})
        assert rp.download_and_process_genome(genome, str(tmp_path), restart=True)
    else:
        assert rp.process_reference_file(str(ref))

    assert canonical.is_file()
    assert _region(ref, "chrA:61-80") == CHR_A[60:80]


@needs_htslib
def test_partial_is_resumed_unless_restarting(tmp_path, monkeypatch):
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    partial = genomes / "hs38.fa.gz.partial"
    calls: list = []
    _fake_download(monkeypatch, {_genome()["url"]: _bgzip(FASTA)}, calls)

    partial.write_bytes(b"first half")
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "incomplete"
    assert rp.download_and_process_genome(_genome(), str(tmp_path))
    assert calls == [(_genome()["url"], True)]  # the partial was left to resume

    calls.clear()
    partial.write_bytes(b"stale")
    assert rp.download_and_process_genome(_genome(), str(tmp_path), restart=True)
    assert calls == [(_genome()["url"], False)]  # installed copy and partial dropped
    _assert_installed(tmp_path, "hs38.fa.gz")


@needs_htslib
def test_failed_download_installs_nothing(tmp_path, monkeypatch):
    _fake_download(monkeypatch, {_genome()["url"]: None})
    assert not rp.download_and_process_genome(_genome(), str(tmp_path))
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "missing"


@needs_htslib
def test_catalog_signature_rejects_wrong_mirror_and_accepts_matching_one(
    tmp_path, monkeypatch, caplog
):
    from wgsextract_cli.core.ref_library.assets import sequence_signature

    first = _genome(url="https://example.org/wrong.fa.gz")
    second = _genome(url="https://example.org/right.fa.gz")
    expected = sequence_signature({"chrA": len(CHR_A), "chrB": len(CHR_B)})
    first["md5"] = second["md5"] = expected
    _fake_download(
        monkeypatch,
        {
            first["url"]: gzip.compress(b">wrong\nACGT\n"),
            second["url"]: gzip.compress(FASTA),
        },
    )
    assert not rp.download_and_process_genome(first, str(tmp_path))
    assert "does not match the catalog sequence dictionary" in caplog.text
    assert get_genome_status(first["final"], str(tmp_path)) == "missing"
    assert rp.download_and_process_genome(second, str(tmp_path))
    _assert_installed(tmp_path, second["final"])


@needs_htslib
def test_existing_install_is_checked_against_catalog(tmp_path, monkeypatch):
    genome = _genome()
    _fake_download(monkeypatch, {genome["url"]: gzip.compress(FASTA)})
    assert rp.download_and_process_genome(genome, str(tmp_path))
    genome["md5"] = "0" * 32
    assert not rp.download_and_process_genome(genome, str(tmp_path))
    assert get_genome_status(genome["final"], str(tmp_path)) == "missing"


def test_missing_samtools_never_reports_reference_processing_success(
    tmp_path, monkeypatch
):
    fasta = tmp_path / "reference.fa.gz"
    fasta.write_bytes(b"stub")
    monkeypatch.setattr(rp, "ensure_bgzf", lambda *args: str(fasta))

    def missing_tool(*args):
        raise FileNotFoundError("samtools")

    monkeypatch.setattr(rp, "_run_reference_tool", missing_tool)
    assert not rp.process_reference_file(str(fasta))


@needs_htslib
@pytest.mark.parametrize("kind", ["gzip", "bgzf"])
def test_cancelled_install_is_not_reported_installed(tmp_path, monkeypatch, kind):
    _fake_download(monkeypatch, {_genome()["url"]: _compress(kind, FASTA)})
    cancel = threading.Event()
    cancel.set()
    assert not rp.download_and_process_genome(
        _genome(), str(tmp_path), cancel_event=cancel
    )
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "unindexed"
    assert not list((tmp_path / "genomes").glob("*.tmp.gz"))


@needs_htslib
def test_1901_failed_reinstall_preserves_the_previous_install(tmp_path, monkeypatch):
    payload = {_genome()["url"]: gzip.compress(FASTA)}
    _fake_download(monkeypatch, payload)
    assert rp.download_and_process_genome(_genome(), str(tmp_path))
    fasta = tmp_path / "genomes/hs38.fa.gz"
    before = fasta.read_bytes()

    whole = gzip.compress(FASTA)
    payload[_genome()["url"]] = whole[: len(whole) // 2]  # truncated gzip
    assert not rp.download_and_process_genome(_genome(), str(tmp_path), restart=True)
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "installed"
    assert fasta.read_bytes() == before


@needs_htslib
def test_corrupt_download_falls_through_to_the_next_mirror(tmp_path, monkeypatch):
    whole = gzip.compress(FASTA)
    first = _genome(url="https://example.org/a/hs38.fa.gz")
    second = _genome(url="https://example.org/b/hs38.fa.gz")
    _fake_download(
        monkeypatch, {first["url"]: whole[: len(whole) // 2], second["url"]: whole}
    )
    genomes._install_from_mirrors([first, second], str(tmp_path))
    _assert_installed(tmp_path, "hs38.fa.gz")


@needs_htslib
@pytest.mark.parametrize("kind", ["bgzf", "gzip"])
def test_cli6_interrupted_indexing_reuses_verified_sha256_fasta_without_redownload(
    tmp_path, monkeypatch, kind
):
    payload = _compress(kind, FASTA)
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(payload)
    assert get_genome_status(genome["final"], str(tmp_path)) == "unindexed"

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert calls == []
    _assert_installed(tmp_path, genome["final"])


@needs_htslib
@pytest.mark.parametrize("size_kind", ["below_buffer", "above_buffer"])
def test_cli6_interrupted_indexing_reuses_verified_plain_fasta_byte_for_byte(
    tmp_path, monkeypatch, size_kind
):
    """Pinned plain-FASTA reuse must rewind the OS descriptor before bgzip so
    neither <8 KiB nor >8 KiB inputs are emptied or truncated by BufferedReader
    read-ahead."""
    payload = (
        FASTA
        if size_kind == "below_buffer"
        else FASTA + f">chrC\n{'ACGT' * 3000}\n".encode()
    )
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(payload)
    assert get_genome_status(genome["final"], str(tmp_path)) == "unindexed"

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert calls == []
    installed = genomes_dir / genome["final"]
    assert get_genome_status(genome["final"], str(tmp_path)) == "installed"
    assert is_bgzf(str(installed))
    assert gzip.decompress(installed.read_bytes()) == payload
    if size_kind == "below_buffer":
        _assert_installed(tmp_path, genome["final"])
    else:
        assert Path(f"{installed}.gzi").is_file()
        assert _region(installed, "chrC:1-20") == "ACGT" * 5


@needs_htslib
def test_cli6_interrupted_indexing_reuses_intact_unpinned_bgzf_without_redownload(
    tmp_path, monkeypatch
):
    payload = _bgzip(FASTA)
    genome = _genome()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    (genomes_dir / genome["final"]).write_bytes(payload)
    assert get_genome_status(genome["final"], str(tmp_path)) == "unindexed"

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert calls == []
    _assert_installed(tmp_path, genome["final"])


@needs_htslib
@pytest.mark.parametrize("corruption", ["sha256_mismatch", "missing_eof", "bad_crc"])
def test_cli6_corrupt_or_mismatched_unindexed_fasta_redownloads(
    tmp_path, monkeypatch, corruption
):
    good = _bgzip(FASTA)
    genome = _genome()
    if corruption == "sha256_mismatch":
        genome["sha256"] = hashlib.sha256(good).hexdigest()
        bad = _bgzip(b">wrong\nACGTACGT\n")
    elif corruption == "missing_eof":
        bad = good[:-28]
    else:
        corrupted = bytearray(good)
        corrupted[len(corrupted) // 2] ^= 0xFF
        bad = bytes(corrupted)

    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(bad)
    assert get_genome_status(genome["final"], str(tmp_path)) == "unindexed"

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: good}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 1
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == good


@needs_htslib
def test_cli6_recorded_manifest_mismatch_rejects_intact_bgzf_and_redownloads(
    tmp_path, monkeypatch
):
    """A valid BGZF whose digest conflicts with the URL-specific manifest must
    fail closed and re-download instead of falling through to `is_intact_bgzf`."""
    import json

    from wgsextract_cli.core.ref_library.download_manifest import (
        genome_source_manifest_key,
        manifest_path,
    )

    good = _bgzip(FASTA)
    wrong = _bgzip(b">wrong\nACGTACGT\n")
    genome = _genome()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(wrong)

    manifest_key = genome_source_manifest_key(tmp_path, genome["final"], genome["url"])
    receipt = manifest_path(manifest_key)
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(genome["url"].encode()).hexdigest(),
                "sha256": hashlib.sha256(good).hexdigest(),
                "size": len(good),
                "etag": None,
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: good}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 1
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == good


def _write_source_receipt(lib: Path, genome: dict[str, str], payload: bytes) -> Path:
    """The trust-on-first-use record download_file keeps for an unpinned genome."""
    import json

    from wgsextract_cli.core.ref_library.download_manifest import (
        genome_source_manifest_key,
        manifest_path,
    )

    receipt = manifest_path(
        genome_source_manifest_key(lib, genome["final"], genome["url"])
    )
    receipt.parent.mkdir(parents=True, exist_ok=True)
    receipt.write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(genome["url"].encode()).hexdigest(),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size": len(payload),
                "etag": None,
            }
        ),
        encoding="utf-8",
    )
    return receipt


def _install_stopped_before_indexing(lib: Path, genome: dict[str, str]) -> Path:
    """Run an install that recompresses the download, then is cancelled as its
    first index starts; return the FASTA it left unindexed."""
    stop = threading.Event()

    def stop_at_dictionary(message: str) -> None:
        if "Dictionary" in message:
            stop.set()

    assert not rp.download_and_process_genome(
        genome, str(lib), cancel_event=stop, status_callback=stop_at_dictionary
    )
    fasta = lib / "genomes" / genome["final"]
    assert get_genome_status(genome["final"], str(lib)) == "unindexed"
    assert is_bgzf(str(fasta))
    return fasta


@needs_htslib
@pytest.mark.parametrize("evidence", ["pinned", "recorded"])
def test_cli6_resume_after_recompression_reuses_recompressed_fasta_without_redownload(
    tmp_path, monkeypatch, evidence
):
    """A gzip download recompressed to BGZF by an install that stopped before
    indexing no longer matches the download's checksum; the next install
    recognises its own BGZF instead of deleting it and downloading again."""
    payload = gzip.compress(FASTA)
    genome = _genome()
    receipt = None
    if evidence == "pinned":
        genome["sha256"] = hashlib.sha256(payload).hexdigest()
    else:
        receipt = _write_source_receipt(tmp_path, genome, payload)
        receipt_bytes = receipt.read_bytes()
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    fasta = _install_stopped_before_indexing(tmp_path, genome)
    recompressed = fasta.read_bytes()
    assert recompressed != payload

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 1
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == recompressed
    if receipt is not None:
        assert receipt.read_bytes() == receipt_bytes


@needs_htslib
def test_cli6_resume_after_recompressing_a_reused_download_without_redownload(
    tmp_path, monkeypatch
):
    """An install that reused a verified gzip download and stopped after
    recompressing it resumes from the BGZF too."""
    payload = gzip.compress(FASTA)
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    (genomes_dir / genome["final"]).write_bytes(payload)
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    recompressed = _install_stopped_before_indexing(tmp_path, genome).read_bytes()

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert calls == []
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == recompressed


@needs_htslib
@pytest.mark.parametrize(
    "tamper", ["changed_fasta", "other_source_record", "ordinary_same_url_receipt"]
)
def test_cli6_recompressed_record_never_overrides_download_checksum(
    tmp_path, monkeypatch, tamper
):
    """The record of a recompressed FASTA vouches only for the bytes it names
    and only for the same source: anything else, including an ordinary download
    receipt for the same URL and those bytes, still faces the download's pinned
    checksum, which deletes the FASTA and downloads again."""
    import json

    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    payload = gzip.compress(FASTA)
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    fasta = _install_stopped_before_indexing(tmp_path, genome)
    record = manifest_path(fasta)
    fields = json.loads(record.read_text(encoding="utf-8"))
    if tamper == "changed_fasta":
        fasta.write_bytes(_bgzip(b">wrong\nACGTACGT\n"))
    else:
        # An ordinary receipt names only its download URL.
        source_url = (
            "https://example.org/other"
            if tamper == "other_source_record"
            else genome["url"]
        )
        fields["url_sha256"] = hashlib.sha256(source_url.encode()).hexdigest()
        record.write_text(json.dumps(fields), encoding="utf-8")

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 2
    installed = _assert_installed(tmp_path, genome["final"])
    assert gzip.decompress(installed.read_bytes()) == FASTA
    assert not record.exists()


@needs_htslib
@pytest.mark.parametrize("evidence", ["pinned", "recorded"])
def test_cli6_recompression_record_lapses_when_the_source_checksum_changes(
    tmp_path, monkeypatch, evidence
):
    """A recompressed FASTA is resumed only while the pinned or recorded
    SHA-256 its download was verified against is still the source's: after a
    new pin or receipt for the same URL it is downloaded again."""
    payload = gzip.compress(FASTA)
    changed = gzip.compress(FASTA, compresslevel=1)
    assert changed != payload
    genome = _genome()
    if evidence == "pinned":
        genome["sha256"] = hashlib.sha256(payload).hexdigest()
    else:
        _write_source_receipt(tmp_path, genome, payload)
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)
    _install_stopped_before_indexing(tmp_path, genome)

    if evidence == "pinned":
        genome["sha256"] = hashlib.sha256(changed).hexdigest()
    else:
        _write_source_receipt(tmp_path, genome, changed)
    _fake_download(monkeypatch, {genome["url"]: changed}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 2
    installed = _assert_installed(tmp_path, genome["final"])
    assert gzip.decompress(installed.read_bytes()) == FASTA


@needs_htslib
def test_cli6_fasta_replaced_after_recompression_is_not_recorded(tmp_path, monkeypatch):
    """A FASTA replaced between publishing the BGZF and hashing it gets no
    recompression record, so it can't be resumed as this program's output."""
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    payload = gzip.compress(FASTA)
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)
    fasta = tmp_path / "genomes" / genome["final"]
    real_open = rp.open_regular_nofollow
    replaced: list[Path] = []

    def replace_once_recompressed(path: Path) -> Any:
        if path == fasta and not replaced and is_bgzf(str(path)):
            swap = path.with_name("replacement.fa.gz")
            swap.write_bytes(_bgzip(b">wrong\nACGTACGT\n"))
            swap.replace(path)
            replaced.append(path)
        return real_open(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(rp, "open_regular_nofollow", replace_once_recompressed)
        assert not rp.download_and_process_genome(genome, str(tmp_path))
    assert replaced == [fasta]
    assert not manifest_path(fasta).exists()
    assert get_genome_status(genome["final"], str(tmp_path)) == "unindexed"

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 2
    installed = _assert_installed(tmp_path, genome["final"])
    assert gzip.decompress(installed.read_bytes()) == FASTA


@needs_htslib
def test_cli6_first_use_receipt_does_not_record_recompression(tmp_path, monkeypatch):
    """An unpinned install's first receipt is removed when the install stops, so
    it writes no recompression record; the intact BGZF resumes as before and no
    record is left beside the installed FASTA."""
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    payload = gzip.compress(FASTA)
    genome = _genome()
    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    fasta = _install_stopped_before_indexing(tmp_path, genome)
    assert not manifest_path(fasta).exists()

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 1
    _assert_installed(tmp_path, genome["final"])


@needs_htslib
@pytest.mark.parametrize("pinned", [False, True])
def test_cli6_unindexed_symlink_is_rejected_and_redownloaded(
    tmp_path, monkeypatch, pinned
):
    """Reuse must reject symlinks without following or modifying their targets."""
    from wgsextract_cli.core.bgzf import is_intact_bgzf

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    good = _bgzip(FASTA)
    target_bytes = good if pinned else _bgzip(b">outside\nGGGGCCCC\n")
    outside_file = outside_dir / "real.fa.gz"
    outside_file.write_bytes(target_bytes)

    genome = _genome()
    if pinned:
        genome["sha256"] = hashlib.sha256(good).hexdigest()
    download_payload = good

    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    try:
        fasta.symlink_to(outside_file)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    assert not is_intact_bgzf(str(fasta))

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: download_payload}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert len(calls) == 1
    assert not fasta.is_symlink()
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == download_payload
    assert outside_file.read_bytes() == target_bytes


@needs_htslib
def test_cli6_identity_change_between_verification_and_processing_redownloads(
    tmp_path, monkeypatch
):
    """If the reused FASTA is swapped after verification and before indexing,
    reuse fails closed and re-downloads instead of indexing the swapped file."""
    good = _bgzip(FASTA)
    swapped = _bgzip(b">swapped\nTTTTAAAA\n")
    genome = _genome()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(good)

    real_verify = rp.verify_if_recorded
    swapped_once = False

    def swap_on_verify(dest: Path, **kwargs: Any) -> bool:
        nonlocal swapped_once
        result = real_verify(dest, **kwargs)
        if not swapped_once and dest == fasta:
            swapped_once = True
            replacement = genomes_dir / "replacement.fa.gz"
            replacement.write_bytes(swapped)
            replacement.replace(fasta)
        return result

    monkeypatch.setattr(rp, "verify_if_recorded", swap_on_verify)

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: good}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert swapped_once
    assert len(calls) == 1
    installed = _assert_installed(tmp_path, genome["final"])
    assert installed.read_bytes() == good


@needs_htslib
def test_cli6_plain_fasta_swapped_for_bgzf_before_ensure_bgzf_fails_closed(
    tmp_path, monkeypatch
):
    """Swapping a verified plain FASTA for a different BGZF immediately before
    ensure_bgzf() must fail closed instead of adopting the replacement BGZF."""
    swapped_bgzf = _bgzip(b">swapped\nTTTTAAAA\n")
    genome = _genome()
    genome["sha256"] = hashlib.sha256(FASTA).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(FASTA)

    real_ensure_bgzf = rp.ensure_bgzf
    swapped_once = False

    def swap_before_ensure_bgzf(path: str, *args: Any, **kwargs: Any) -> str | None:
        nonlocal swapped_once
        if not swapped_once and Path(path) == fasta:
            swapped_once = True
            replacement = genomes_dir / "replacement.fa.gz"
            replacement.write_bytes(swapped_bgzf)
            replacement.replace(fasta)
        return real_ensure_bgzf(path, *args, **kwargs)

    monkeypatch.setattr(rp, "ensure_bgzf", swap_before_ensure_bgzf)

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: FASTA}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert swapped_once
    assert len(calls) == 1
    _assert_installed(tmp_path, genome["final"])


@needs_htslib
def test_cli6_ensure_bgzf_and_process_require_actual_recompression_for_plain_input(
    tmp_path, monkeypatch
):
    """Both ensure_bgzf(require_recompress=True) and process_reference_file must
    fail closed when an expected non-BGZF input is already BGZF or before_replace
    never runs."""
    from wgsextract_cli.core.bgzf import (
        VerifiedInputChangedError,
        regular_file_identity,
    )

    bgzf_file = tmp_path / "already.fa.gz"
    bgzf_file.write_bytes(_bgzip(FASTA))
    bgzf_ident = regular_file_identity(bgzf_file)
    assert bgzf_ident is not None
    with pytest.raises(VerifiedInputChangedError):
        ensure_bgzf(
            str(bgzf_file),
            expected_identity=bgzf_ident,
            require_recompress=True,
        )

    plain = tmp_path / "plain.fa.gz"
    plain.write_bytes(FASTA)
    plain_ident = regular_file_identity(plain)
    assert plain_ident is not None
    # Simulate an early return from ensure_bgzf that skipped before_replace.
    monkeypatch.setattr(rp, "ensure_bgzf", lambda path, *args, **kwargs: path)
    with pytest.raises(VerifiedInputChangedError):
        rp.process_reference_file(str(plain), expected_identity=plain_ident)

    # Simulate ensure_bgzf calling before_replace without reporting a published identity.
    def _skip_published_identity(path: str, *args: Any, **kwargs: Any) -> str:
        before_replace = kwargs.get("before_replace")
        if before_replace is not None:
            before_replace()
        return path

    monkeypatch.setattr(rp, "ensure_bgzf", _skip_published_identity)
    with pytest.raises(VerifiedInputChangedError):
        rp.process_reference_file(str(plain), expected_identity=plain_ident)
    assert not Path(f"{plain}.fai").exists()
    assert not Path(rp.reference_dict_path(plain)).exists()


@needs_htslib
def test_cli6_swap_after_ensure_bgzf_publish_fails_closed_and_redownloads(
    tmp_path, monkeypatch
):
    """Swapping the published BGZF between ensure_bgzf() publishing it and
    process_reference_file() starting indexing must fail closed on the exact
    verified published identity and fall back to re-downloading."""
    swapped_bgzf = _bgzip(b">swapped\nTTTTAAAA\n")
    genome = _genome()
    genome["sha256"] = hashlib.sha256(FASTA).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(FASTA)

    real_ensure_bgzf = rp.ensure_bgzf
    swapped_once = False

    def swap_after_publish(path: str, *args: Any, **kwargs: Any) -> str | None:
        nonlocal swapped_once
        result = real_ensure_bgzf(path, *args, **kwargs)
        if not swapped_once and result is not None and Path(result) == fasta:
            swapped_once = True
            replacement = genomes_dir / "replacement.fa.gz"
            replacement.write_bytes(swapped_bgzf)
            replacement.replace(fasta)
        return result

    monkeypatch.setattr(rp, "ensure_bgzf", swap_after_publish)

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: FASTA}, calls)

    assert rp.download_and_process_genome(genome, str(tmp_path))
    assert swapped_once
    assert len(calls) == 1
    installed = _assert_installed(tmp_path, genome["final"])
    assert gzip.decompress(installed.read_bytes()) == FASTA


@pytest.mark.parametrize("mode", ["pinned", "recorded_manifest", "unpinned_bgzf"])
def test_cli6_reuse_validation_refuses_online_only_fasta_without_reading(
    tmp_path, monkeypatch, mode
):
    """Reuse validation must guard the FASTA with reference_read(path) so an
    unapproved online-only cloud placeholder raises OnlineOnlyError without
    opening or reading the file."""
    import json

    from tests.online_only_helpers import (
        _CLOUD_REPARSE_TAG,
        _cloud_stat_key,
        _forbid_reads,
        _patch_cloud_stats,
    )
    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.paths import FILE_ATTRIBUTE_OFFLINE
    from wgsextract_cli.core.ref_library.download_manifest import (
        genome_source_manifest_key,
        manifest_path,
    )

    payload = b">chrA\nACGTACGT\n"
    genome = _genome()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(payload)

    if mode == "pinned":
        genome["sha256"] = hashlib.sha256(payload).hexdigest()
    elif mode == "recorded_manifest":
        manifest_key = genome_source_manifest_key(
            tmp_path, genome["final"], genome["url"]
        )
        receipt = manifest_path(manifest_key)
        receipt.parent.mkdir(parents=True, exist_ok=True)
        receipt.write_text(
            json.dumps(
                {
                    "verification": "trust-on-first-use",
                    "url_sha256": hashlib.sha256(genome["url"].encode()).hexdigest(),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                    "etag": None,
                }
            ),
            encoding="utf-8",
        )

    calls: list[tuple[str, bool]] = []
    _fake_download(monkeypatch, {genome["url"]: payload}, calls)

    with monkeypatch.context() as scoped:
        _patch_cloud_stats(
            scoped,
            {
                _cloud_stat_key(fasta.stat()): (
                    FILE_ATTRIBUTE_OFFLINE,
                    _CLOUD_REPARSE_TAG,
                )
            },
        )
        attempts = _forbid_reads(scoped, {fasta})

        with execution_context.bound(cli_run=True):
            with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
                rp.download_and_process_genome(genome, str(tmp_path))
        with execution_context.bound(server_job=True):
            with pytest.raises(
                OnlineOnlyError, match="Make .* available on this device"
            ):
                rp.download_and_process_genome(genome, str(tmp_path))

    assert attempts == []
    assert calls == []


def test_cli6_reuse_validation_propagates_darwin_dataless_refusal(
    tmp_path, monkeypatch
):
    """Darwin EDEADLK dataless read refusals during open or stream digest must
    propagate as OnlineOnlyError rather than being swallowed by except OSError."""
    import os
    from types import SimpleNamespace

    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core import paths as core_paths
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.ref_library import download_sha256

    payload = b">chrA\nACGTACGT\n"
    genome = _genome()
    genome["sha256"] = hashlib.sha256(payload).hexdigest()
    genomes_dir = tmp_path / "genomes"
    genomes_dir.mkdir()
    fasta = genomes_dir / genome["final"]
    fasta.write_bytes(payload)

    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="darwin"))

    # 1. Refusal during os.open inside open_regular_nofollow.
    real_os_open = os.open

    def refuse_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == fasta:
            raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(path))
        return real_os_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "open", refuse_open)
        with execution_context.bound(cli_run=True):
            with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
                rp._can_reuse_unindexed_fasta(
                    str(fasta), genome["sha256"], None, genome["url"], None
                )

    # 2. Refusal during stream_digest inside verify_sha256(..., opened=stream).
    def refuse_digest(*args: Any, **kwargs: Any) -> tuple[str, int]:
        raise OSError(errno.EDEADLK, "Resource deadlock avoided", str(fasta))

    with monkeypatch.context() as scoped:
        scoped.setattr(download_sha256, "stream_digest", refuse_digest)
        with execution_context.bound(cli_run=True):
            with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
                rp._can_reuse_unindexed_fasta(
                    str(fasta), genome["sha256"], None, genome["url"], None
                )

    # 3. Refusal during os.fstat inside fd_regular_file_identity and regular_file_identity.
    from wgsextract_cli.core.bgzf import (
        fd_regular_file_identity,
        regular_file_identity,
    )

    fasta_stat = fasta.stat()
    fasta_id = (fasta_stat.st_dev, fasta_stat.st_ino)
    real_os_fstat = os.fstat

    def _make_refuse_fstat(fail_on_call: int) -> Any:
        seen = 0

        def refuse_fstat(fd: int) -> os.stat_result:
            nonlocal seen
            info = real_os_fstat(fd)
            if (info.st_dev, info.st_ino) == fasta_id:
                seen += 1
                if seen == fail_on_call:
                    raise OSError(
                        errno.EDEADLK, "Resource deadlock avoided", str(fasta)
                    )
            return info

        return refuse_fstat

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fstat", _make_refuse_fstat(1))
        with fasta.open("rb") as handle:
            with pytest.raises(OSError) as exc_info:
                fd_regular_file_identity(handle.fileno())
            assert exc_info.value.errno == errno.EDEADLK

    with monkeypatch.context() as scoped:
        # Call #2 hits fd_regular_file_identity inside open_regular_nofollow.
        scoped.setattr(os, "fstat", _make_refuse_fstat(2))
        with pytest.raises(OSError) as exc_info:
            regular_file_identity(fasta)
        assert exc_info.value.errno == errno.EDEADLK

    for fail_on_call in (2, 3):
        # Call #2: fd_regular_file_identity inside open_regular_nofollow.
        # Call #3: post-digest fd_regular_file_identity(stream.fileno()).
        with monkeypatch.context() as scoped:
            scoped.setattr(os, "fstat", _make_refuse_fstat(fail_on_call))
            with execution_context.bound(cli_run=True):
                with pytest.raises(OnlineOnlyError, match="--allow-online-only PATH"):
                    rp._can_reuse_unindexed_fasta(
                        str(fasta), genome["sha256"], None, genome["url"], None
                    )


# --- is_bgzf ------------------------------------------------------------------


@needs_htslib
def test_only_a_bc_extra_field_is_bgzf(tmp_path):
    gzip_with_extra = gzip.compress(FASTA)
    # Same bytes up to the extra field as BGZF: 1f 8b 08 04.
    gzip_with_extra = (
        gzip_with_extra[:3]
        + b"\x04"
        + gzip_with_extra[4:10]
        + struct.pack("<H", 6)
        + b"XY\x02\x00ab"
        + gzip_with_extra[10:]
    )
    files = {
        "bgzf": _bgzip(FASTA),
        "razf": _razf(FASTA),
        "gzip": gzip.compress(FASTA),
        "other-extra": gzip_with_extra,
        "plain": FASTA,
        "empty": b"",
    }
    found = {}
    for name, data in files.items():
        path = tmp_path / name
        path.write_bytes(data)
        found[name] = is_bgzf(str(path))
    assert found == {name: name == "bgzf" for name in files}


# --- process_reference_file ---------------------------------------------------


@needs_htslib
def test_plain_fasta_is_compressed_beside_and_replaced(tmp_path):
    fasta = tmp_path / "pet.fna"
    fasta.write_bytes(FASTA)
    assert rp.process_reference_file(str(fasta))
    assert not fasta.exists()
    bgzf = tmp_path / "pet.fna.gz"
    assert is_bgzf(str(bgzf))
    assert Path(f"{bgzf}.fai").is_file() and (tmp_path / "pet.dict").is_file()
    assert _region(bgzf, "chrB:1-10") == CHR_B[:10]


@needs_htslib
def test_index_failure_returns_false_with_samtools_error(tmp_path, caplog):
    bad = tmp_path / "bad.fa.gz"
    bad.write_bytes(_bgzip(b"not a fasta\n"))
    with caplog.at_level(logging.ERROR):
        assert not rp.process_reference_file(str(bad))
    assert "samtools faidx failed with exit code" in caplog.text
    assert not Path(f"{bad}.fai").exists()


@needs_tools("sleep")
def test_reference_tool_cancel_stops_the_process(tmp_path):
    cancel = threading.Event()
    cancel.set()
    # Not `sleep` and `false`: Git for Windows only has x64 builds of them.
    waiting = [sys.executable, "-c", "import time; time.sleep(30)"]
    assert rp._run_reference_tool(waiting, cancel) is False
    with pytest.raises(WGSExtractError, match="-c failed with exit code 1"):
        rp._run_reference_tool([sys.executable, "-c", "raise SystemExit(1)"], None)


# --- remove_genome / has_ref_ns ----------------------------------------------


def _touch(*paths: Path) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")


def test_remove_genome_removes_every_sidecar_and_nothing_else(tmp_path):
    g = tmp_path / "genomes"
    # PR #1581 review: `ref index --dense-sa`'s manifest in manifests/ was left behind.
    names = ["hs38.fa.gz", "hs38.fa.gz.partial", "hs38.fa.gz.fai", "hs38.fa.gz.gzi",
             "hs38.fa.gz.dict", "hs38.dict", "hs38.fa.manifest.json",
             "hs38.dict.manifest.json", "manifests/hs38.fa.manifest.json",
             "manifests/hs38.dict.manifest.json", "hs38.fa.gz.wgse-sa16",
             "manifests/hs38.fa.gz.wgse-sa16.manifest.json"]  # fmt: skip
    ours = [g / name for name in names]
    # #825: the N counts stay, as the bootstrap ships them for every genome.
    others = [g / "hs38d1.fna.gz", g / "hs38d1.dict", g / "hs38_ncnt.csv"]
    _touch(*ours, *others)

    assert set(library_removal.remove_genome(g, "hs38.fa.gz")) == set(ours)
    left = sorted(p.relative_to(g).as_posix() for p in g.rglob("*"))
    assert left == sorted(["manifests", *(p.name for p in others)])
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "missing"
    assert rp.has_ref_ns("hs38.fa.gz", str(tmp_path))
    assert library_removal.remove_genome(g, "hs38.fa.gz") == {}  # nothing left


def test_remove_genome_never_deletes_through_a_linked_manifests_folder(tmp_path):
    # PR #1581 review: deletion unlinked manifests outside the library.
    g, outside = tmp_path / "genomes", tmp_path / "elsewhere"
    _touch(g / "hs38.fa.gz", outside / "hs38.fa.manifest.json")
    (g / "manifests").symlink_to(outside, target_is_directory=True)
    library_removal.remove_genome(g, "hs38.fa.gz")
    assert (outside / "hs38.fa.manifest.json").is_file()


def test_remove_genome_removes_download_state_and_aligner_indexes(tmp_path):
    g = tmp_path / "genomes"
    suffixes = [".partial.segments", ".bwt", ".sa", ".0123", ".bwt.2bit.64", ".alt",
                ".bwa.complete", ".bwa-mem2.pending", ".wgse-sa16"]  # fmt: skip
    _touch(*(g / f"hs38.fa.gz{s}" for s in suffixes))
    _touch(g / ".hs38.fa.gz.bwa-index-1234" / "index.bwt")  # a killed build's
    library_removal.remove_genome(g, "hs38.fa.gz")
    assert not list(g.iterdir())


@pytest.mark.parametrize("sidecar", ["hs38_ncnt.csv", "hs38_nbin.csv"])
def test_has_ref_ns_finds_either_n_count_file(tmp_path, sidecar):
    assert rp.has_ref_ns("hs38.fa.gz", "")  # the release measured it
    assert not rp.has_ref_ns("mine.fa.gz", str(tmp_path))
    _touch(tmp_path / "genomes" / sidecar.replace("hs38", "mine"))
    assert rp.has_ref_ns("mine.fa.gz", str(tmp_path))


# --- bootstrap ----------------------------------------------------------------


def _tarball(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def bootstrap_download(monkeypatch):
    """Fake the bootstrap download: each attempt pops the next payload."""
    attempts: list[bytes | None] = []

    def download(url, dest, progress_callback=None, cancel_event=None, **pin):
        assert Path(dest).name == BOOTSTRAP_FILENAME
        data = attempts.pop(0)
        if data is None:
            return False
        Path(dest).write_bytes(data)
        return True

    monkeypatch.setattr(rp, "download_file", download)
    return attempts


@needs_tools("bcftools")
def test_bootstrap_downloads_extracts_and_flattens(tmp_path, bootstrap_download):
    lib = tmp_path / "lib"
    (lib / "ref").mkdir(parents=True)
    (lib / "ref" / "notes.txt").write_text("mine", encoding="utf-8")
    bootstrap_download += [
        None,
        _tarball(
            {
                "reference/ref/All_SNPs_hg38_ref.tab.gz": b"snps",
                "ref/notes.txt": b"theirs",
                "reference/._All_SNPs_hg38_ref.tab.gz": b"appledouble",
                "__MACOSX/reference/ref/._x": b"metadata",
            }
        ),
    ]
    assert rp.download_bootstrap(str(lib))
    assert not bootstrap_download  # retried once after the failed attempt
    assert (lib / "ref" / "All_SNPs_hg38_ref.tab.gz").read_bytes() == b"snps"
    assert (lib / "ref" / "notes.txt").read_text(encoding="utf-8") == "mine"
    assert not (lib / BOOTSTRAP_FILENAME).exists()
    assert not (lib / "reference").exists() and not (lib / "__MACOSX").exists()
    assert (lib / "ploidy_hg19.txt").is_file() and (lib / "ploidy_hg38.txt").is_file()

    # Installed now: a second run downloads nothing.
    assert rp.download_bootstrap(str(lib))


def test_bootstrap_gives_up_after_three_failed_downloads(tmp_path, bootstrap_download):
    bootstrap_download += [None, None, None]
    assert not rp.download_bootstrap(str(tmp_path / "lib"))
    assert not bootstrap_download
    assert not (tmp_path / "lib" / "ploidy_hg38.txt").exists()


def test_corrupt_bootstrap_archive_fails(tmp_path, bootstrap_download):
    bootstrap_download.append(b"<html>not a tarball</html>")
    assert not rp.download_bootstrap(str(tmp_path))
    assert not rp.bootstrap_has_support_assets(str(tmp_path))


def test_flattening_keeps_conflicting_duplicates_in_place(tmp_path, caplog):
    nested = tmp_path / "reference" / "ref"
    nested.mkdir(parents=True)
    (tmp_path / "ref").mkdir()
    for name, ours, theirs in [("same.txt", "a", "a"), ("diff.txt", "a", "b")]:
        (tmp_path / "ref" / name).write_text(ours, encoding="utf-8")
        (nested / name).write_text(theirs, encoding="utf-8")
    (tmp_path / "ref" / "sub").mkdir()
    (nested / "sub").write_text("a file where a directory is", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        rp.normalize_bootstrap_layout(str(tmp_path))
    assert sorted(p.name for p in nested.iterdir()) == ["diff.txt", "sub"]
    assert (tmp_path / "ref" / "diff.txt").read_text(encoding="utf-8") == "a"
    assert "Leaving duplicate bootstrap file in place" in caplog.text


# Library paths of files spread across the bootstrap (in archive order, the
# chains come first).
_BOOTSTRAP = {
    "chm13v2-grch38.chain.gz": b"chain",
    "hg19-chm13v2.chain.gz": b"chain",
    "xgen_plus_spikein.GRCh38num.bed": b"bed",
}


def test_an_old_bootstrap_is_recognized_only_when_complete(tmp_path):
    assert not rp.bootstrap_has_support_assets(str(tmp_path / "missing"))
    assert not rp.bootstrap_has_support_assets(str(tmp_path))
    for name in _BOOTSTRAP:
        _touch(tmp_path / name)
    assert rp.bootstrap_has_support_assets(str(tmp_path))
    for name in _BOOTSTRAP:
        (tmp_path / name).rename(tmp_path / "aside")
        assert not rp.bootstrap_has_support_assets(str(tmp_path)), name
        (tmp_path / "aside").rename(tmp_path / name)
    for leftover in ("", ".partial", ".partial.segments", ".partial.source"):
        _touch(tmp_path / f"{BOOTSTRAP_FILENAME}{leftover}")  # interrupted run
        assert not rp.bootstrap_has_support_assets(str(tmp_path)), leftover
        (tmp_path / f"{BOOTSTRAP_FILENAME}{leftover}").unlink()


def test_a_legacy_uncompressed_pre_marker_bootstrap_is_still_recognized(tmp_path):
    """Pre-marker libraries shipped uncompressed T2T chains; keep recognizing them."""
    for name in (
        "chm13v2-grch38.chain",
        "hg19-chm13v2.chain",
        "microarray/raw_file_templates/head/MyHeritage_V2.csv",
        "xgen_plus_spikein.GRCh38num.bed",
    ):
        _touch(tmp_path / name)
    assert rp.bootstrap_has_support_assets(str(tmp_path))


def test_deleting_a_genome_keeps_an_old_bootstrap_installed_review_514(tmp_path):
    """genomes/hs38_ncnt.csv, which a v0.1.0 bootstrap also shipped, stays
    when hs38 is deleted; the library stays bootstrapped."""
    for name in [*_BOOTSTRAP, "genomes/hs38_ncnt.csv", "genomes/hs38.fa.gz"]:
        _touch(tmp_path / name)
    library_removal.remove_genome(tmp_path / "genomes", "hs38.fa.gz")
    assert not (tmp_path / "genomes" / "hs38.fa.gz").exists()
    assert rp.bootstrap_has_support_assets(str(tmp_path))


def test_a_hand_downloaded_bootstrap_asset_is_not_a_leftover_review_514(tmp_path):
    """Only the file data get bootstrap writes marks an unfinished run, not the
    release asset a user saved into the library."""
    _touch(tmp_path / ".bootstrap-0.2.0")
    _touch(tmp_path / "wgsextract-reference-bootstrap-0.2.0.tar.gz")
    assert rp.bootstrap_has_support_assets(str(tmp_path))


def test_a_leftover_ybrowse_vcf_is_not_a_bootstrap_issue_509(tmp_path):
    """Bootstrap v0.2.0 dropped the YBrowse VCFs; they no longer signal it."""
    _touch(tmp_path / "snps_hg38.vcf.gz", tmp_path / "snps_grch38.vcf.gz")
    assert not rp.bootstrap_has_support_assets(str(tmp_path))


def _serve_bootstrap(monkeypatch, server, published: bytes) -> None:
    from wgsextract_cli.core import constants

    monkeypatch.setattr(constants, "BOOTSTRAP_URL", server.url_for("bootstrap.tgz"))
    monkeypatch.setattr(
        constants, "BOOTSTRAP_SHA256", hashlib.sha256(published).hexdigest()
    )
    monkeypatch.setattr(downloads.time, "sleep", lambda s: None)


def test_bootstrap_is_verified_against_its_pin_issue_509(tmp_path, monkeypatch):
    published = _tarball({"reference/hg19-chm13v2.chain": b"chain"})
    tampered = _tarball({"reference/hg19-chm13v2.chain": b"other"})
    lib = tmp_path / "lib"
    with serving(None, {"bootstrap.tgz": tampered}) as server:
        _serve_bootstrap(monkeypatch, server, published)
        assert not rp.download_bootstrap(str(lib))
    assert not rp.bootstrap_has_support_assets(str(lib))
    assert not (lib / "hg19-chm13v2.chain").exists()

    with serving(None, {"bootstrap.tgz": published}) as server:
        _serve_bootstrap(monkeypatch, server, published)
        assert rp.download_bootstrap(str(lib))
    assert (lib / "hg19-chm13v2.chain").read_bytes() == b"chain"
    assert rp.bootstrap_has_support_assets(str(lib))


def test_bootstrap_upgrades_v020_library_without_overwriting_existing(
    tmp_path, monkeypatch
):
    from wgsextract_cli.core import constants

    lib = tmp_path / "lib"
    _touch(lib / ".bootstrap-0.2.0")
    (lib / "00README.txt").write_bytes(b"v0.2.0 readme\r\n")
    existing = lib / "microarray/raw_file_templates/body/23andMe_V3.txt"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"existing-v3\n")
    stale_delta = lib / "microarray/raw_file_templates/body/Genera_V1.csv.delta.gz"
    stale_delta.write_bytes(b"old-v03-delta\n")
    assert rp.bootstrap_has_support_assets(str(lib))
    assert not rp.bootstrap_is_current(str(lib))

    published = _tarball(
        {
            "reference/00README.txt": b"v0.4.0 readme\r\n",
            "reference/microarray/raw_file_templates/body/23andMe_V3.txt": b"existing-v3\n",
            "reference/microarray/raw_file_templates/body/Genera_V1.csv.delta.gz": b"rebased-v04-delta\n",
            "reference/microarray/raw_file_templates/body/MyHeritage_V3.csv.gz": b"v5-add\n",
        }
    )
    with serving(None, {"bootstrap.tgz": published}) as server:
        _serve_bootstrap(monkeypatch, server, published)
        assert rp.download_bootstrap(str(lib))
    # Updated README and rebased templates replace older copies cleanly; nested reference/ is removed.
    assert (lib / "00README.txt").read_bytes() == b"v0.4.0 readme\r\n"
    assert not (lib / "reference").exists()
    assert existing.read_bytes() == b"existing-v3\n"
    assert stale_delta.read_bytes() == b"rebased-v04-delta\n"
    assert (
        lib / "microarray/raw_file_templates/body/MyHeritage_V3.csv.gz"
    ).read_bytes() == b"v5-add\n"
    assert (lib / f".bootstrap-{constants.BOOTSTRAP_VERSION}").is_file()
    assert rp.bootstrap_is_current(str(lib))


# --- ploidy files -------------------------------------------------------------


def _ploidy_rules(path: Path) -> list[list[str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.split() for line in lines if line.strip() and line[0] != "#"]


@needs_tools("bcftools")
def test_ploidy_files_make_male_x_haploid_and_keep_existing(tmp_path):
    custom_rules = "chrX 10001 2781479 M 2\n* * * M 2\n"
    (tmp_path / "ploidy_hg19.txt").write_text(custom_rules, encoding="utf-8")
    assert rp.install_ploidy_files(str(tmp_path))
    assert (tmp_path / "ploidy_hg19.txt").read_text(encoding="utf-8") == custom_rules
    rules = _ploidy_rules(tmp_path / "ploidy_hg38.txt")
    assert ["X", "2781480"] == rules[1][:2] and rules[1][3:] == ["M", "1"]
    assert ["*", "*", "*", "M", "2"] in rules


def test_ploidy_falls_back_to_templates_without_bcftools(tmp_path, monkeypatch):
    def no_bcftools(*args, **kwargs):
        raise FileNotFoundError("bcftools")

    monkeypatch.setattr(rp, "run_command", no_bcftools)
    assert rp.install_ploidy_files(str(tmp_path))
    assert (tmp_path / "ploidy_hg19.txt").read_text(
        encoding="utf-8"
    ) == rp._PLOIDY_TEMPLATES["GRCh37"]


def test_ploidy_write_failure_is_reported(tmp_path):
    (tmp_path / "ploidy_hg38.txt").mkdir()
    assert not rp.install_ploidy_files(str(tmp_path))
    assert (tmp_path / "ploidy_hg19.txt").is_file()


def test_2758_empty_ploidy_file_is_not_installed_and_is_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.commands.ref.library_status import _ploidy_status
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    def no_bcftools(*args, **kwargs):
        raise FileNotFoundError("bcftools")

    monkeypatch.setattr(rp, "run_command", no_bcftools)

    hg19 = tmp_path / "ploidy_hg19.txt"
    hg38 = tmp_path / "ploidy_hg38.txt"
    hg19.write_text("", encoding="utf-8")
    hg38.write_text("  \n\t\n", encoding="utf-8")

    status_before = _ploidy_status(str(tmp_path))
    assert not status_before["installed"]
    assert status_before["files"] == {"hg19": "", "hg38": ""}

    generic = tmp_path / "ploidy.txt"
    generic.write_text("", encoding="utf-8")
    lib = ReferenceLibrary(str(tmp_path))
    assert lib.ploidy_file is None
    generic.unlink()

    assert rp.install_ploidy_files(str(tmp_path))
    assert hg19.read_text(encoding="utf-8") == rp._PLOIDY_TEMPLATES["GRCh37"]
    assert hg38.read_text(encoding="utf-8") == rp._PLOIDY_TEMPLATES["GRCh38"]
    status_after = _ploidy_status(str(tmp_path))
    assert status_after["installed"]
    assert status_after["files"] == {"hg19": str(hg19), "hg38": str(hg38)}
    assert set(tmp_path.iterdir()) == {hg19, hg38}


def test_2758_ploidy_write_failure_leaves_no_empty_or_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_bcftools(*args, **kwargs):
        raise FileNotFoundError("bcftools")

    def interrupted_replace(*args, **kwargs):
        raise OSError("simulated crash before publish")

    monkeypatch.setattr(rp, "run_command", no_bcftools)
    monkeypatch.setattr(
        "wgsextract_cli.core.atomic_output.os.replace", interrupted_replace
    )

    assert not rp.install_ploidy_files(str(tmp_path))
    assert not (tmp_path / "ploidy_hg19.txt").exists()
    assert not (tmp_path / "ploidy_hg38.txt").exists()
    assert list(tmp_path.iterdir()) == []


def test_2758_unreadable_ploidy_file_is_not_overwritten_and_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from wgsextract_cli.core.dataless_io import OnlineOnlyError

    def no_bcftools(*args, **kwargs):
        raise FileNotFoundError("bcftools")

    monkeypatch.setattr(rp, "run_command", no_bcftools)

    hg19 = tmp_path / "ploidy_hg19.txt"
    hg19.write_text("* * * M 2\n", encoding="utf-8")
    original_inode = hg19.stat().st_ino
    use_chmod = os.name == "posix" and os.geteuid() != 0
    if use_chmod:
        hg19.chmod(0o000)
        try:
            assert not rp.install_ploidy_files(str(tmp_path))
        finally:
            hg19.chmod(0o644)
    else:
        real_read_text = Path.read_text

        def denied_read_text(self, *args, **kwargs):
            if self == hg19:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return real_read_text(self, *args, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "read_text", denied_read_text)
            assert not rp.install_ploidy_files(str(tmp_path))

    assert hg19.read_text(encoding="utf-8") == "* * * M 2\n"
    assert hg19.stat().st_ino == original_inode
    assert (tmp_path / "ploidy_hg38.txt").read_text(
        encoding="utf-8"
    ) == rp._PLOIDY_TEMPLATES["GRCh38"]

    # Online-only placeholder (even 0-byte) is detected before opening/size check and never overwritten.
    with monkeypatch.context() as scoped:
        scoped.setattr(rp, "is_cloud_offline_path", lambda path: Path(path) == hg19)
        if use_chmod:
            hg19.chmod(0o000)
        try:
            with pytest.raises(OnlineOnlyError):
                rp.install_ploidy_files(str(tmp_path))
        finally:
            if use_chmod:
                hg19.chmod(0o644)
        assert hg19.read_text(encoding="utf-8") == "* * * M 2\n"
        assert hg19.stat().st_ino == original_inode

        hg19.write_bytes(b"")
        zero_inode = hg19.stat().st_ino
        with pytest.raises(OnlineOnlyError):
            rp.install_ploidy_files(str(tmp_path))
        assert hg19.stat().st_ino == zero_inode
        assert hg19.read_bytes() == b""

    # An ordinary local 0-byte ploidy file still regenerates cleanly.
    assert rp.install_ploidy_files(str(tmp_path))
    assert hg19.read_text(encoding="utf-8") == rp._PLOIDY_TEMPLATES["GRCh37"]


def test_2758_online_only_ploidy_placeholder_falls_back_to_valid_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from wgsextract_cli.commands.ref.library_status import _ploidy_status
    from wgsextract_cli.core.ref_library import assets
    from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    root_hg38 = tmp_path / "ploidy_hg38.txt"
    local_hg38 = downloads / "ploidy_hg38.txt"
    root_generic = tmp_path / "ploidy.txt"
    local_generic = downloads / "ploidy.txt"
    root_hg38.write_text("placeholder bytes\n", encoding="utf-8")
    local_hg38.write_text("* * * M 2\n", encoding="utf-8")
    root_generic.write_text("placeholder bytes\n", encoding="utf-8")
    local_generic.write_text("* * * M 2\n", encoding="utf-8")

    placeholders = {root_hg38, root_generic}
    monkeypatch.setattr(
        assets, "is_cloud_offline_path", lambda path: Path(path) in placeholders
    )
    use_chmod = os.name == "posix" and os.geteuid() != 0
    if use_chmod:
        for path in placeholders:
            path.chmod(0o000)
    try:
        assert assets.first_installed_ploidy_file([root_hg38, local_hg38]) == str(
            local_hg38
        )
        assert _ploidy_status(str(tmp_path))["files"]["hg38"] == str(local_hg38)
        assert ReferenceLibrary(str(tmp_path)).ploidy_file == str(local_generic)

        # When no local file exists, the placeholder is still returned without opening it.
        local_hg38.unlink()
        assert assets.first_installed_ploidy_file([root_hg38, local_hg38]) == str(
            root_hg38
        )
    finally:
        if use_chmod:
            for path in placeholders:
                path.chmod(0o644)


@needs_tools("bcftools")
def test_ploidy_files_cover_chr_named_references(tmp_path):
    assert rp.install_ploidy_files(str(tmp_path))
    for build in ("hg19", "hg38"):
        chroms = {r[0] for r in _ploidy_rules(tmp_path / f"ploidy_{build}.txt")}
        assert {"chrX", "chrY", "chrM"} <= chroms


@pytest.mark.parametrize(
    "content, expected",
    [
        ("* * * M 2\n", True),
        ("chrX 10001 2781479 M 2\n", True),
        ("# comment\nY 1 57227415 F 0\n* * * * 2\n", True),
        ("X 1 60000 M\n", False),  # truncated 4-field row
        ("X 1 60000 M 1\nX 2699521 154931043 M\n", False),  # valid row + truncated row
        ("X 1 60000 M two\n", False),  # non-integer ploidy
        ("X 1 60000 M -1\n", False),  # negative ploidy
        ("chrX 2781479 10001 M 2\n", False),  # inverted coordinates
        ("chrX 0 2781479 M 2\n", False),  # zero FROM coordinate
        ("chrX * 100 M 1\n", False),  # mixed wildcard FROM
        ("chrX 1 * M 1\n", False),  # mixed wildcard TO
        ("chrX * * M 1\n", False),  # named chrom with wildcard coords
        ("* 1 100 M 1\n", False),  # wildcard chrom with numeric coords
        ("chrX 1 100 M 2 extra\n", False),  # too many fields
        ("# only comments\n\n", False),
    ],
)
def test_2764_has_ploidy_content_validates_bcftools_five_field_rows(
    content: str, expected: bool
) -> None:
    from wgsextract_cli.core.ref_library.assets import has_ploidy_content

    assert has_ploidy_content(content) is expected


def test_2764_install_ploidy_files_regenerates_truncated_ploidy_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_bcftools(*args, **kwargs):
        raise FileNotFoundError("bcftools")

    monkeypatch.setattr(rp, "run_command", no_bcftools)

    hg19 = tmp_path / "ploidy_hg19.txt"
    hg38 = tmp_path / "ploidy_hg38.txt"
    hg19.write_text("X 1 60000 M\n", encoding="utf-8")
    custom_hg38 = "chrX 10001 2781479 M 2\n* * * M 2\n"
    hg38.write_text(custom_hg38, encoding="utf-8")

    assert rp.install_ploidy_files(str(tmp_path))
    assert hg19.read_text(encoding="utf-8") == rp._PLOIDY_TEMPLATES["GRCh37"]
    assert hg38.read_text(encoding="utf-8") == custom_hg38


# --- gnomAD -------------------------------------------------------------------

_VCF = (
    b"##fileformat=VCFv4.2\n##contig=<ID=chr1,length=1000>\n"
    b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t100\t.\tA\tG\t.\t.\t.\n"
)


@needs_htslib
def test_gnomad_downloads_are_indexed_and_failures_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rp, "GNOMAD_URLS", {"hg38": "https://x/38.bgz", "hg19": "https://x/19.bgz"}
    )
    _fake_download(
        monkeypatch, {"https://x/38.bgz": _bgzip(_VCF), "https://x/19.bgz": None}
    )
    assert not rp.download_gnomad(str(tmp_path))
    assert (tmp_path / "downloads" / "gnomad_hg38.vcf.bgz.tbi").is_file()
    assert not (tmp_path / "downloads" / "gnomad_hg19.vcf.bgz").exists()

    _fake_download(monkeypatch, {"https://x/38.bgz": _VCF, "https://x/19.bgz": None})
    (tmp_path / "downloads" / "gnomad_hg38.vcf.bgz.tbi").unlink()
    assert not rp.download_gnomad(str(tmp_path))  # plain VCF: tabix refuses it
    assert not (tmp_path / "downloads" / "gnomad_hg38.vcf.bgz.tbi").exists()

    cancel = threading.Event()
    cancel.set()
    assert not rp.download_gnomad(str(tmp_path), cancel_event=cancel)


@pytest.mark.parametrize("alias, name", [("GRCh37", "hg19"), ("GRCh38", "hg38")])
def test_old_template_ploidy_file_is_replaced(tmp_path, alias, name):
    old = tmp_path / f"ploidy_{name}.txt"
    old.write_text(rp._OLD_PLOIDY_TEMPLATES[alias], encoding="utf-8")
    assert rp.install_ploidy_files(str(tmp_path))
    assert "chrX" in old.read_text(encoding="utf-8")


@needs_tools("bcftools")
@pytest.mark.parametrize("alias", ["GRCh37", "GRCh38"])
def test_template_matches_bcftools_definition(alias):
    """The fallback for when bcftools can't be asked is bcftools' own table."""

    def rules(text):
        return [line.split() for line in text.splitlines() if line.strip()]

    result = rp.run_command(
        ["bcftools", "call", "--ploidy", f"{alias}?"],
        capture_output=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    external = (result.stdout or "") + (result.stderr or "")
    assert "chrX" in external and "*" in external, external
    assert rules(external) == rules(rp._PLOIDY_TEMPLATES[alias])
    assert rules(rp._ploidy_content(alias)) == rules(external)


@needs_htslib
def test_ensure_bgzf_refuses_a_zip_of_several_files(tmp_path):
    path = tmp_path / "ref.fa.gz"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("a.fa", FASTA)
        z.writestr("b.fa", FASTA)
    with pytest.raises(WGSExtractError, match="zip of 2 files"):
        ensure_bgzf(str(path))
    assert not (tmp_path / "ref.fa.gz.tmp.gz").exists()


@needs_htslib
@pytest.mark.parametrize("encrypted", [True, False])
@pytest.mark.parametrize("filename", ["ref.zip", "ref.fa.gz"])
def test_bgzf_decoder_failure_preserves_the_archive(tmp_path, encrypted, filename):
    path = tmp_path / filename
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ref.fa", FASTA)
    payload = bytearray(path.read_bytes())
    central = payload.index(b"PK\x01\x02")
    # The standard library cannot write encrypted/unsupported ZIP members.
    # Set their header fields to exercise the real decoder's failure paths.
    if encrypted:
        struct.pack_into("<H", payload, 6, 1)
        struct.pack_into("<H", payload, central + 8, 1)
    else:
        struct.pack_into("<H", payload, 8, 99)
        struct.pack_into("<H", payload, central + 10, 99)
    path.write_bytes(payload)

    with pytest.raises(WGSExtractError, match="Could not decompress"):
        ensure_bgzf(str(path))

    assert path.read_bytes() == payload
    assert not Path(str(path) + ".tmp.gz").exists()
    if not filename.endswith(".gz"):
        assert not Path(str(path) + ".gz").exists()


def test_an_interrupted_bootstrap_extraction_is_resumed_review_514(
    tmp_path, monkeypatch, fake_bootstrap_downloads
):
    """A disk that fills up after the chains are extracted must not leave the
    library reported as bootstrapped."""
    from wgsextract_cli import api

    published = _tarball({f"reference/{k}": v for k, v in _BOOTSTRAP.items()})
    lib = tmp_path / "lib"
    copy = shutil.copyfileobj

    def disk_fills_after_the_chains(source, target, *args):
        name = Path(target.name)
        if "reference" in name.parts and ".chain" not in name.name:
            raise OSError(errno.ENOSPC, "No space left on device")
        copy(source, target, *args)

    def installed() -> bool:
        status = api.ref.status(api.RefStatusParams(ref=lib))
        return status.details["bootstrap"]["installed"]

    with serving(None, {"bootstrap.tgz": published}) as server:
        _serve_bootstrap(monkeypatch, server, published)
        monkeypatch.setattr(shutil, "copyfileobj", disk_fills_after_the_chains)
        failed = api.data.get(
            api.DataGetParams(dataset="bootstrap", ref=lib), check=False
        )
        assert failed.exit_code != 0
        assert (lib / "reference" / "chm13v2-grch38.chain.gz").is_file()
        assert not installed()

        monkeypatch.setattr(shutil, "copyfileobj", copy)
        api.data.get(api.DataGetParams(dataset="bootstrap", ref=lib))
        assert len(server.gets()) == 1  # the verified leftover archive was reused
    assert installed()
    for name, data in _BOOTSTRAP.items():
        assert (lib / name).read_bytes() == data
    assert not (lib / BOOTSTRAP_FILENAME).exists()
    assert not list(lib.rglob("*.partial"))


@needs_htslib
def test_unwritable_n_count_table_does_not_fail_the_install(tmp_path, monkeypatch):
    """Review of #1271: recording N counts is optional; a write failure must
    not turn a verified install into an error."""
    _fake_download(monkeypatch, {_genome()["url"]: gzip.compress(FASTA)})
    monkeypatch.setattr(
        ncount_table, "add_to_library", Mock(side_effect=PermissionError("read-only"))
    )
    assert rp.download_and_process_genome(_genome(), str(tmp_path))
    assert get_genome_status("hs38.fa.gz", str(tmp_path)) == "installed"
