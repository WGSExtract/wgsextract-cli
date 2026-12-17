"""Regression tests for CLI-13: stat-validated TOFU FASTA SHA-256 caching."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.ref_library import download_manifest
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.results import CommandResult, collecting


def _write_fasta_and_manifest(
    genomes_dir: Path, name: str, content: bytes
) -> tuple[Path, Path]:
    genomes_dir.mkdir(parents=True, exist_ok=True)
    fasta = genomes_dir / name
    fasta.write_bytes(content)
    seq_len = sum(
        len(line) for line in content.splitlines() if not line.startswith(b">")
    )
    fasta.with_name(f"{name}.fai").write_text(
        f"chr1\t{seq_len}\t6\t{seq_len}\t{seq_len + 1}\n",
        encoding="utf-8",
    )
    digest = hashlib.sha256(content).hexdigest()
    manifest = download_manifest.manifest_path(fasta)
    manifest.write_text(
        json.dumps(
            {
                "verification": "trust-on-first-use",
                "url_sha256": hashlib.sha256(
                    b"https://example.invalid/ref.fa"
                ).hexdigest(),
                "sha256": digest,
                "size": len(content),
                "etag": None,
            }
        ),
        encoding="utf-8",
    )
    return fasta, manifest


def test_reference_library_caches_tofu_fasta_hash_and_invalidates_on_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    download_manifest.clear_digest_cache()
    reflib = tmp_path / "reflib"
    fasta, manifest = _write_fasta_and_manifest(
        reflib / "genomes", "hg38.fa", b">chr1\nACGTACGT\n"
    )

    calls: list[Path] = []
    real_file_digest = download_manifest.file_digest

    def counting_digest(path: Path, cancel: Any = None) -> tuple[str, int]:
        calls.append(path)
        return real_file_digest(path, cancel)

    monkeypatch.setattr(download_manifest, "file_digest", counting_digest)

    # First ReferenceLibrary construction hashes the FASTA once.
    first_result = CommandResult("test")
    with collecting(first_result):
        lib1 = ReferenceLibrary(str(reflib), None)
    assert lib1.fasta == str(fasta)
    assert calls == [fasta]
    assert any(w.code == "download_trust_on_first_use" for w in first_result.warnings)

    # Second ReferenceLibrary construction hits cache (0 extra reads) and still warns.
    second_result = CommandResult("test")
    with collecting(second_result):
        lib2 = ReferenceLibrary(str(reflib), None)
    assert lib2.fasta == str(fasta)
    assert calls == [fasta]
    assert any(w.code == "download_trust_on_first_use" for w in second_result.warnings)

    # Modifying content (different size) invalidates cache and detects corruption.
    fasta.write_bytes(b">chr1\nACGTACGTAAAA\n")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    assert len(calls) == 2

    # Restoring original bytes via atomic rename (new inode) re-hashes once, then caches.
    staged = fasta.with_name("hg38.fa.new")
    staged.write_bytes(b">chr1\nACGTACGT\n")
    os.replace(staged, fasta)
    lib3 = ReferenceLibrary(str(reflib), None)
    assert lib3.fasta == str(fasta)
    assert len(calls) == 3

    lib4 = ReferenceLibrary(str(reflib), None)
    assert lib4.fasta == str(fasta)
    assert len(calls) == 3

    # Same-size overwrite with shifted mtime invalidates cache and detects corruption.
    st_before = fasta.stat()
    fasta.write_bytes(b">chr1\nTTTTTTTT\n")
    os.utime(fasta, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    assert len(calls) == 4

    # Manifest change is still checked even when the FASTA digest is cached.
    fasta.write_bytes(b">chr1\nACGTACGT\n")
    ReferenceLibrary(str(reflib), None)
    assert len(calls) == 5
    record = json.loads(manifest.read_text(encoding="utf-8"))
    record["sha256"] = "0" * 64
    manifest.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(WGSExtractError, match="does not match the SHA-256"):
        ReferenceLibrary(str(reflib), None)
    # Digest came from cache; mismatch was still detected immediately.
    assert len(calls) == 5
