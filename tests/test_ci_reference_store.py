"""Certification reference sharing across real linked Git checkouts (#1637)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import zlib
from dataclasses import replace
from pathlib import Path

import pytest

from scripts import ci_certify_inputs, ci_reference_store
from scripts.ci_certify_inputs import check_reference_bytes, validate_reference
from scripts.ci_certify_setup import prepare_reference
from scripts.ci_reference_store import ReferenceStore, fingerprint
from wgsextract_cli.core import constants
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_lock import build_lock, exclusive_lock
from wgsextract_cli.core.microarray import targets
from wgsextract_cli.core.ref_library import catalog

CI_POLICY = True

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix certification library aliases"
)


def _bgzf_block(data: bytes) -> bytes:
    compressor = zlib.compressobj(
        zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS
    )
    compressed = compressor.compress(data) + compressor.flush()
    bsize = 18 + len(compressed) + 8 - 1
    header = (
        b"\x1f\x8b\x08\x04"
        + b"\x00\x00\x00\x00"
        + b"\x00\xff"
        + struct.pack("<H", 6)
        + b"BC"
        + struct.pack("<HH", 2, bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))
    return header + compressed + trailer


def _build_fixture_bgzf_fasta() -> tuple[bytes, bytes, bytes]:
    block1 = b">tiny\nACGTACGT\n"
    block2 = b">tiny2\nTGCATGCA\n"
    b1 = _bgzf_block(block1)
    b2 = _bgzf_block(block2)
    fasta = b1 + b2 + _bgzf_block(b"")
    fai = b"tiny\t8\t6\t8\t9\ntiny2\t8\t22\t8\t9\n"
    gzi = struct.pack("<QQQ", 1, len(b1), len(block1))
    return fasta, fai, gzi


@pytest.fixture(scope="module")
def _reference_store_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, str, str]:
    from tests.fixture_cache_paths import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, "ci-reference-store-template")
    cache_root.mkdir(parents=True, exist_ok=True)
    ready = cache_root / ".ready"
    if not ready.is_file():
        with build_lock(str(cache_root / ".build.lock")):
            if not ready.is_file():
                for name in ("primary", "first", "second", "assets"):
                    target = cache_root / name
                    if target.exists():
                        shutil.rmtree(target)

                def git(*args: str) -> None:
                    subprocess.run(
                        ["git", *args],
                        cwd=cache_root,
                        check=True,
                        capture_output=True,
                    )

                git("init", "--template=", "-b", "main", "primary")
                git(
                    "-C",
                    "primary",
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-m",
                    "Prepare worktrees",
                )
                for name in ("first", "second"):
                    git(
                        "-C",
                        "primary",
                        "worktree",
                        "add",
                        "-b",
                        name,
                        str(cache_root / name),
                    )
                exclude = cache_root / "primary/.git/info/exclude"
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_bytes(b"/reference\n")

                assets = cache_root / "assets"
                assets.mkdir()
                fasta, fai, gzi = _build_fixture_bgzf_fasta()
                data = b"fixture\n"
                archive = assets / constants.BOOTSTRAP_FILENAME
                with tarfile.open(archive, "w:gz") as stream:
                    item = tarfile.TarInfo("reference/support.txt")
                    item.size = len(data)
                    stream.addfile(item, io.BytesIO(data))
                (assets / "support.txt").write_bytes(data)
                (assets / "hs38.fa.gz").write_bytes(fasta)
                (assets / "hs38.fa.gz.fai").write_bytes(fai)
                (assets / "hs38.fa.gz.gzi").write_bytes(gzi)
                meta = {
                    "fasta_sha256": hashlib.sha256(fasta).hexdigest(),
                    "data_sha256": hashlib.sha256(data).hexdigest(),
                    "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                }
                (assets / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
                tmp_ready = cache_root / f".ready.{os.getpid()}.tmp"
                tmp_ready.write_bytes(b"ok\n")
                tmp_ready.replace(ready)

    meta = json.loads((cache_root / "assets/meta.json").read_text(encoding="utf-8"))
    return (
        cache_root,
        meta["fasta_sha256"],
        meta["data_sha256"],
        meta["archive_sha256"],
    )


@pytest.fixture
def shared_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _reference_store_template: tuple[Path, str, str, str],
) -> ReferenceStore:
    template, fasta_sha256, data_sha256, archive_sha256 = _reference_store_template
    for name in ("primary", "first", "second"):
        shutil.copytree(template / name, tmp_path / name)
    for name in ("first", "second"):
        (tmp_path / "primary/.git/worktrees" / name / "gitdir").write_bytes(
            f"{(tmp_path / name / '.git').as_posix()}\n".encode()
        )
        (tmp_path / name / ".git").write_bytes(
            f"gitdir: {(tmp_path / 'primary/.git/worktrees' / name).as_posix()}\n".encode()
        )

    monkeypatch.setattr(
        catalog,
        "get_available_genomes",
        lambda: [
            {
                "code": "hs38",
                "final": "hs38.fa.gz",
                "sha256": fasta_sha256,
            }
        ],
    )
    monkeypatch.setattr(
        targets,
        "HG19_TO_HG38_CHAIN",
        replace(targets.HG19_TO_HG38_CHAIN, sha256=data_sha256),
    )
    monkeypatch.setattr(constants, "BOOTSTRAP_SHA256", archive_sha256)

    assets = template / "assets"
    real_registered_worktrees = ci_reference_store.registered_worktrees
    worktrees_by_checkout: dict[Path, list[Path]] = {}

    def _cached_worktrees(checkout: Path) -> list[Path]:
        resolved = checkout.resolve()
        cached = worktrees_by_checkout.get(resolved)
        if cached is None:
            cached = real_registered_worktrees(checkout)
            worktrees_by_checkout[resolved] = cached
        return list(cached)

    monkeypatch.setattr(ci_reference_store, "registered_worktrees", _cached_worktrees)
    store = ReferenceStore.for_checkout(tmp_path / "first")
    (store.library / "genomes").mkdir(parents=True)
    shutil.copy2(
        assets / constants.BOOTSTRAP_FILENAME,
        store.version / constants.BOOTSTRAP_FILENAME,
    )
    shutil.copy2(assets / "support.txt", store.library / "support.txt")
    shutil.copy2(
        assets / "support.txt", store.library / targets.HG19_TO_HG38_CHAIN.name
    )
    for filename in ("hs38.fa.gz", "hs38.fa.gz.fai", "hs38.fa.gz.gzi"):
        shutil.copy2(assets / filename, store.library / "genomes" / filename)
    store.record_verified(
        check_reference_bytes(store.library, store.version, shared=True)
    )
    monkeypatch.chdir(tmp_path / "first")
    prepare_reference(download=False)
    return store


def test_1637_second_worktree_reuses_verified_inputs_and_rejects_a_changed_file(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = Path.cwd() / "reference"
    monkeypatch.chdir(first.parent.parent / "second")
    second = Path.cwd() / "reference"
    prepare_reference(download=False)
    assert second.is_symlink()
    assert (first / "genomes/hs38.fa.gz").samefile(second / "genomes/hs38.fa.gz")
    validate_reference()

    support = shared_reference.library / "support.txt"
    original = support.stat()
    support.write_bytes(b"corrupt\n")
    os.utime(support, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    with pytest.raises(ValueError, match="Verified inputs changed"):
        prepare_reference(download=False)


def test_1637_setup_does_not_reapprove_a_modified_fasta_index(
    shared_reference: ReferenceStore,
) -> None:
    index = shared_reference.library / "genomes/hs38.fa.gz.gzi"
    index.write_bytes(b"")
    for download in (False, True):
        with pytest.raises(ValueError, match="Verified inputs changed"):
            prepare_reference(download=download)
    with pytest.raises(ValueError, match="unverified"):
        validate_reference()


def test_1817_certification_ignores_personal_reference_settings(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    personal = Path.cwd().parent / "personal-reference"
    personal.mkdir()
    support = personal / "support.txt"
    support.write_text("Personal data", encoding="utf-8")
    settings["reference_library"] = str(personal)
    settings["reference_genome_library"] = str(personal / "other-genomes")

    validate_reference()
    monkeypatch.chdir(Path.cwd().parent / "second")
    prepare_reference(download=False)
    assert (Path.cwd() / "reference").resolve() == shared_reference.library
    validate_reference()
    assert support.read_text(encoding="utf-8") == "Personal data"


def test_1637_setup_preserves_a_worktree_reference_directory(
    shared_reference: ReferenceStore,
) -> None:
    root = Path.cwd() / "reference"
    root.unlink()
    root.mkdir()
    support = root / "support.txt"
    support.write_text("Existing local reference data", encoding="utf-8")
    with pytest.raises(ValueError, match="Existing reference library left unchanged"):
        prepare_reference(download=False)
    assert support.read_text(encoding="utf-8") == "Existing local reference data"


def test_1637_migration_only_links_ignored_byte_identical_fastas(
    shared_reference: ReferenceStore,
) -> None:
    local = Path.cwd().parent / "second/reference/genomes/hs38.fa.gz"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"local experiment\n")
    with pytest.raises(ValueError, match="byte-identical"):
        shared_reference.link_existing_hs38(local)
    assert local.read_bytes() == b"local experiment\n"

    source = shared_reference.library / "genomes/hs38.fa.gz"
    shutil.copyfile(source, local)
    sidecar = local.with_suffix(".gz.fai")
    sidecar.write_text("local index", encoding="utf-8")
    assert shared_reference.link_existing_hs38(local)
    assert local.is_symlink() and local.samefile(source)
    assert sidecar.read_text(encoding="utf-8") == "local index"


def test_1637_migration_leaves_existing_hardlink_and_certification_intact(
    shared_reference: ReferenceStore,
) -> None:
    store = shared_reference
    source = store.library / "genomes/hs38.fa.gz"
    local = Path.cwd().parent / "second/reference/genomes/hs38.fa.gz"
    local.parent.mkdir(parents=True)
    local.hardlink_to(source)
    store.record_verified(
        check_reference_bytes(store.library, store.version, shared=True)
    )

    assert not store.link_existing_hs38(local)
    assert not local.is_symlink() and local.samefile(source)
    prepare_reference(download=False)
    validate_reference()


def test_1637_legacy_certification_validates_the_worktree_reference(
    shared_reference: ReferenceStore,
) -> None:
    legacy = Path.cwd() / "reference"
    legacy.unlink()
    shutil.copytree(shared_reference.library, legacy)
    retained = Path.cwd() / "out/certify/inputs"
    retained.mkdir(parents=True)
    shutil.copy(shared_reference.version / constants.BOOTSTRAP_FILENAME, retained)
    validate_reference()
    (legacy / "genomes" / "hs38.fa.gz").unlink()
    with pytest.raises(ValueError, match="missing or corrupt"):
        validate_reference()


def _shift_receipt_device(
    store: ReferenceStore, delta: int = -7
) -> dict[str, list[int]]:
    receipt: dict[str, list[int]] = json.loads(
        store.receipt.read_text(encoding="utf-8")
    )
    shifted = {name: [stamp[0] + delta, *stamp[1:]] for name, stamp in receipt.items()}
    store.receipt.write_text(json.dumps(shifted), encoding="utf-8")
    return shifted


def test_2620_device_only_change_reverifies_and_updates_receipt(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = shared_reference
    original = json.loads(store.receipt.read_text(encoding="utf-8"))

    _shift_receipt_device(store)
    assert not store.verified()
    validate_reference()
    assert store.verified()
    assert json.loads(store.receipt.read_text(encoding="utf-8")) == original

    _shift_receipt_device(store)
    assert not store.verified()
    monkeypatch.chdir(Path.cwd().parent / "second")
    prepare_reference(download=False)
    assert store.verified()
    assert json.loads(store.receipt.read_text(encoding="utf-8")) == original
    assert (Path.cwd() / "reference").resolve() == store.library


def test_2620_device_change_with_tampered_bytes_fails_closed(
    shared_reference: ReferenceStore,
) -> None:
    store = shared_reference
    support = store.library / "support.txt"
    support.write_bytes(b"tamperd\n")
    tampered_stamp = fingerprint(support, store.version)

    receipt: dict[str, list[int]] = json.loads(
        store.receipt.read_text(encoding="utf-8")
    )
    receipt["library/support.txt"] = tampered_stamp
    shifted = {name: [stamp[0] - 7, *stamp[1:]] for name, stamp in receipt.items()}
    before = json.dumps(shifted)
    store.receipt.write_text(before, encoding="utf-8")

    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    for download in (False, True):
        with pytest.raises(ValueError, match="Verified inputs changed"):
            prepare_reference(download=download)
    assert store.receipt.read_text(encoding="utf-8") == before
    assert not store.verified()


@pytest.mark.parametrize(
    ("field", "index"),
    [("ino", 1), ("size", 2), ("mtime_ns", 3), ("ctime_ns", 4)],
)
def test_2620_non_device_metadata_change_fails_closed(
    shared_reference: ReferenceStore, field: str, index: int
) -> None:
    store = shared_reference
    shifted = _shift_receipt_device(store)
    shifted["library/support.txt"][index] += 1
    before = json.dumps(shifted)
    store.receipt.write_text(before, encoding="utf-8")

    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    with pytest.raises(ValueError, match="Verified inputs changed"):
        prepare_reference(download=False)
    assert store.receipt.read_text(encoding="utf-8") == before, field
    assert not store.verified()


def test_2620_inconsistent_single_file_device_change_fails_closed(
    shared_reference: ReferenceStore,
) -> None:
    store = shared_reference
    receipt: dict[str, list[int]] = json.loads(
        store.receipt.read_text(encoding="utf-8")
    )
    receipt["library/genomes/hs38.fa.gz.gzi"][0] -= 7
    before = json.dumps(receipt)
    store.receipt.write_text(before, encoding="utf-8")

    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    with pytest.raises(ValueError, match="Verified inputs changed"):
        prepare_reference(download=False)
    assert store.receipt.read_text(encoding="utf-8") == before
    assert not store.verified()


@pytest.mark.parametrize("suffix", ["fai", "gzi"])
def test_2620_device_change_with_tampered_index_fails_closed(
    shared_reference: ReferenceStore, suffix: str
) -> None:
    store = shared_reference
    index = store.library / f"genomes/hs38.fa.gz.{suffix}"
    original_bytes = bytearray(index.read_bytes())
    original_bytes[-1] ^= 0x01
    index.write_bytes(bytes(original_bytes))
    tampered_stamp = fingerprint(index, store.version)

    receipt: dict[str, list[int]] = json.loads(
        store.receipt.read_text(encoding="utf-8")
    )
    receipt[f"library/genomes/hs38.fa.gz.{suffix}"] = tampered_stamp
    shifted = {name: [stamp[0] - 7, *stamp[1:]] for name, stamp in receipt.items()}
    before = json.dumps(shifted)
    store.receipt.write_text(before, encoding="utf-8")

    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    for download in (False, True):
        with pytest.raises(ValueError, match="Verified inputs changed"):
            prepare_reference(download=download)
    assert store.receipt.read_text(encoding="utf-8") == before
    assert not store.verified()


def test_2620_concurrent_recovery_accepts_newly_published_receipt(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = shared_reference
    original = json.loads(store.receipt.read_text(encoding="utf-8"))
    _shift_receipt_device(store)
    assert not store.verified()

    rehash_calls = 0
    real_check = ci_certify_inputs.check_reference_bytes

    def counting_check(
        root: Path, retained: Path, *, shared: bool = False
    ) -> dict[Path, list[int]]:
        nonlocal rehash_calls
        rehash_calls += 1
        return real_check(root, retained, shared=shared)

    monkeypatch.setattr(ci_certify_inputs, "check_reference_bytes", counting_check)

    real_verified = ReferenceStore.verified
    published = False

    def publish_after_first_miss(self: ReferenceStore) -> bool:
        nonlocal published
        result = real_verified(self)
        if not result and not published:
            published = True
            validate_reference()
            assert real_verified(self)
        return result

    monkeypatch.setattr(ReferenceStore, "verified", publish_after_first_miss)

    validate_reference()
    assert published
    assert rehash_calls == 1
    assert real_verified(store)
    assert json.loads(store.receipt.read_text(encoding="utf-8")) == original


def test_2620_lock_contention_preserves_diagnostic(
    shared_reference: ReferenceStore,
) -> None:
    store = shared_reference
    _shift_receipt_device(store)
    assert not store.verified()

    with exclusive_lock(store.version / "setup", timeout=5):
        with pytest.raises(WGSExtractError, match="Timed out waiting for lock") as info:
            validate_reference(lock_timeout=0.05)
        assert "retry" in str(info.value).lower()
        assert "unverified" not in str(info.value).lower()

    validate_reference()
    assert store.verified()


@pytest.mark.parametrize("suffix", ["fai", "gzi"])
def test_2620_oversized_sidecar_is_rejected_without_unbounded_read(
    shared_reference: ReferenceStore, suffix: str
) -> None:
    store = shared_reference
    index = store.library / f"genomes/hs38.fa.gz.{suffix}"
    original_bytes = index.read_bytes()
    with index.open("wb") as stream:
        stream.write(original_bytes)
        stream.truncate(64 * 1024 * 1024)

    with pytest.raises(ValueError, match="corrupt or does not match"):
        check_reference_bytes(store.library, store.version, shared=True)

    receipt: dict[str, list[int]] = json.loads(
        store.receipt.read_text(encoding="utf-8")
    )
    receipt[f"library/genomes/hs38.fa.gz.{suffix}"] = fingerprint(index, store.version)
    shifted = {name: [stamp[0] - 7, *stamp[1:]] for name, stamp in receipt.items()}
    before = json.dumps(shifted)
    store.receipt.write_text(before, encoding="utf-8")

    with pytest.raises(ValueError, match="unverified"):
        validate_reference()
    assert store.receipt.read_text(encoding="utf-8") == before
    assert not store.verified()


def _write_bgzf_blocks(path: Path, blocks: list[bytes]) -> Path:
    path.write_bytes(
        b"".join(_bgzf_block(chunk) for chunk in blocks) + _bgzf_block(b"")
    )
    return path


def test_2620_bgzf_fasta_indexes_split_lines_crlf_and_short_final_line(
    tmp_path: Path,
) -> None:
    # LF FASTA with lines split across BGZF blocks, full-line fast-path blocks,
    # and a valid short final sequence line.
    lf_blocks = [
        b">chr1 desc\nACGT\nAC",
        b"GT\nACGT\nACGT\n",
        b"ACGT\nACGT\nAC\n>chr2\nTTGG\n",
        b"TTGG\nT\n",
    ]
    lf_fasta = _write_bgzf_blocks(tmp_path / "split_lf.fa.gz", lf_blocks)
    fai, gzi = ci_certify_inputs.expected_bgzf_fasta_indexes(lf_fasta)
    assert fai == b"chr1\t26\t11\t4\t5\nchr2\t9\t50\t4\t5\n"
    assert struct.unpack("<Q", gzi[:8])[0] == len(lf_blocks) - 1

    # Consistent CRLF FASTA with a CRLF terminator split across blocks and a
    # short final line.
    crlf_blocks = [
        b">chr1\r\nACGT\r",
        b"\nACGT\r\nACGT\r\n",
        b"ACGT\r\nAC\r\n>chr2\r\nTT\r\n",
    ]
    crlf_fasta = _write_bgzf_blocks(tmp_path / "split_crlf.fa.gz", crlf_blocks)
    crlf_fai, crlf_gzi = ci_certify_inputs.expected_bgzf_fasta_indexes(crlf_fasta)
    assert crlf_fai == b"chr1\t18\t7\t4\t6\nchr2\t2\t42\t2\t4\n"
    assert struct.unpack("<Q", crlf_gzi[:8])[0] == len(crlf_blocks) - 1


@pytest.mark.parametrize(
    ("label", "blocks"),
    [
        ("short_middle_same_block", [b">a\nACGT\nAC\nACGT\n"]),
        ("short_middle_across_blocks", [b">a\nACGT\nAC\n", b"ACGT\n"]),
        ("short_middle_split_across_blocks", [b">a\nACGT\nA", b"C\nACGT\n"]),
        ("long_second_line", [b">a\nAC\nACGT\n"]),
        ("inconsistent_lf_then_crlf", [b">a\nACGT\nACGT\r\n"]),
        ("inconsistent_crlf_then_lf", [b">a\r\nACGT\r\nACGT\n"]),
        ("inconsistent_crlf_then_short_lf", [b">a\r\nACGT\r\nAC\n"]),
        ("inconsistent_header_lf_seq_crlf", [b">a\nACGT\r\nAC\r\n"]),
        ("inconsistent_eol_in_fast_block", [b">a\nACGT\n", b"ACGT\nACG\r\n"]),
        ("trailing_space", [b">a\nACGT \nACGT\n"]),
        ("trailing_space_in_fast_block", [b">a\nACGT\n", b"ACGT\nACG \n"]),
        ("trailing_tab", [b">a\nACGT\t\nACGT\n"]),
        ("internal_space", [b">a\nAC GT\nACGT\n"]),
        ("bare_cr_in_sequence", [b">a\nAC\rGT\nACGT\n"]),
        ("empty_sequence_line", [b">a\nACGT\n\nACGT\n"]),
    ],
)
def test_2620_bgzf_fasta_indexes_rejects_malformed_lines(
    tmp_path: Path, label: str, blocks: list[bytes]
) -> None:
    fasta = _write_bgzf_blocks(tmp_path / f"{label}.fa.gz", blocks)
    with pytest.raises(ValueError):
        ci_certify_inputs.expected_bgzf_fasta_indexes(fasta)


@pytest.mark.parametrize(
    ("label", "blocks"),
    [
        (
            "lf_split_and_fast_path",
            [
                b">chr1 some comment\nACGTACGT\nACGT",
                b"ACGT\nACGTACGT\nACGTACGT\n",
                b"ACGTACGT\nACGTACGT\nACG\n>chr2\nTTGGTTGG\nTTGG\n",
            ],
        ),
        (
            "crlf_split_and_fast_path",
            [
                b">chr1\r\nACGTACGT\r",
                b"\nACGTACGT\r\nACGTACGT\r\n",
                b"ACGTACGT\r\nACGT\r\n>chr2\r\nTTGG\r\nTT\r\n",
            ],
        ),
    ],
)
def test_2620_bgzf_fasta_indexes_matches_samtools_faidx(
    tmp_path: Path, label: str, blocks: list[bytes]
) -> None:
    samtools = shutil.which("samtools")
    if samtools is None:
        pytest.skip("samtools not installed")
    fasta = _write_bgzf_blocks(tmp_path / f"{label}.fa.gz", blocks)
    samtools_fai = tmp_path / f"{label}.samtools.fai"
    samtools_gzi = tmp_path / f"{label}.samtools.gzi"
    subprocess.run(
        [
            samtools,
            "faidx",
            "--fai-idx",
            str(samtools_fai),
            "--gzi-idx",
            str(samtools_gzi),
            str(fasta),
        ],
        check=True,
        capture_output=True,
    )
    actual_fai, actual_gzi = ci_certify_inputs.expected_bgzf_fasta_indexes(fasta)
    assert actual_fai == samtools_fai.read_bytes()
    assert actual_gzi == samtools_gzi.read_bytes()


def test_2820_new_exact_head_worktree_needs_its_own_reference_link(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path.cwd().parent / "second")
    assert shared_reference.ensure_verified()
    assert not (Path.cwd() / "reference").exists()
    with pytest.raises(ValueError) as caught:
        validate_reference()
    message = str(caught.value)
    assert "this exact-head worktree" in message
    assert "just certify-setup --link-reference" in message
    assert "just certify-setup --reference" in message
    prepare_reference(download=False)
    validate_reference()
    assert (Path.cwd() / "reference").resolve() == shared_reference.library


def test_2820_prepared_host_reports_go_and_reference_gaps_together(
    shared_reference: ReferenceStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(Path.cwd().parent / "second")
    real_run = subprocess.run

    def no_cached_modules(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if "go" in args and "list" in args:
            raise subprocess.CalledProcessError(
                1, args, stderr="module lookup disabled"
            )
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", no_cached_modules)
    with pytest.raises(ValueError) as caught:
        ci_certify_inputs.validate_host_prerequisites(reference=True)
    message = str(caught.value)
    assert "Offline daemon Go module cache" in message
    assert "just certify-setup --link-reference" in message
