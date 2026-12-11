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

from scripts import ci_certify_inputs
from scripts.ci_certify_inputs import check_reference_bytes, validate_reference
from scripts.ci_certify_setup import prepare_reference
from scripts.ci_reference_store import ReferenceStore, fingerprint
from wgsextract_cli.core import constants
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.file_lock import exclusive_lock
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


@pytest.fixture
def shared_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReferenceStore:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "main", "primary")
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
        git("-C", "primary", "worktree", "add", "-b", name, str(tmp_path / name))
    (tmp_path / "primary/.git/info/exclude").write_text(
        "/reference\n", encoding="utf-8"
    )
    fasta, fai, gzi = _build_fixture_bgzf_fasta()
    monkeypatch.setattr(
        catalog,
        "get_available_genomes",
        lambda: [
            {
                "code": "hs38",
                "final": "hs38.fa.gz",
                "sha256": hashlib.sha256(fasta).hexdigest(),
            }
        ],
    )
    data = b"fixture\n"
    monkeypatch.setattr(
        targets,
        "HG19_TO_HG38_CHAIN",
        replace(targets.HG19_TO_HG38_CHAIN, sha256=hashlib.sha256(data).hexdigest()),
    )
    archive = tmp_path / constants.BOOTSTRAP_FILENAME
    with tarfile.open(archive, "w:gz") as stream:
        item = tarfile.TarInfo("reference/support.txt")
        item.size = len(data)
        stream.addfile(item, io.BytesIO(data))
    monkeypatch.setattr(
        constants, "BOOTSTRAP_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest()
    )

    store = ReferenceStore.for_checkout(tmp_path / "first")
    (store.library / "genomes").mkdir(parents=True)
    archive.rename(store.version / constants.BOOTSTRAP_FILENAME)
    (store.library / "support.txt").write_bytes(data)
    (store.library / targets.HG19_TO_HG38_CHAIN.name).write_bytes(data)
    (store.library / "genomes/hs38.fa.gz").write_bytes(fasta)
    (store.library / "genomes/hs38.fa.gz.fai").write_bytes(fai)
    (store.library / "genomes/hs38.fa.gz.gzi").write_bytes(gzi)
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

    job_a_ran = False

    def job_a_publishes_recovered_receipt() -> None:
        nonlocal job_a_ran
        validate_reference()
        assert store.verified()
        job_a_ran = True

    validate_reference(before_lock=job_a_publishes_recovered_receipt)
    assert job_a_ran
    assert rehash_calls == 1
    assert store.verified()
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
