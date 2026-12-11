"""Library grouping, readiness, lineage, and file visibility over the HTTP API."""

import gzip
import hashlib
import os
import shutil
import struct
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, needs_tools
from tests.server_data import fake_data as fake_data
from tests.server_fast_runtime import install_fast_server_workers
from tests.server_helpers import Client, _serve
from tests.server_helpers import work as work
from tests.test_microarray_simulation import _library as make_microarray_library
from tests.test_microarray_unindexed_vcf import _plain_vcf
from tests.test_server_contracts import validate
from tests.test_server_library import _choice, _inventory
from tests.test_server_library import client as client
from tests.tool_version_cache import install_tool_version_cache
from wgsextract_cli.core.artifact_facts import read_header
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.ref_library.assets import (
    reference_dict_path,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.catalog import get_available_genomes
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.server import library as server_library
from wgsextract_cli.server import library_catalog
from wgsextract_cli.server.library_catalog import catalog_readiness, match_catalog

pytestmark = pytest.mark.shared_fake_data


@pytest.fixture(autouse=True)
def _fast_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    install_fast_server_workers(monkeypatch)
    install_tool_version_cache(monkeypatch)
    yield


@pytest.mark.skipif(sys.platform != "darwin", reason="Native APFS root aliases")
def test_1994_macos_alias_cannot_relist_a_hidden_file(
    tmp_path: Path, work: Path
) -> None:
    sample = work / "Sample"
    sample.mkdir()
    (sample / "fixture.bam").touch()
    alias = work / "sAMpLe"
    if not alias.is_dir():
        pytest.skip("This folder is case-sensitive")
    with _serve(tmp_path, [alias]) as client:
        initial = _inventory(client)
        [file] = initial["people"][0]["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
    with _serve(tmp_path, [work]) as client:
        assert not any(person["files"] for person in _inventory(client)["people"])
        assert (
            _inventory(client, including_unlisted=True)["unlisted"][0]["id"]
            == file["id"]
        )


def test_1994_undo_after_a_truncated_scan_does_not_override_automatic_grouping(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server_library, "MAX_FILES", 20)
    sample, noise = work / "sample", work / "noise"
    sample.mkdir()
    noise.mkdir()
    (sample / "fixture.bam").touch()
    with _serve(tmp_path, [sample, noise]) as client:
        initial = _inventory(client)
        [person] = initial["people"]
        [file] = person["files"]
        route = f"/library/files/{file['id']}/visibility"
        assert (
            client.request(
                "POST",
                route,
                {"version": initial["version"], "confirmed": True, "listed": False},
            )[0]
            == 200
        )
        for index in range(25):
            (noise / f"{index}.bam").touch()
        limited = _inventory(client, including_unlisted=True)
        assert limited["truncated"]
        assert limited["unlisted"][0]["id"] == file["id"]
        assert (
            client.request(
                "POST",
                route,
                {"version": limited["version"], "confirmed": True, "listed": True},
            )[0]
            == 200
        )
        assert [item["id"] for item in _inventory(client)["unassigned"]] == [file["id"]]
    with _serve(tmp_path, [sample]) as client:
        assert _inventory(client)["people"] == [person]


def test_1994_new_person_does_not_reuse_a_renamed_person(
    client: Client, work: Path
) -> None:
    genome = work / "fixture.bam"
    genome.touch()
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], genome.name)

    def create() -> tuple[int, Any]:
        return client.request(
            "POST",
            "/library/register",
            {
                **choice,
                "name": "Original name",
                "version": _inventory(client)["version"],
            },
        )

    status, first = create()
    assert status == 200
    assert (
        client.request(
            "POST",
            f"/library/people/{first['person_id']}",
            {"version": _inventory(client)["version"], "name": "Renamed", "note": ""},
        )[0]
        == 200
    )
    status, second = create()
    assert status == 200
    assert second["person_id"] != first["person_id"]
    assert _inventory(client)["people"][0]["name"] == "Original name"


@pytest.mark.skipif(os.name != "nt", reason="Native Windows case aliases")
def test_1994_windows_alias_cannot_leave_a_second_library_row(
    client: Client, work: Path
) -> None:
    folder = work / "Sample"
    folder.mkdir()
    (folder / "synthetic.bam").touch()
    if not (work / "sAMpLe").is_dir():
        pytest.skip("This folder is case-sensitive")
    _, listing = client.request("GET", "/browse")
    choice = _choice(client, listing["entries"][0]["root"], "sAMpLe/synthetic.bam")
    status, registered = client.request(
        "POST",
        "/library/register",
        {**choice, "name": "Assigned once", "version": _inventory(client)["version"]},
    )
    assert status == 200
    inventory = _inventory(client)
    assert [
        file["id"] for person in inventory["people"] for file in person["files"]
    ] == [registered["file_id"]]
    assert (
        client.request(
            "POST",
            f"/library/files/{registered['file_id']}/visibility",
            {"version": inventory["version"], "confirmed": True, "listed": False},
        )[0]
        == 200
    )
    assert not any(person["files"] for person in _inventory(client)["people"])


def test_1994_stale_edits_and_replaced_files_do_not_get_overwritten(
    client: Client, work: Path
) -> None:
    genome = work / "synthetic.cram"
    genome.write_bytes(b"old")
    first = _inventory(client)
    [person] = first["people"]
    [file] = person["files"]
    edit_route = f"/library/people/{person['id']}"

    def rename(name: str) -> tuple[int, Any]:
        return client.request(
            "POST", edit_route, {"version": first["version"], "name": name, "note": ""}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        edits = list(pool.map(rename, ["One", "Two"]))
    assert sorted(status for status, _ in edits) == [200, 409]
    assert (
        next(reply for status, reply in edits if status == 409)["error"]["code"]
        == "library_changed"
    )
    current = _inventory(client)
    assert current["people"][0]["name"] == ("One" if edits[0][0] == 200 else "Two")
    genome.write_bytes(b"replacement")
    status, conflict = client.request(
        "POST",
        f"/library/files/{file['id']}/visibility",
        {"version": current["version"], "confirmed": True, "listed": False},
    )
    assert (status, conflict["error"]["code"]) == (409, "library_changed")
    assert (
        _inventory(client, including_unlisted=True)["people"][0]["files"][0][
            "size_bytes"
        ]
        == 11
    )


def test_1994_library_edits_cannot_write_state_in_an_allowed_folder(work: Path) -> None:
    (work / "synthetic.bam").touch()
    with _serve(work, [work]) as client:
        inventory = _inventory(client)
        [person] = inventory["people"]
        status, reply = client.request(
            "POST",
            f"/library/people/{person['id']}",
            {"version": inventory["version"], "name": "Example", "note": ""},
        )
        assert (status, reply["error"]["code"]) == (403, "library_read_only")
    assert not (work / "state" / "library.json").exists()


def _library_files(
    client: Client, *, including_unlisted: bool = False
) -> dict[str, Any]:
    inventory = _inventory(client, including_unlisted=including_unlisted)
    return {
        row["name"]: row
        for row in [
            *inventory["unassigned"],
            *(file for person in inventory["people"] for file in person["files"]),
        ]
    }


@needs_htslib
@pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
def test_2009_library_queues_vcf_compression_beyond_the_16_mib_dead_end(
    client: Client, work: Path, compressed: bool
) -> None:
    source = work / ("large.vcf.gz" if compressed else "large.vcf")
    copy = work / ("large_bgzf.vcf.gz" if compressed else "large.vcf.gz")
    header = (
        b"##fileformat=VCFv4.2\n##contig=<ID=1,length=1000000>\n"
        b'##INFO=<ID=NOTE,Number=1,Type=String,Description="Fixture padding">\n'
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    record_count = 17_000
    padding = "x" * 1000
    digest = hashlib.sha256(header)
    if compressed:
        stream_ctx = gzip.open(source, "wb", compresslevel=1)
    else:
        stream_ctx = open(source, "wb")
    with stream_ctx as stream:
        stream.write(header)
        for start in range(1, record_count + 1, 1000):
            chunk = "".join(
                f"1\t{pos}\t.\tA\tG\t.\tPASS\tNOTE={padding}\n"
                for pos in range(start, min(start + 1000, record_count + 1))
            ).encode()
            stream.write(chunk)
            digest.update(chunk)
    opener = gzip.open if compressed else open
    [hint] = _library_files(client, including_unlisted=True)[source.name]["readiness"][
        "repairs"
    ]
    status, estimate = client.request(
        "POST", "/estimate", {key: hint[key] for key in ("op", "params")}
    )
    assert status == 200 and estimate["ready"], estimate
    if compressed:
        assert estimate["output_bytes"] is None
    else:
        assert estimate["output_bytes"] > 16 << 20
    assert estimate["disk"][0]["paths"] == [str(work)]
    status, result = client.request("POST", "/ops/vcf/compress?wait=25", hint["params"])
    assert status == 200 and result["status"] == "succeeded", result
    assert all(
        warning["code"] != "primary_overwrite"
        for warning in result["result"].get("warnings", [])
    )
    with gzip.open(copy, "rb") as stream:
        assert hashlib.sha256(stream.read()).hexdigest() == digest.hexdigest()
    with opener(source, "rb") as stream:
        assert hashlib.sha256(stream.read()).hexdigest() == digest.hexdigest()
    assert (
        int(run_command(["bcftools", "index", "-n", copy], capture_output=True).stdout)
        == record_count
    )
    files = _library_files(client, including_unlisted=True)
    assert files[source.name]["compressed_copy_id"] == files[copy.name]["id"]
    if compressed:
        damaged = work / "damaged.vcf.gz"
        damaged.write_bytes(source.read_bytes()[:-4])
        status, response = client.request(
            "POST",
            "/ops/vcf/compress?wait=25",
            {"input": str(damaged), "new_copy": True},
        )
        assert status == 200 and response["status"] == "failed"
        assert not list(work.glob("damaged_bgzf.vcf.gz*"))


@pytest.mark.parametrize("damage", ["body", "trailer", "crc", "isize"])
def test_2003_gzip_vcf_repairs_require_a_verified_stream(
    client: Client, work: Path, damage: str
) -> None:
    source = work / "calls.vcf.gz"
    header = (
        b"##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
        b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    row = b"1\t2\t.\tA\tG\t.\tPASS\t.\n"
    complete = gzip.compress(header + row * 2000, compresslevel=0)
    if damage == "body":
        data = complete[: len(complete) // 2]
    elif damage == "trailer":
        data = complete[:-4]
    else:
        offset = len(complete) - (8 if damage == "crc" else 4)
        data = (
            complete[:offset] + bytes([complete[offset] ^ 1]) + complete[offset + 1 :]
        )
    source.write_bytes(data)

    facts = _library_files(client, including_unlisted=True)[source.name]["readiness"]
    assert "repairs" not in facts and "quick_compress" not in facts
    assert "compressed file is cut off or damaged" in facts["variant_problem"]
    request = {"op": "vcf/index", "params": {"input": str(source)}}
    status, result = client.request("POST", "/estimate", request)
    assert status == 200 and not result["ready"]
    [issue] = result["diagnostics"]
    assert (issue["code"], issue["path"]) == ("variant_truncated", str(source))
    assert "repair" not in issue and "repair_op" not in issue
    if damage == "crc":
        source.write_bytes(complete)
        fixed = _library_files(client, including_unlisted=True)[source.name][
            "readiness"
        ]
        assert [repair["op"] for repair in fixed["repairs"]] == ["vcf/compress"]
        assert (
            client.request("POST", "/estimate", request)[1]["diagnostics"][0]["repair"][
                "op"
            ]
            == "vcf/compress"
        )


@pytest.mark.parametrize("symlinked", [False, True], ids=["direct", "symlinked-root"])
def test_1994_library_links_job_result_to_current_visible_source(
    tmp_path: Path, work: Path, fake_data: tuple[Path, Path], symlinked: bool
) -> None:
    root = work
    if symlinked:
        root = tmp_path / "linked-work"
        try:
            root.symlink_to(work, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("Directory symlinks are unavailable")
    bam, ref = fake_data
    reads = work / bam.name
    shutil.copyfile(bam, reads)
    mtime_ns = 1_795_000_000_000_000_597  # Near a manifest microsecond boundary.
    os.utime(reads, ns=(mtime_ns, mtime_ns))
    reads_bai = Path(f"{reads}.bai")
    src_bai = Path(f"{bam}.bai")
    if src_bai.is_file():
        shutil.copyfile(src_bai, reads_bai)
        os.utime(reads_bai, ns=(mtime_ns + 1_000_000_000, mtime_ns + 1_000_000_000))
    else:
        run_command(["samtools", "index", reads])
    fasta = work / ref.name
    shutil.copyfile(ref, fasta)
    src_fai = Path(f"{ref}.fai")
    if src_fai.is_file():
        shutil.copyfile(src_fai, Path(f"{fasta}.fai"))
    else:
        run_command(["samtools", "faidx", fasta])
    output = work / "results"
    output.mkdir()
    calls = output / f"{reads.stem}_snp.vcf.gz"
    params = {
        "input": str(root / reads.name),
        "ref": str(root / fasta.name),
        "outdir": str(root / output.name),
        "region": "chrM",
        "ploidy": "1",
    }
    with _serve(tmp_path, [root]) as http:
        status, job = http.request("POST", "/ops/vcf/snp", params)
        assert status == 202
        assert http.events(job["id"])[-1]["status"] == "succeeded"
        validate(_inventory(http), "Library")
        files = _library_files(http)
        source, result = files[reads.name], files[calls.name]
        assert source["result_ids"] == [result["id"]]
        assert result["source_ids"] == [source["id"]]
        assert result["sources_complete"] is True
        assert result["job"] == job["id"]
        assert source["readiness"]["index"] == "present"
        assert result["readiness"]["index"] == "present"

    with _serve(tmp_path / "another-workspace", [work]) as other:
        unrelated = _library_files(other)[calls.name]
        assert "source_ids" not in unrelated
        assert "job" not in unrelated
    with _serve(tmp_path, [output]) as restricted:
        assert "source_ids" not in _library_files(restricted)[calls.name]

    original = {path: path.read_bytes() for path in (reads, calls)}
    with _serve(tmp_path, [root]) as http:
        assert _library_files(http)[calls.name]["source_ids"] == [source["id"]]
        assert _library_files(http)[calls.name]["job"] == job["id"]
        route = f"/library/files/{source['id']}/visibility"
        hide = {
            "version": _inventory(http)["version"],
            "listed": False,
            "confirmed": True,
        }
        status, receipt = http.request("POST", route, hide)
        assert status == 200
        assert "source_ids" not in _library_files(http)[calls.name]
        assert "sources_complete" not in _library_files(http)[calls.name]
        [unlisted] = _inventory(http, including_unlisted=True)["unlisted"]
        assert unlisted["result_ids"] == [result["id"]]
        assert {path: path.read_bytes() for path in original} == original
        assert (
            http.request(
                "POST", route, {**hide, "version": receipt["version"], "listed": True}
            )[0]
            == 200
        )
        reads.write_bytes(b"replacement")
        files = _library_files(http)
        assert files[reads.name]["id"] == source["id"]
        assert "result_ids" not in files[reads.name]
        assert "source_ids" not in files[calls.name]
        assert files[calls.name]["job"] == job["id"]
        calls.write_bytes(b"replacement output")
        assert "job" not in _library_files(http)[calls.name]


@needs_tools("samtools")
def test_1994_library_reads_header_and_checks_index_presence_without_modifying_input(
    client: Client, tmp_path: Path, work: Path
) -> None:
    sam = work / "sample.sam"
    reads = work / "sample.bam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:queryname\n@SQ\tSN:chr1\tLN:248956422\n"
        "read\t0\tchr1\t20\t60\t1M\t*\t0\t0\tA\tI\n",
        encoding="utf-8",
    )
    run_command(["samtools", "view", "-b", "-o", reads, sam])
    original = reads.read_bytes()
    first = _library_files(client)[reads.name]
    assert first["build"] == "hg38"
    assert first["readiness"] == {"index": "missing", "coordinate_sorted": False}
    repaired = _library_files(client, including_unlisted=True)[reads.name]
    assert repaired["readiness"]["repairs"] == [
        {"op": "reads/sort", "path": str(reads), "params": {"input": str(reads)}}
    ]
    outside = tmp_path / "outside.bai"
    run_command(["samtools", "index", reads, outside])
    sidecar = reads.with_suffix(".bai")
    try:
        sidecar.symlink_to(outside)
    except OSError:
        pass  # Some Windows hosts don't permit symlinks.
    else:
        assert _library_files(client)[reads.name]["readiness"]["index"] == "missing"
        sidecar.unlink()
    outside.rename(sidecar)
    assert _library_files(client)[reads.name]["readiness"]["index"] == "present"
    assert reads.read_bytes() == original


@needs_tools("samtools")
def test_1993_library_names_the_reference_only_for_a_unique_dictionary(
    client: Client, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lengths = {"chr1": 248956422, "chr2": 242193529}
    signature = sequence_signature(lengths)
    tied_lengths = {**lengths, "chr3": 198295559}
    tied = sequence_signature(tied_lengths)
    monkeypatch.setattr(
        library_catalog,
        "get_available_genomes",
        lambda: [
            {"md5": signature, "final": "ref.fa", "code": "ref", "url": ""},
            {"md5": signature, "final": "ref.fa", "code": "ref", "url": ""},
            {"md5": tied, "final": "a.fa", "code": "a", "url": ""},
            {"md5": tied, "final": "b.fa", "code": "b", "url": ""},
        ],
    )
    for name, contigs in (
        ("known", lengths),
        ("ambiguous", tied_lengths),
        ("build-only", {"chr1": lengths["chr1"]}),
    ):
        sam = work / f"{name}.sam"
        sam.write_text(
            "@HD\tVN:1.6\tSO:coordinate\n"
            + "".join(
                f"@SQ\tSN:{chrom}\tLN:{size}\n" for chrom, size in contigs.items()
            )
            + ("@CO\t" + "x" * (300 << 10) + "\n" if name == "known" else ""),
            encoding="utf-8",
        )
        run_command(["samtools", "view", "-b", "-o", sam.with_suffix(".bam"), sam])
    files = _library_files(client)
    assert files["known.bam"]["ref"] == "ref"
    assert files["build-only.bam"]["build"] == "hg38"
    assert "ref" not in files["build-only.bam"]
    assert "ref" not in files["ambiguous.bam"]


def test_1994_damaged_bam_header_does_not_break_library(
    client: Client, work: Path
) -> None:
    header = "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:²\n".encode()
    (work / "damaged.bam").write_bytes(
        gzip.compress(b"BAM\x01" + struct.pack("<i", len(header)) + header + bytes(4))
    )
    (work / "reads.fastq").write_text("@read\nA\n+\nI\n", encoding="ascii")

    files = _library_files(client)
    assert set(files) == {"damaged.bam", "reads.fastq"}
    assert "build" not in files["damaged.bam"]


@pytest.mark.parametrize(
    ("first_code", "other_code"), [("hs38d1", "hs38d1v"), ("HPPv11", "HPPv1")]
)
def test_2061_colliding_catalog_signatures_do_not_block_reference_use(
    tmp_path: Path, first_code: str, other_code: str
) -> None:
    catalog = get_available_genomes()
    first = next(row for row in catalog if row["code"] == first_code)
    other = next(row for row in catalog if row["code"] == other_code)
    signature = other["md5"]
    root = tmp_path / "references"
    genomes = root / "genomes"
    genomes.mkdir(parents=True)
    sizes = {first["url"]: 1000, other["url"]: 2000}
    # Inventory computes the signature separately from the SN/LN pairs.
    # Synthetic @SQ tags exercise naming evidence against the real catalog.
    header = "@SQ\tSN:chr1\tLN:20"
    ambiguous = match_catalog(signature, header)
    assert ambiguous is not None
    assert catalog_readiness(ambiguous, str(root), sizes) == (None, {})

    installed = genomes / other["final"]
    installed.touch()
    for extension in (".fai", ".gzi"):
        Path(f"{installed}{extension}").touch()
    assert catalog_readiness(ambiguous, str(root), sizes) == (
        None,
        {"catalog_reference": "installed"},
    )

    by_uri = match_catalog(
        signature, f"{header}\tUR:file:///references/{other['final']}"
    )
    assert by_uri is not None
    expected = {"catalog_reference": "installed", "reference_download_bytes": 2000}
    assert catalog_readiness(by_uri, str(root), sizes) == (other_code, expected)

    actual = f"{header}\tM5:{'a' * 32}\n"
    Path(reference_dict_path(installed)).write_text(actual, encoding="utf-8")
    by_checksum = match_catalog(signature, actual)
    assert by_checksum is not None
    assert catalog_readiness(by_checksum, str(root), sizes) == (
        None,
        {"catalog_reference": "installed"},
    )
    Path(reference_dict_path(genomes / first["final"])).write_text(
        f"{header}\tM5:{'b' * 32}\n", encoding="utf-8"
    )
    assert catalog_readiness(by_checksum, str(root), sizes) == (other_code, expected)

    installed.unlink()
    incompatible = genomes / first["final"]
    for extension in ("", ".fai", ".gzi"):
        Path(f"{incompatible}{extension}").touch()
    assert catalog_readiness(by_checksum, str(root), sizes) == (
        other_code,
        {"catalog_reference": "missing", "reference_download_bytes": 2000},
    )
    Path(reference_dict_path(installed)).unlink()
    assert catalog_readiness(by_checksum, str(root), sizes) == (None, {})


@needs_tools("samtools")
def test_2061_inventory_rechecks_colliding_reference_availability(
    tmp_path: Path, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CHM13 autosomes, X and MT plus GRCh38 Y, shared by both catalog entries.
    lengths = (
        248387328, 242696752, 201105948, 193574945, 182045439, 172126628,
        160567428, 146259331, 150617247, 134758134, 135127769, 133324548,
        113566686, 101161492, 99753195, 96330374, 84276897, 80542538,
        61707364, 66210255, 45090682, 51324926, 154259566, 57227415, 16569,
    )  # fmt: skip
    names = [*(str(n) for n in range(1, 23)), "X", "Y", "M"]
    sam = work / "reads.sam"
    sam.write_text(
        "@HD\tVN:1.6\tSO:coordinate\n"
        + "".join(
            f"@SQ\tSN:chr{name}\tLN:{size}\n"
            for name, size in zip(names, lengths, strict=True)
        ),
        encoding="ascii",
    )
    reads = work / "reads.bam"
    run_command(["samtools", "view", "-b", "-o", reads, sam])
    root = tmp_path / "references"
    genomes = root / "genomes"
    genomes.mkdir(parents=True)
    monkeypatch.setitem(settings, "reference_library", str(root))
    monkeypatch.setitem(settings, "reference_genome_library", str(genomes))

    with _serve(tmp_path, [work, root]) as http:
        before = _library_files(http)[reads.name]
        assert "ref" not in before
        assert "catalog_reference" not in before["readiness"]
        installed = genomes / "CHM13v1Y.fa.gz"
        for extension in ("", ".fai", ".gzi"):
            Path(f"{installed}{extension}").touch()
        after = _library_files(http)[reads.name]
        assert "ref" not in after
        assert after["readiness"]["catalog_reference"] == "installed"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="Needs a POSIX FIFO")
def test_2045_unterminated_gzip_name_stops_at_the_header_budget(tmp_path: Path) -> None:
    # A FIFO that never ends: an unbounded read would wait until the writer stops.
    fifo = tmp_path / "damaged.bam"
    os.mkfifo(fifo)
    stop = threading.Event()

    def feed() -> None:
        with open(fifo, "wb") as pipe:
            pipe.write(b"\x1f\x8b\x08\x08" + bytes(6))  # FNAME set, never terminated
            try:
                while not stop.is_set():
                    pipe.write(b"x" * 65536)
            except BrokenPipeError:
                pass

    writer = threading.Thread(target=feed, daemon=True)
    writer.start()
    try:
        with ThreadPoolExecutor(1) as pool:
            header = pool.submit(read_header, fifo, "bam", limit=256 << 10)
            try:
                assert header.result(timeout=30) is None
            finally:
                stop.set()
    finally:
        writer.join(timeout=30)


def test_1994_category_subfolders_are_not_people(client: Client, work: Path) -> None:
    # Owner review of #2009: cram/, vcf/, microarray/ and *_out/work_* became people.
    people_root = work / "people"
    for relative in (
        "ken-mcdonald/microarray/genome_ken_v5_Full.zip",
        "ken-mcdonald/person.1.fastq.gz",
        "ken-mcdonald/person-aligned.cram",
        "ladan/cram/ladan.cram",
        "ladan/vcf/ladan.sv.vcf.gz",
        "ladan/ladan_comprehensive_out/work_sv_ladan/chain_annotated.vcf.gz",
        "ladan/ladan_comprehensive_out/chain_annotated.vcf.gz",
        "Mahyar_McDonald/other/original-nucleus-vcf/sample.vcf",
        "Lane Smith/a.vcf.gz",
        "123456/cram/kit.cram",
        "123456/vcf/kit.vcf.gz",
        "201203/cram/kit.cram",
        "nura/2024-09-08/nura.g.vcf.gz",
        "nura/cram/nura.cram",
        "nura/vcf/nura.vcf.gz",
        "loose.bam",
    ):
        (people_root / relative).parent.mkdir(parents=True, exist_ok=True)
        (people_root / relative).touch()
    # A workspace in a category folder still belongs to the person above it.
    cram = people_root / "nura/cram/nura.cram"
    SampleWorkspace(cram.parent).record(
        "build", cram, "hg38", method="fixture", confidence="high"
    )

    files = {
        person["name"]: [(f.get("folder", ""), f["name"]) for f in person["files"]]
        for person in _inventory(client)["people"]
    }
    assert files == {
        "Ken McDonald": [
            ("", "person-aligned.cram"),
            ("", "person.1.fastq.gz"),
            ("microarray", "genome_ken_v5_Full.zip"),
        ],
        "Ladan": [
            ("cram", "ladan.cram"),
            ("ladan_comprehensive_out", "chain_annotated.vcf.gz"),
            ("ladan_comprehensive_out/work_sv_ladan", "chain_annotated.vcf.gz"),
            ("vcf", "ladan.sv.vcf.gz"),
        ],
        "Mahyar McDonald": [("other/original-nucleus-vcf", "sample.vcf")],
        "Lane Smith": [("", "a.vcf.gz")],
        "123456": [("cram", "kit.cram"), ("vcf", "kit.vcf.gz")],
        "201203": [("cram", "kit.cram")],
        "Nura": [
            ("cram", "nura.cram"),
            ("2024-09-08", "nura.g.vcf.gz"),
            ("vcf", "nura.vcf.gz"),
        ],
    }

    # Each person shows the folder it stands for; only the local view adds the path.
    inventory = _inventory(client)
    assert [file["name"] for file in inventory["unassigned"]] == ["loose.bam"]
    folders = {p["name"]: p.get("folder") for p in inventory["people"]}
    assert folders["Ladan"] == "work/people/ladan"
    local = _inventory(client, including_unlisted=True)["people"]
    ladan = next(person for person in local if person["name"] == "Ladan")
    assert Path(ladan["location"]) == (people_root / "ladan").resolve()
    assert all("location" not in p for p in _inventory(client)["people"])


def test_2061_nested_people_folders_and_loose_files_keep_their_owners(
    tmp_path: Path, work: Path
) -> None:
    data = work / "data"
    mygenomes = data / "mygenomes"
    for relative in (
        "Alice/samples/alice.vcf",
        "Bob/people/bob.vcf",
        "Carol/carol.vcf",
        "mygenomes/loose.vcf",
    ):
        path = data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    with _serve(tmp_path, [data, mygenomes], browse_roots=[data]) as http:
        inventory = _inventory(http, including_unlisted=True)
        people = {person["name"]: person for person in inventory["people"]}
        assert {
            name: [file["name"] for file in person["files"]]
            for name, person in people.items()
        } == {"Alice": ["alice.vcf"], "Bob": ["bob.vcf"], "Carol": ["carol.vcf"]}
        [loose] = inventory["unassigned"]
        assert loose["name"] == "loose.vcf"
        status, _ = http.request(
            "POST",
            "/library/register",
            {
                **loose["selection"],
                "person_id": people["Alice"]["id"],
                "version": inventory["version"],
            },
        )
        assert status == 200
        alice = next(
            person for person in _inventory(http)["people"] if person["name"] == "Alice"
        )
        assert {file["name"] for file in alice["files"]} == {"alice.vcf", "loose.vcf"}


@needs_htslib
def test_2066_sample_selected_kit_does_not_inherit_the_joint_vcf_person(
    tmp_path: Path, work: Path
) -> None:
    reference = tmp_path / "references"
    fasta, _ = make_microarray_library(reference)
    template = reference / "microarray/raw_file_templates/head/23andMe_V3.txt"
    template.write_text(
        "# 23andMe\n# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8"
    )
    targets = reference / "fixture-targets.tab"
    targets.write_text("1\t1000\trsHet\tA\n", encoding="utf-8")
    run_command(["bgzip", str(targets)])
    targets = targets.with_suffix(".tab.gz")
    run_command(["tabix", "-s", "1", "-b", "2", "-e", "2", str(targets)])
    alice, bob = work / "alice", work / "bob"
    alice.mkdir()
    bob.mkdir()
    joint = _plain_vcf(
        alice / "shared.vcf",
        ["1 1000 . A C 50 PASS . GT 0/0 0/1"],
        samples=("Alice", "Bob"),
    )
    single = _plain_vcf(
        bob / "bob.vcf", ["1 1000 . A C 50 PASS . GT 0/1"], samples=("Bob",)
    )
    with _serve(tmp_path, [work, reference]) as http:
        status, job = http.request(
            "POST",
            "/ops/microarray",
            {
                "input": joint,
                "sample": "Bob",
                "formats": "23andme_v3",
                "ref": fasta,
                "ref_vcf_tab": str(targets),
                "outdir": str(alice),
                "download": False,
            },
        )
        assert status == 202
        assert http.events(job["id"])[-1]["status"] == "succeeded"
        status, single_job = http.request(
            "POST",
            "/ops/microarray",
            {
                "input": single,
                "formats": "23andme_v3",
                "ref": fasta,
                "ref_vcf_tab": str(targets),
                "outdir": str(bob),
                "download": False,
                "aadr_sample_id": "sample",
            },
        )
        assert status == 202
        assert http.events(single_job["id"])[-1]["status"] == "succeeded"

    with _serve(tmp_path, [work, reference]) as http:
        inventory = _inventory(http)
        assert {person["name"] for person in inventory["people"]} == {"Alice", "Bob"}
        files = _library_files(http)
        kit = files["shared_Bob_23andMe_V3.txt"]
        assert kit["job"] == job["id"]
        assert kit["sources_complete"] is True
        assert kit["source_ids"] == [files["shared.vcf"]["id"]]
        assert kit["person_sources_complete"] is False
        assert files["bob_23andMe_V3.txt"]["person_sources_complete"] is True


def test_1992_reference_and_tool_folders_do_not_create_people(
    tmp_path: Path, work: Path
) -> None:
    people = work / "people"
    templates = (
        "Reflib/microarray/raw_file_templates/head/23andMe_V5.txt",
        "Head/Ancestry_V2.txt",
    )
    for relative in (
        *templates,
        "Pharmcat/2026/run-stem/tool.vcf",
        "Morgan Head/reads.fastq",
        "Headstone/calls.vcf",
        "loose.fastq",
    ):
        path = people / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="ascii")
    (people / "Reflib/genomes").mkdir()
    with _serve(tmp_path, [people], browse_roots=[people]) as http:
        inventory = _inventory(http)
        assert {person["name"] for person in inventory["people"]} == {
            "Morgan Head",
            "Headstone",
        }
        assert {file["name"] for file in inventory["unassigned"]} == {
            "loose.fastq",
            "tool.vcf",
        }
        assert all("selection" not in file for file in inventory["unassigned"])
        local = _inventory(http, including_unlisted=True)
        loose = next(
            file for file in local["unassigned"] if file["name"] == "loose.fastq"
        )
        status, _ = http.request(
            "POST",
            "/library/register",
            {**loose["selection"], "name": "Lee", "version": local["version"]},
        )
        assert status == 200
        lee = next(
            person for person in _inventory(http)["people"] if person["name"] == "Lee"
        )
        assert [file["name"] for file in lee["files"]] == ["loose.fastq"]


def test_2009_cache_and_digest_folders_do_not_create_people(
    tmp_path: Path, work: Path
) -> None:
    root = work / "people"
    digest = "d3a9" * 10
    for relative in (
        f"Ada/{digest}/derived.vcf",
        "Ada/browser-cache/other.vcf",
        f"{digest.upper()}/vcf/orphan.vcf",
        "cache/cached.vcf",
    ):
        genome = root / relative
        genome.parent.mkdir(parents=True, exist_ok=True)
        genome.touch()
    with _serve(tmp_path, [root], browse_roots=[root]) as client:
        library = _inventory(client)
        [ada] = library["people"]
        assert ada["name"] == "Ada"
        assert {file["name"] for file in ada["files"]} == {"derived.vcf", "other.vcf"}
        assert [file["name"] for file in library["unassigned"]] == [
            "cached.vcf",
            "orphan.vcf",
        ]

        _, listing = client.request("GET", "/browse")
        status, saved = client.request(
            "POST",
            "/library/register",
            {
                **_choice(client, listing["entries"][0]["root"], "cache/cached.vcf"),
                "version": library["version"],
                "name": "Registered",
            },
        )
        assert status == 200
        library = _inventory(client)
        registered = next(p for p in library["people"] if p["id"] == saved["person_id"])
        assert [file["name"] for file in registered["files"]] == ["cached.vcf"]
