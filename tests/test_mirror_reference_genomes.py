import csv
import gzip
import hashlib
import io
import json
import subprocess
from pathlib import Path

import pytest

from scripts import mirror_reference_genomes as mirror
from wgsextract_cli.core import ref_library
from wgsextract_cli.core.ref_library import downloads, processing


def test_1707_mirror_plan_excludes_unavailable_or_duplicate_assets(monkeypatch):
    def row(final: str, source: str, url: str) -> dict[str, str]:
        return {
            "final": final,
            "code": final.split(".")[0],
            "source": source,
            "url": url,
        }

    genomes = [
        row("existing.fa.gz", "GitHub", "https://example.test/mirror"),
        row("existing.fa.gz", "NIH-Alt", "https://example.test/original"),
        row("hg19_yseq.fa.gz", "YSEQ", "https://example.test/unlicensed"),
        row("uploaded.fa.gz", "NIH", "https://example.test/uploaded"),
        row("first.fa.gz", "NIH", "https://example.test/shared"),
        row("alias.fa.gz", "NIH", "https://example.test/shared"),
    ]
    monkeypatch.setattr(ref_library, "get_available_genomes", lambda: genomes)

    assert mirror.plan([], {"uploaded.fa.gz"}) == [
        {"final": "first.fa.gz", "code": "first"}
    ]
    with pytest.raises(SystemExit, match=r"Not in the catalog: typo\.fa\.gz"):
        mirror.plan(["typo.fa.gz"], set())


def test_1707_mirror_catalog_pins_assets_and_preserves_upstream_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "seed_genomes.csv"
    catalog.write_text(
        "Pyth Code,Source,Final File Name,URL\n"
        "basic,NIH,new.fa.gz,https://example.test/basic\n"
        "THGySeqp,NIH,anchor.fa.gz,https://example.test/anchor\n"
        "already,GitHub,old.fa.gz,https://example.test/existing\n"
        "alreadyAlt,NIH-Alt,old.fa.gz,https://example.test/fallback\n",
        encoding="utf-8",
    )
    existing_hash = "a" * 64
    new_hash = "b" * 64

    def release_digest(url: str) -> str:
        assert url == "https://example.test/existing"
        return existing_hash

    monkeypatch.setattr(mirror, "CATALOG", catalog)
    monkeypatch.setattr(
        downloads, "resolve_github_release_asset_sha256", release_digest
    )
    records = [
        {"final": "new.fa.gz", "url": "https://example.test/basic", "sha256": new_hash}
    ]

    text = mirror.catalog("test-tag", records)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [(r["Final File Name"], r["Source"]) for r in rows] == [
        ("new.fa.gz", "GitHub"),
        ("anchor.fa.gz", "NIH"),
        ("old.fa.gz", "GitHub"),
        ("old.fa.gz", "NIH-Alt"),
        ("new.fa.gz", "NIH-Alt"),
    ]
    assert rows[0]["URL"].endswith("/releases/download/test-tag/new.fa.gz")
    assert rows[0]["SHA256"] == new_hash
    assert rows[2]["SHA256"] == existing_hash
    assert rows[-1]["URL"] == "https://example.test/basic"
    assert not rows[-1]["SHA256"]

    catalog.write_text(text, encoding="utf-8", newline="")
    monkeypatch.setattr(downloads, "resolve_github_release_asset_sha256", pytest.fail)
    assert mirror.catalog("test-tag", records) == text


def test_1707_mirror_build_publishes_verified_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    final = "test.fa.gz"
    fasta = b">chr1\nACGTN\n"
    signature = processing.sequence_signature({"chr1": 5})
    primary = "https://example.test/primary"
    fallback = "https://example.test/fallback"
    genome = {"final": final, "code": "test", "label": "Test", "md5": signature}
    genomes = [
        genome | {"source": "NIH", "url": primary},
        genome | {"source": "UCSC-Alt", "url": fallback},
    ]

    def download(url, target, *_args, **_kwargs):
        if url == primary:
            return False
        assert url == fallback
        Path(target).write_bytes(gzip.compress(fasta))
        return True

    monkeypatch.setattr(ref_library, "get_available_genomes", lambda: genomes)
    monkeypatch.setattr(processing, "download_file", download)

    record = mirror.build(final, tmp_path)
    asset = tmp_path / final
    assert gzip.decompress(asset.read_bytes()) == fasta
    assert (
        json.loads((tmp_path / f"{final}.json").read_text(encoding="utf-8")) == record
    )
    assert record["url"] == fallback
    assert record["size"] == asset.stat().st_size
    assert record["sha256"] == hashlib.sha256(asset.read_bytes()).hexdigest()
    assert not (tmp_path / "library").exists()
    assert "UCSC bigZips" in mirror.notes([record])


@pytest.mark.parametrize("error", ["HTTP 401: Bad credentials", "connection refused"])
def test_uploaded_reports_failed_release_lookups(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    monkeypatch.setattr(
        mirror.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", error),
    )
    with pytest.raises(RuntimeError, match=error):
        mirror._uploaded("reference-v1")


def test_uploaded_accepts_a_confirmed_missing_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mirror.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "release not found\n"),
    )
    assert mirror._uploaded("reference-v1") == set()


def test_3155_listing_failure_is_not_empty_release(tmp_path, monkeypatch):
    import subprocess
    import sys

    from scripts import mirror_reference_genomes as mirror

    original = subprocess.run

    def failed_child(command, **kwargs):
        return original(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('listing failed'); sys.exit(1)",
            ],
            **kwargs,
        )

    monkeypatch.setattr(mirror.subprocess, "run", failed_child)
    with pytest.raises(RuntimeError, match="listing failed"):
        mirror._uploaded("tag")
