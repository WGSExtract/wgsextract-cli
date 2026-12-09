"""The unified library folder scan over HTTP (#2309): ``POST /v1/library/scan``
with quick limits, deep background scans with progress and cancel, links and
reference folders never followed, and empty-person creation (#2198)."""

from __future__ import annotations

import gzip
import io
import json
import os
import struct
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from tests.library_scan_helpers import (
    _files,
    _library,
    _scan,
    _scan_server,
    _until_done,
    _write_fastq,
    _write_raw_kit,
    _write_vcf,
)
from tests.server_helpers import TOKEN, Client, _serve
from wgsextract_cli.core import artifact_facts
from wgsextract_cli.core.alignment import cram_header
from wgsextract_cli.core.config import get_config_path, settings
from wgsextract_cli.core.mygenomes import facts as mygenomes_facts
from wgsextract_cli.core.mygenomes import files as mygenomes_files
from wgsextract_cli.core.mygenomes import scan as scan_module
from wgsextract_cli.core.mygenomes.walk import ScanLimits
from wgsextract_cli.server import library_scan_http
from wgsextract_cli.server.http_api import Server
from wgsextract_cli.server.http_request import MAX_BODY_BYTES
from wgsextract_cli.server.jobs import JobManager
from wgsextract_cli.server.operations import PathGuard


def _write_bam(
    path: Path, *, sample: str = "BAMSAMPLE", chr1_length: int = 248956422
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sam_header = (
        f"@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:{chr1_length}\n@RG\tID:rg1\tSM:{sample}\n"
    ).encode()
    payload = b"BAM\x01" + struct.pack("<i", len(sam_header)) + sam_header
    payload += struct.pack("<i", 0)
    with gzip.open(path, "wb") as stream:
        stream.write(payload)


def test_create_empty_person_lifecycle(tmp_path: Path) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    _write_fastq(intake / "Dana" / "sample_R1.fastq")

    with _serve(tmp_path, [managed], browse_roots=[intake]) as client:
        lib = _library(client)
        assert lib["people"] == []

        # Create named empty person with relationship and note
        status, created = client.request(
            "POST",
            "/library/people",
            {
                "version": lib["version"],
                "name": "Dana",
                "relationship": "Sister",
                "note": "Kit mailed last week",
            },
        )
        assert status == 200
        person_id = created["person_id"]
        assert created["version"] != lib["version"]

        # Empty person appears in GET /v1/library with zero files
        lib = _library(client)
        assert len(lib["people"]) == 1
        person = lib["people"][0]
        assert person["id"] == person_id
        assert person["name"] == "Dana"
        assert person["relationship"] == "Sister"
        assert person["note"] == "Kit mailed last week"
        assert person["files"] == []

        # Edit the empty person
        status, edited = client.request(
            "POST",
            f"/library/people/{person_id}",
            {
                "version": lib["version"],
                "name": "Dana Jones",
                "note": "Updated note",
                "relationship": "Sibling",
            },
        )
        assert status == 200
        lib = _library(client)
        assert lib["people"][0]["name"] == "Dana Jones"
        assert lib["people"][0]["note"] == "Updated note"

        # Register a file onto the previously empty person
        status, roots = client.request("GET", "/browse")
        assert status == 200
        [root] = [e["root"] for e in roots["entries"] if e["name"] == "intake"]
        status, listing = client.request("GET", f"/browse?root={root}&path=Dana")
        assert status == 200
        [listed] = [e for e in listing["entries"] if e["name"] == "sample_R1.fastq"]
        status, registered = client.request(
            "POST",
            "/library/register",
            {
                "root": listed["root"],
                "path": listed["path"],
                "file_version": listed["file_version"],
                "person_id": person_id,
                "version": lib["version"],
            },
        )
        assert status == 200
        assert registered["person_id"] == person_id
        lib = _library(client)
        assert len(lib["people"][0]["files"]) == 1

        # Remove person hides them from the library
        status, _ = client.request(
            "POST",
            f"/library/people/{person_id}/remove",
            {"version": lib["version"], "confirmed": True},
        )
        assert status == 200
        assert _library(client)["people"] == []


def test_create_person_validation_and_conflicts(tmp_path: Path) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    with _serve(tmp_path, [managed], browse_roots=[managed]) as client:
        lib = _library(client)
        # Missing auth
        status, _ = client.request(
            "POST",
            "/library/people",
            {"version": lib["version"], "name": "Unauth"},
            token=None,
        )
        assert status == 401
        # Empty / whitespace name
        status, _ = client.request(
            "POST",
            "/library/people",
            {"version": lib["version"], "name": "   "},
        )
        assert status == 400
        # Unknown field
        status, _ = client.request(
            "POST",
            "/library/people",
            {"version": lib["version"], "name": "Alice", "extra": 1},
        )
        assert status == 400
        # Stale version
        status, problem = client.request(
            "POST",
            "/library/people",
            {"version": "0" * 64, "name": "Alice"},
        )
        assert status == 409
        assert problem["error"]["code"] == "library_changed"


def test_quick_scan_scoping_links_and_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    outside = tmp_path / "outside"
    _write_vcf(outside / "secret.vcf", sample="SECRET")
    _write_fastq(intake / "ok" / "a_R1.fastq")
    _write_fastq(intake / "deep" / "l1" / "l2" / "b_R1.fastq")
    if sys.platform != "win32":
        os.symlink(outside / "secret.vcf", intake / "ok" / "link.vcf")
        os.symlink(outside, intake / "link_dir")

    with _scan_server(tmp_path, intake) as client:
        status, _ = client.request(
            "POST", "/library/scan", {"path": str(intake)}, token=None
        )
        assert status == 401
        status, problem = _scan(client, outside)
        assert (status, problem["error"]["code"]) == (403, "path_not_allowed")
        status, problem = _scan(client, intake / "missing_dir")
        assert (status, problem["error"]["code"]) == (404, "not_found")
        status, problem = _scan(client, intake, depth="deeper")
        assert (status, problem["error"]["code"]) == (400, "usage")

        # Links in the scanned tree are never followed
        status, result = _scan(client, intake)
        assert status == 200, result
        assert result["depth"] == "quick"
        assert "limited" not in result
        assert set(_files(result)) == {"a_R1.fastq", "b_R1.fastq"}
        assert "secret" not in str(result).lower()
        assert result.get("skipped_links") == (None if sys.platform == "win32" else 2)

        # The depth limit reports itself
        monkeypatch.setattr(
            library_scan_http, "QUICK_LIMITS", ScanLimits(1, None, None)
        )
        status, shallow = _scan(client, intake)
        assert status == 200
        assert shallow["limited"] == {"reason": "depth", "limit": 1}
        assert set(_files(shallow)) == {"a_R1.fastq"}

        # So does the file limit
        monkeypatch.setattr(library_scan_http, "QUICK_LIMITS", ScanLimits(8, None, 1))
        status, capped = _scan(client, intake)
        assert status == 200
        assert capped["limited"] == {"reason": "files", "limit": 1}
        assert len(_files(capped)) == 1


def test_a_quick_plan_over_the_request_limit_imports_by_scan_id(tmp_path: Path) -> None:
    intake = tmp_path / "intake"
    sample = intake / "Alice" / "LAB1234_R1.fastq"
    _write_fastq(sample)
    empty = intake / "empty"
    empty.mkdir()
    for number in range(9_000):
        (sample.parent / f"LAB1234_{number:05}_report.log").touch()

    with _scan_server(tmp_path, intake) as client:
        version = _library(client)["version"]
        status, replaced = _scan(client, empty)
        assert status == 200, replaced
        status, plan = _scan(client, intake)
        assert status == 200, plan
        assert "limited" not in plan
        assert "fingerprints" not in plan
        assert len(json.dumps(plan).encode()) > MAX_BODY_BYTES
        [proposal] = plan["entries"]
        assert len(proposal["files"]) == 9_001
        [fastq] = [f for f in proposal["files"] if f["role"] == "fastq"]
        body = {
            "version": version,
            "scan_id": plan["scan_id"],
            "decisions": [
                {"key": proposal["key"], "name": "Alice", "lab": [fastq["id"]]}
            ],
        }
        assert len(json.dumps(body).encode()) < 512
        status, gone = client.request(
            "POST", "/library/import", {**body, "scan_id": replaced["scan_id"]}
        )
        assert (status, gone["error"]["code"]) == (404, "not_found")
        status, imported = client.request("POST", "/library/import", body)
        assert status == 200, imported
        [person] = _library(client)["people"]
        assert [f["name"] for f in person["files"]] == [sample.name]
        status, gone = client.request(
            "POST", "/library/import", {**body, "version": imported["version"]}
        )
        assert (status, gone["error"]["code"]) == (404, "not_found")

        status, discarded = _scan(client, empty)
        assert status == 200, discarded
        status, cancelled = client.request(
            "DELETE", f"/library/scan/{discarded['scan_id']}"
        )
        assert status == 200 and cancelled["state"] == "cancelled"
        status, gone = client.request(
            "POST",
            "/library/import",
            {
                "version": imported["version"],
                "scan_id": discarded["scan_id"],
                "decisions": [],
            },
        )
        assert (status, gone["error"]["code"]) == (404, "not_found")


def test_quick_scan_path_lookup_stops_after_the_matching_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    folder = intake / "Alice"
    _write_fastq(folder / "AL123_R1.fastq")
    real_scandir = os.scandir
    looked_up = []

    @contextmanager
    def stop_at_match(path: Any = ".") -> Iterator[Any]:
        with real_scandir(path) as entries:
            if isinstance(path, int) or Path(path) != intake.resolve():
                yield entries
                return

            def listing() -> Iterator[os.DirEntry[str]]:
                looked_up.append(path)
                yield next(entries)
                raise AssertionError("scan-path lookup read past the matching folder")

            yield listing()

    with _scan_server(tmp_path, intake) as client:
        with monkeypatch.context() as patches:
            patches.setattr(os, "scandir", stop_at_match)
            status, result = _scan(client, folder)
        assert status == 200, result
        assert set(_files(result)) == {"AL123_R1.fastq"}
        assert looked_up == [intake.resolve()]


def test_scan_routes_are_blocked_on_a_remote_server(tmp_path: Path) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    intake = tmp_path / "intake"
    _write_fastq(intake / "sample_R1.fastq")

    guard = PathGuard([managed])
    manager = JobManager(
        tmp_path / "state" / "jobs",
        config_path=get_config_path(),
        allowed=[managed],
    )
    server = Server(
        0,
        TOKEN,
        manager,
        guard,
        browse_guard=PathGuard([intake]),
        mygenomes_root=managed,
    )
    server.loopback = False
    server.allowed_hosts = frozenset({server.bind_url.removeprefix("http://")})
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        client = Client(server.url)
        scan_id = "0" * 32
        # Repeat across connections so unread POST bodies cannot trigger TCP RST
        # on Windows before the client reads the 403 (#2336).
        for _ in range(4):
            for method, route, body in (
                ("POST", "/library/scan", {"path": str(intake)}),
                ("POST", "/library/scan", {"path": str(intake), "depth": "deep"}),
                ("GET", f"/library/scan/{scan_id}", None),
                ("DELETE", f"/library/scan/{scan_id}", None),
                (
                    "POST",
                    "/library/import",
                    {"version": "0" * 64, "scan_id": scan_id, "decisions": []},
                ),
            ):
                status, refused = client.request(method, route, body)
                assert (status, refused["error"]["code"]) == (
                    403,
                    "library_read_only",
                ), (method, route)

        status, lib = client.request("GET", "/library")
        assert status == 200
        status, create_err = client.request(
            "POST",
            "/library/people",
            {"version": lib["version"], "name": "Remote"},
        )
        assert status == 403
        assert create_err["error"]["code"] == "library_read_only"
    finally:
        server.shutdown()
        server.server_close()
        manager.shutdown()


def test_scan_is_documented_in_openapi(tmp_path: Path) -> None:
    intake = tmp_path / "intake"
    intake.mkdir()
    with _scan_server(tmp_path, intake) as client:
        status, openapi = client.request("GET", "/openapi.json")
        assert status == 200
        paths = openapi["paths"]
        assert "/v1/library/folder-scan" not in paths
        assert "202" in paths["/v1/library/scan"]["post"]["responses"]
        assert set(paths["/v1/library/scan/{id}"]) == {"get", "delete"}
        assert "post" in paths["/v1/library/people"]
        request = openapi["components"]["schemas"]["LibraryScanRequest"]
        assert request["properties"]["depth"]["enum"] == ["quick", "deep"]


def test_scan_skips_header_only_templates_under_head_and_header(tmp_path: Path) -> None:
    intake = tmp_path / "intake"
    (intake / "head").mkdir(parents=True)
    (intake / "header").mkdir(parents=True)
    # Header-only templates classified as RAW from column headers must be excluded
    (intake / "head" / "23andme_v5.txt").write_text(
        "# This data file generated by 23andMe\n"
        "# rsid\tchromosome\tposition\tgenotype\n",
        encoding="utf-8",
    )
    (intake / "header" / "ancestry_v2.txt").write_text(
        "# AncestryDNA raw data download\n"
        "rsid\tchromosome\tposition\tallele1\tallele2\n",
        encoding="utf-8",
    )
    # Real microarray raw file with marker rows must still be offered
    _write_raw_kit(intake / "Kits" / "genome_Carol_Smith_v5_Full_20240101.txt")
    # Real data file even if placed under head/ has marker rows, so it is kept
    _write_raw_kit(intake / "head" / "23andme_real.txt")

    with _scan_server(tmp_path, intake) as client:
        for layout in ("auto", "single-tester"):
            status, result = _scan(client, intake, layout=layout)
            assert status == 200
            assert set(_files(result)) == {
                "genome_Carol_Smith_v5_Full_20240101.txt",
                "23andme_real.txt",
            }, layout


def test_scan_reads_facts_from_open_stream_without_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    _write_vcf(intake / "Alice" / "alice_calls.vcf", sample="ALICE_SAFE")
    _write_bam(intake / "Alice" / "alice_aligned.bam", sample="ALICE_SAFE")
    _write_raw_kit(intake / "Kits" / "genome_Carol_Smith_v5_Full_20240101.txt")

    def _forbid_reopen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("scan must read facts from the open verified stream")

    monkeypatch.setattr(mygenomes_facts, "file_facts", _forbid_reopen)
    monkeypatch.setattr(artifact_facts, "read_header", _forbid_reopen)
    monkeypatch.setattr(cram_header, "read_cram_header", _forbid_reopen)
    monkeypatch.setattr(mygenomes_files, "microarray_vendor", _forbid_reopen)
    monkeypatch.setattr(mygenomes_files, "classify", _forbid_reopen)

    with _scan_server(tmp_path, intake) as client:
        status, result = _scan(client, intake)
        assert status == 200, result
        files = _files(result)
        assert files["alice_calls.vcf"]["role"] == "vcf"
        assert files["alice_aligned.bam"]["role"] == "alignment"
        assert files["genome_Carol_Smith_v5_Full_20240101.txt"]["role"] == "microarray"


class _CountingStream(io.BufferedIOBase):
    """Binary stream wrapper counting raw bytes read from the underlying stream."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return self._inner.seekable()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._inner.seek(offset, whence)

    def tell(self) -> int:
        return self._inner.tell()

    def read(self, size: int | None = -1) -> bytes:
        data = self._inner.read(-1 if size is None else size)
        self.bytes_read += len(data)
        return data

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def fileno(self) -> int:
        return self._inner.fileno()


def test_raw_gzip_unterminated_fname_is_byte_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Damaged .raw.gz: valid gzip magic + FNAME flag (0x08) followed by 4 MiB of
    # non-NUL bytes so an unbounded GzipFile header read would scan the whole file.
    payload_size = 4 << 20
    damaged_bytes = b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03" + (b"A" * payload_size)
    max_expected = mygenomes_files._SNIFF_BYTES + artifact_facts._raw_budget(
        mygenomes_files._SNIFF_BYTES
    )
    assert payload_size > max_expected * 2

    # 1. Direct stream check on mygenomes.files.microarray_vendor_stream
    counting = _CountingStream(io.BytesIO(damaged_bytes))
    assert mygenomes_files.microarray_vendor_stream(counting, "damaged.raw.gz") is None
    assert not counting.closed
    assert counting.bytes_read <= max_expected

    # 2. End-to-end scan with both damaged and valid .raw.gz files
    intake = tmp_path / "intake"
    (intake / "Kits").mkdir(parents=True)
    (intake / "Kits" / "damaged.raw.gz").write_bytes(damaged_bytes)
    valid_path = intake / "Kits" / "genome_Carol_Smith_v5_Full_20240101.raw.gz"
    with gzip.open(valid_path, "wb") as stream:
        stream.write(
            b"# This data file generated by 23andMe\n"
            b"# rsid\tchromosome\tposition\tgenotype\n"
            b"rs1\t1\t1000\tAA\n"
            b"rs2\t1\t2000\tAG\n"
            b"rs3\t1\t3000\tGG\n"
            b"rs4\t1\t4000\tCC\n"
        )

    real_classify = scan_module.classify_stream
    damaged_reads: list[int] = []

    def _counting_classify(
        stream: BinaryIO, name: str
    ) -> tuple[mygenomes_files.Role, bool]:
        if name == "damaged.raw.gz":
            wrapped = _CountingStream(stream)
            try:
                return real_classify(wrapped, name)  # type: ignore[arg-type]
            finally:
                damaged_reads.append(wrapped.bytes_read)
        return real_classify(stream, name)

    monkeypatch.setattr(scan_module, "classify_stream", _counting_classify)

    with _scan_server(tmp_path, intake) as client:
        status, result = _scan(client, intake)
        assert status == 200
        assert damaged_reads, "damaged.raw.gz should be opened during scan"
        assert max(damaged_reads) < payload_size // 2
        files = _files(result)
        assert files["genome_Carol_Smith_v5_Full_20240101.raw.gz"]["role"] == (
            "microarray"
        )
        assert "damaged.raw.gz" not in files


def test_scan_excludes_reference_roots_and_templates_as_starting_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    intake = tmp_path / "intake"
    # Normal person file
    _write_vcf(intake / "Alice" / "alice_snps.vcf", sample="ALICE")
    # Configured reference root (and nested folder inside it)
    configured_ref = intake / "custom_ref_root"
    _write_vcf(configured_ref / "hg38_sites.vcf", sample="REF1")
    _write_vcf(configured_ref / "nested" / "dbsnp.vcf", sample="REF2")
    # raw_file_templates (and subfolder inside it) with real-looking data
    _write_raw_kit(intake / "raw_file_templates" / "23andme_v5_full.txt")
    _write_vcf(intake / "raw_file_templates" / "sub" / "template.vcf", sample="TPL")
    # Structural reference_folder (reflib with genomes/ and downloads/)
    (intake / "reflib" / "downloads").mkdir(parents=True)
    _write_vcf(intake / "reflib" / "genomes" / "grch38_sites.vcf", sample="REFLIB")

    monkeypatch.setitem(settings, "reference_library", str(configured_ref.resolve()))

    with _scan_server(tmp_path, intake) as client:
        # Parent scan still returns Alice and skips all reference/template folders
        for depth in ("quick", "deep"):
            status, parent = _scan(client, intake, depth=depth)
            if depth == "deep":
                assert status == 202
                parent = _until_done(client, parent["scan_id"])["plan"]
            assert status in (200, 202)
            assert set(_files(parent)) == {"alice_snps.vcf"}, depth

        # Scanning a reference or template folder directly offers zero files
        for folder in (
            configured_ref,
            configured_ref / "nested",
            intake / "raw_file_templates",
            intake / "raw_file_templates" / "sub",
            intake / "reflib",
            intake / "reflib" / "genomes",
        ):
            status, empty = _scan(client, folder)
            assert status == 200, f"failed for {folder}: {empty}"
            assert empty["entries"] == empty["singlets"] == [], folder

        # A missing path inside an excluded folder is still 404 not_found
        status, missing = _scan(client, intake / "raw_file_templates" / "missing")
        assert (status, missing["error"]["code"]) == (404, "not_found")
