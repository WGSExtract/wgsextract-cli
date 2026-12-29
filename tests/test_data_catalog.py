"""Tests for remote data-catalog.json schema, caching, merging, and status surfacing (#3020)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from tests.network_helpers import blocked_network as blocked_network
from wgsextract_cli import api
from wgsextract_cli.api import RefListParams, RefStatusParams
from wgsextract_cli.commands.ref.library_status import print_ref_status
from wgsextract_cli.core import data_catalog
from wgsextract_cli.core.constants import BOOTSTRAP_VERSION
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.ref_library.catalog import (
    get_available_genomes,
    merge_genome_catalog,
)

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = (
    ROOT / "src/wgsextract_cli/assets/schemas/wgsextract.data-catalog.1.schema.json"
)
SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
MD5_A = "0123456789abcdef0123456789abcdef"


def _sample_catalog(**overrides: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema_version": 1,
        "catalog_version": "2026.12.22",
        "generated_at": "2026-12-22T00:00:00Z",
        "data_packs": {
            "bootstrap": {
                "version": "1.0.99",
                "min_app_version": "0.17.0",
                "url": "https://example.org/wgsextract-reference-bootstrap-1.0.99.tar.gz",
                "sha256": SHA_A,
                "size": 12_345_678,
                "parts": [
                    {
                        "url": "https://example.org/bootstrap.part0000",
                        "size": 12_345_678,
                        "sha256": SHA_A,
                    }
                ],
                "notes": "Updated chip templates.",
            },
            "dbsnp-hg38": {
                "version": "158",
                "min_app_version": "0.17.0",
                "url": "https://example.org/dbsnp-158-hg38.vcf.gz",
                "sha256": SHA_B,
                "size": 500_000_000,
            },
        },
        "genomes": [
            {
                "code": "T2Tv99",
                "tag": "T2T CHM13",
                "source": "GitHub",
                "final": "chm13v99.fa.gz",
                "url": "https://example.org/chm13v99.fa.gz",
                "label": "T2T CHM13 v99",
                "description": "Test remote T2T assembly",
                "sn_count": 25,
                "md5": MD5_A,
                "sha256": SHA_C,
                "size": 999_000_000,
                "y_par_masked": True,
                "min_app_version": "0.17.0",
                "terms": {
                    "source_url": "https://example.org/source",
                    "license": "CC0-1.0",
                    "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
                    "attribution": "Test Consortium",
                    "restrictions": "None",
                },
            }
        ],
    }
    doc.update(overrides)
    return doc


def test_schema_validates_sample_catalog_and_rejects_invalid_shape() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    sample = _sample_catalog()
    jsonschema.validate(instance=sample, schema=schema)
    parsed = data_catalog.parse_catalog_bytes(json.dumps(sample).encode("utf-8"))
    assert parsed["catalog_version"] == "2026.12.22"

    bad = _sample_catalog(schema_version=2)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=bad, schema=schema)
    with pytest.raises(ValueError, match="schema_version"):
        data_catalog.validate_catalog_document(bad)


@pytest.mark.parametrize(
    ("mutator", "pattern"),
    [
        (lambda d: d.update(schema_version=True), "schema_version"),
        (lambda d: d.update(extra=1), "unknown field"),
        (
            lambda d: d["data_packs"]["bootstrap"].update(url="http://example.org/x"),
            "scheme https",
        ),
        (
            lambda d: d["data_packs"]["bootstrap"].update(sha256="not-a-sha"),
            "SHA-256",
        ),
        (
            lambda d: d["data_packs"]["bootstrap"].update(size=10),
            "total size",
        ),
        (
            lambda d: d["data_packs"]["bootstrap"].update(max_app_version="0.16.0"),
            "precedes min_app_version",
        ),
        (
            lambda d: d["genomes"][0].update(final="../evil.fa.gz"),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(final="nested/evil.fa.gz"),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(final="C:outside.fa.gz"),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(final="bad?.fa.gz"),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(final="CON.fa.gz"),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(final="trailing."),
            "plain filename",
        ),
        (
            lambda d: d["genomes"][0].update(sha256=""),
            "SHA-256",
        ),
        (
            lambda d: d["genomes"][0].update(md5="bad"),
            "MD5",
        ),
    ],
)
def test_validate_catalog_rejects_unsafe_or_malformed_entries(
    mutator: Any, pattern: str
) -> None:
    doc = _sample_catalog()
    mutator(doc)
    with pytest.raises(ValueError, match=pattern):
        data_catalog.validate_catalog_document(doc)


def test_parse_catalog_rejects_oversized_and_invalid_json() -> None:
    with pytest.raises(ValueError, match="maximum allowed size"):
        data_catalog.parse_catalog_bytes(b" " * (data_catalog.MAX_CATALOG_BYTES + 1))
    with pytest.raises(ValueError, match="not valid UTF-8 JSON"):
        data_catalog.parse_catalog_bytes(b"{not-json")


def test_version_compatibility_and_comparison() -> None:
    assert data_catalog.compare_versions("1.0.3", "1.0.4") == -1
    assert data_catalog.compare_versions("1.0.3", "1.0.3") == 0
    assert data_catalog.compare_versions("1.1", "1.0.9") == 1
    assert data_catalog.compare_versions("v66.p1", "v66.p2") == -1
    assert data_catalog.compare_versions("2026-11-17", "2026-12-22") == -1
    assert data_catalog.compare_versions("1.0.3", "snapshot") is None
    assert data_catalog.is_newer_version("1.0.3", "1.0.4") is True
    assert data_catalog.is_newer_version("1.0.4", "1.0.3") is False
    assert data_catalog.is_newer_version("1.0.3", "latest") is False

    doc = _sample_catalog(
        data_packs={
            "old-only": {
                "version": "1.0.0",
                "min_app_version": "0.10.0",
                "max_app_version": "0.16.9",
                "url": "https://example.org/old",
                "sha256": SHA_A,
            },
            "future-only": {
                "version": "2.0.0",
                "min_app_version": "0.99.0",
                "url": "https://example.org/future",
                "sha256": SHA_B,
            },
            "compatible": {
                "version": "1.1.0",
                "min_app_version": "0.17.0",
                "max_app_version": "0.18.0",
                "url": "https://example.org/ok",
                "sha256": SHA_C,
            },
        }
    )
    packs = data_catalog.compatible_data_packs(doc, app_version="0.17.2")
    assert list(packs) == ["compatible"]


def test_refresh_redacts_signed_urls_from_fetch_failures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def timeout(url: str, seconds: float) -> bytes:
        raise TimeoutError(f"Timed out fetching {url} (signature=example-signature)")

    with network_options("full", False):
        result = data_catalog.refresh_data_catalog(
            allow_update_checks=True,
            url="https://example.org/catalog.json?signature=example-signature",
            cache_file=tmp_path / "cache.json",
            fetcher=timeout,
        )
    assert result.status == "error"
    assert result.error and "Timed out" in result.error
    assert "example-signature" not in result.error
    assert "example-signature" not in caplog.text


def test_refresh_respects_opt_in_network_mode_and_preserves_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / ".data-catalog.json"
    calls: list[str] = []

    def fake_fetch(url: str, timeout: float) -> bytes:
        calls.append(url)
        return json.dumps(_sample_catalog()).encode("utf-8")

    # Disabled by default: never touches network.
    res = data_catalog.refresh_data_catalog(cache_file=cache_file, fetcher=fake_fetch)
    assert res.status == "disabled"
    assert calls == []
    assert not cache_file.exists()

    # Network mode off: never touches network.
    with network_options("off", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True, cache_file=cache_file, fetcher=fake_fetch
        )
    assert res.status == "offline"
    assert calls == []

    # Non-HTTPS URL refused without fetching.
    with network_options("full", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True,
            url="http://example.org/data-catalog.json",
            cache_file=cache_file,
            fetcher=fake_fetch,
        )
    assert res.status == "invalid"
    assert calls == []

    # Valid opt-in fetch writes cache atomically.
    with network_options("low", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True, cache_file=cache_file, fetcher=fake_fetch
        )
    assert res.status == "updated"
    assert cache_file.is_file()
    assert len(calls) == 1

    # Identical payload reports unchanged.
    with network_options("full", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True, cache_file=cache_file, fetcher=fake_fetch
        )
    assert res.status == "unchanged"

    # Corrupt remote response keeps last validated cache intact.
    with network_options("full", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True,
            cache_file=cache_file,
            fetcher=lambda _u, _t: b"{corrupt",
        )
    assert res.status == "invalid"
    assert res.catalog is not None
    assert res.catalog["catalog_version"] == "2026.12.22"

    # Network error keeps last validated cache intact.
    def boom(_u: str, _t: float) -> bytes:
        raise OSError("network down")

    with network_options("full", False):
        res = data_catalog.refresh_data_catalog(
            allow_update_checks=True, cache_file=cache_file, fetcher=boom
        )
    assert res.status == "error"
    assert res.catalog is not None
    assert res.catalog["catalog_version"] == "2026.12.22"


def test_load_cached_catalog_falls_back_on_corrupt_symlink_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_root = tmp_path / "app"
    lib_dir = tmp_path / "lib"
    (app_root / "state").mkdir(parents=True)
    lib_dir.mkdir()
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: app_root)

    assert data_catalog.load_cached_catalog(lib_dir) is None

    # Corrupt cache file falls back cleanly to None.
    corrupt = lib_dir / data_catalog.CACHE_FILENAME
    corrupt.write_text("not json", encoding="utf-8")
    assert data_catalog.load_cached_catalog(lib_dir) is None

    # App state cache used when library cache is absent/invalid.
    state_cache = app_root / "state" / data_catalog.STATE_CACHE_FILENAME
    state_cache.write_text(
        json.dumps(_sample_catalog(catalog_version="state-v1")), encoding="utf-8"
    )
    loaded = data_catalog.load_cached_catalog(lib_dir)
    assert loaded is not None and loaded["catalog_version"] == "state-v1"

    # Valid library cache takes precedence over app state cache.
    corrupt.write_text(
        json.dumps(_sample_catalog(catalog_version="lib-v2")), encoding="utf-8"
    )
    loaded = data_catalog.load_cached_catalog(lib_dir)
    assert loaded is not None and loaded["catalog_version"] == "lib-v2"

    # Symlinked cache is ignored.
    link = tmp_path / "symlink-catalog.json"
    os.symlink(corrupt, link)
    assert data_catalog.load_cached_catalog(cache_file=link) is None


def test_merge_genome_catalog_updates_groups_appends_and_guards_filename() -> None:
    bundled = [
        {
            "code": "T2Tv20",
            "tag": "T2T CHM13",
            "source": "GitHub",
            "final": "chm13v2.0_maskedY.fa.gz",
            "url": "https://old.example.org/chm13.fa.gz",
            "label": "T2T CHM13 v2.0",
            "description": "bundled",
            "sn_count": 25,
            "md5": MD5_A,
            "sha256": SHA_A,
            "size": 100,
            "y_par_masked": True,
            "terms": {"license": "CC0-1.0"},
        },
        {
            "code": "hg38",
            "tag": "hg38h",
            "source": "GitHub",
            "final": "hg38.fa.gz",
            "url": "https://old.example.org/hg38.fa.gz",
            "label": "hg38",
            "description": "bundled",
            "sn_count": 455,
            "md5": MD5_A,
            "sha256": SHA_A,
            "size": 200,
            "y_par_masked": False,
            "terms": {"license": "unspecified", "reason": "test"},
        },
    ]
    remote = [
        # Valid in-place mirror update (same final filename).
        {
            "code": "T2Tv20",
            "source": "GitHub",
            "final": "chm13v2.0_maskedY.fa.gz",
            "url": "https://new.example.org/chm13.fa.gz",
            "label": "T2T CHM13 v2.0",
            "sha256": SHA_B,
            "size": 150,
            "min_app_version": "0.17.0",
        },
        # Rejected update attempting to change final filename of existing genome.
        {
            "code": "hg38",
            "source": "GitHub",
            "final": "different.fa.gz",
            "url": "https://evil.example.org/different.fa.gz",
            "label": "hg38 hijacked",
            "sha256": SHA_C,
            "size": 300,
            "min_app_version": "0.17.0",
        },
        # New mirror for T2Tv20 grouped beside it.
        {
            "code": "T2Tv20",
            "source": "Mirror2-Alt",
            "final": "chm13v2.0_maskedY.fa.gz",
            "url": "https://mirror2.example.org/chm13.fa.gz",
            "label": "T2T CHM13 v2.0 (Mirror2)",
            "sha256": SHA_B,
            "size": 150,
            "min_app_version": "0.17.0",
        },
        # Brand new remote genome appended.
        _sample_catalog()["genomes"][0],
    ]
    merged = merge_genome_catalog(bundled, remote, terms_by_code={})
    assert [g["code"] for g in merged] == ["T2Tv20", "T2Tv20", "hg38", "T2Tv99"]
    assert merged[0]["url"] == "https://new.example.org/chm13.fa.gz"
    assert merged[0]["sha256"] == SHA_B
    assert merged[1]["source"] == "Mirror2-Alt"
    assert merged[2]["final"] == "hg38.fa.gz"
    assert merged[2]["url"] == "https://old.example.org/hg38.fa.gz"
    assert merged[3]["terms"]["license"] == "CC0-1.0"


def test_ref_list_and_ref_status_surface_remote_catalog_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    app_root = tmp_path / "app"
    reflib = tmp_path / "reference"
    (reflib / "aadr").mkdir(parents=True)
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: app_root)

    # Install bootstrap at current bundled version, AADR placeholder, and gene maps.
    (reflib / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    (reflib / "downloads").mkdir()
    (reflib / "downloads" / "genes_hg19.tsv").write_text("g\n", encoding="utf-8")
    (reflib / "downloads" / "genes_hg38.tsv").write_text("g\n", encoding="utf-8")
    (reflib / "downloads" / "clinvar_hg38.vcf.gz").write_text("v\n", encoding="utf-8")
    (reflib / "downloads" / "clinvar_hg38.vcf.gz.tbi").write_text(
        "i\n", encoding="utf-8"
    )
    (reflib / "aadr" / "v66.p1.tsv.gz").write_text("a\n", encoding="utf-8")
    (reflib / "aadr" / "v66.p1_2M.aadr.patch.PUB.snp.gz").write_text(
        "b\n", encoding="utf-8"
    )

    doc = _sample_catalog(
        data_packs={
            **_sample_catalog()["data_packs"],
            "aadr": {
                "version": "v66.p2",
                "min_app_version": "0.17.0",
                "url": "https://example.org/aadr-v66.p2.tar.gz",
                "sha256": SHA_A,
                "size": 40_000_000,
            },
            "gene-map": {
                "version": "2099-01-01",
                "min_app_version": "0.17.0",
                "url": "https://example.org/gene-map.tar.gz",
                "sha256": SHA_B,
            },
            "clinvar-hg38": {
                "version": "2099-01-01",
                "min_app_version": "0.17.0",
                "url": "https://example.org/clinvar-hg38.vcf.gz",
                "sha256": SHA_C,
            },
            "ancestry": {
                "version": "99",
                "min_app_version": "99.0.0",
                "url": "https://example.org/ancestry-v99.npz",
                "sha256": SHA_C,
            },
        }
    )
    (reflib / data_catalog.CACHE_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    data_catalog.clear_catalog_caches()

    listed_details = api.ref.list(RefListParams(ref=reflib)).details
    assert listed_details is not None
    listed = listed_details["genomes"]
    assert isinstance(listed, list)
    remote_row = next(g for g in listed if g["code"] == "T2Tv99")
    assert remote_row["remote_bytes"] == 999_000_000
    assert remote_row["terms"]["license"] == "CC0-1.0"
    assert any(g["code"] == "T2Tv99" for g in get_available_genomes(reflib))

    status_details = api.ref.status(RefStatusParams(ref=reflib)).details
    assert status_details is not None
    status: dict[str, Any] = dict(status_details)
    assert status["dataCatalog"]["cached"] is True
    assert status["dataCatalog"]["catalogVersion"] == "2026.12.22"
    assert status["bootstrap"]["availableVersion"] == "1.0.99"
    assert status["bootstrap"]["downloadBytes"] == 12_345_678
    assert status["bootstrap"]["updateAvailable"] is True
    assert status["aadr"]["updateAvailable"] is True
    assert status["geneMap"]["updateAvailable"] is True
    assert status["annotations"]["clinvar"]["hg38"]["updateAvailable"] is True
    assert "updateAvailable" not in status["ancestry"]  # filtered by min_app_version

    print_ref_status(status)
    output = capsys.readouterr().out
    assert "Bootstrap assets: installed (update available: v1.0.99)" in output
    assert "Gene maps: installed (update available)" in output
    assert "update available" in output

    inv_details = api.ref.status(
        RefStatusParams(ref=reflib, inventory_only=True)
    ).details
    assert inv_details is not None
    inv: dict[str, Any] = dict(inv_details)
    assert inv["bootstrap"]["updateAvailable"] is True
    assert inv["managedResources"]["shared"]["aadr"] == "update"
    assert inv["managedResources"]["hg38"]["gene-map"] == "update"
    assert inv["annotations"]["clinvar"]["hg38"]["updateAvailable"] is True


def test_effective_bootstrap_release_uses_same_major_remote_and_rejects_new_major(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core.constants import BOOTSTRAP_MAJOR, BOOTSTRAP_URL
    from wgsextract_cli.core.ref_library.catalog import library_mirrors
    from wgsextract_cli.core.ref_library.processing import effective_bootstrap_release

    app_root = tmp_path / "app"
    reflib = tmp_path / "reference"
    reflib.mkdir()
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: app_root)

    # Same-major newer bootstrap is adopted.
    doc = _sample_catalog()
    (reflib / data_catalog.CACHE_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    data_catalog.clear_catalog_caches()
    ver, url, sha, size = effective_bootstrap_release(reflib)
    assert ver == "1.0.99"
    assert url == "https://example.org/wgsextract-reference-bootstrap-1.0.99.tar.gz"
    assert sha == SHA_A
    assert size == 12_345_678

    # `ref get` mirror lookup sees remote genomes with pinned sha256.
    mirrors = library_mirrors("T2Tv99", reflib_dir=reflib)
    assert len(mirrors) == 1
    assert mirrors[0]["sha256"] == SHA_C
    assert mirrors[0]["url"] == "https://example.org/chm13v99.fa.gz"

    # Cross-major remote bootstrap is ignored so breaking layouts are never pulled out-of-band.
    next_major = _sample_catalog(
        data_packs={
            "bootstrap": {
                "version": f"{BOOTSTRAP_MAJOR + 1}.0.0",
                "min_app_version": "0.17.0",
                "url": "https://example.org/bootstrap-v2.tar.gz",
                "sha256": SHA_B,
            }
        }
    )
    (reflib / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(next_major), encoding="utf-8"
    )
    data_catalog.clear_catalog_caches()
    ver2, url2, _, _ = effective_bootstrap_release(reflib)
    assert ver2 == BOOTSTRAP_VERSION
    assert url2 == BOOTSTRAP_URL


def test_data_catalog_cli_entrypoint_disabled_and_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: tmp_path / "app")
    assert data_catalog._cli_main(["--ref", str(tmp_path)]) == 0
    disabled = json.loads(capsys.readouterr().out)
    assert disabled["status"] == "disabled"

    assert (
        data_catalog._cli_main(
            ["--allow-update-checks", "--network", "off", "--ref", str(tmp_path)]
        )
        == 0
    )
    offline = json.loads(capsys.readouterr().out)
    assert offline["status"] == "offline"


def test_release_script_build_validate_and_sync_reuse_or_create(
    tmp_path: Path,
) -> None:
    from scripts import data_catalog as catalog_script

    built = catalog_script.build_catalog(
        catalog_version="v0.19.0",
        min_app_version="0.19.0",
        generated_at="2026-12-22T00:00:00Z",
    )
    assert "bootstrap" in built["data_packs"]
    assert "dbsnp-hg38" in built["data_packs"]
    assert any(g["code"] == "T2Tv20" for g in built["genomes"])

    out_path = tmp_path / "data-catalog.json"
    ref_path = tmp_path / "data-catalog-ref.json"
    gh_out = tmp_path / "github-output.txt"

    # First release with no existing catalog creates a new one.
    assert (
        catalog_script.main(
            [
                "sync-release",
                "--tag",
                "v0.19.0",
                "--output",
                str(out_path),
                "--ref-output",
                str(ref_path),
                "--github-output",
                str(gh_out),
            ]
        )
        == 0
    )
    assert catalog_script.validate_file(out_path)["catalog_version"] == "v0.19.0"
    assert out_path.with_name("data-catalog.json.sha256").is_file()
    ref_doc = json.loads(ref_path.read_text(encoding="utf-8"))
    assert ref_doc["action"] == "create"
    assert ref_doc["catalog_version"] == "v0.19.0"
    assert "action=create" in gh_out.read_text(encoding="utf-8")

    # Next app release with identical data packs & genomes reuses the existing latest catalog.
    reused_out = tmp_path / "reused.json"
    reused_ref = tmp_path / "reused-ref.json"
    assert (
        catalog_script.main(
            [
                "sync-release",
                "--tag",
                "v0.19.1",
                "--existing",
                str(out_path),
                "--output",
                str(reused_out),
                "--ref-output",
                str(reused_ref),
            ]
        )
        == 0
    )
    assert reused_out.read_bytes() == out_path.read_bytes()
    assert json.loads(reused_ref.read_text(encoding="utf-8"))["action"] == "reuse"
    assert (
        json.loads(reused_ref.read_text(encoding="utf-8"))["catalog_version"]
        == "v0.19.0"
    )

    # If existing catalog is missing a genome or has an older bootstrap, sync creates a new catalog
    # while preserving any strictly newer out-of-band pack from existing.
    stale = json.loads(out_path.read_text(encoding="utf-8"))
    stale["catalog_version"] = "v0.18.0"
    stale["data_packs"]["bootstrap"]["version"] = "1.0.0"
    stale["data_packs"]["aadr"]["version"] = "v99.p1"  # newer out-of-band pack
    stale["genomes"] = stale["genomes"][:-1]
    stale_path = tmp_path / "stale.json"
    stale_path.write_text(json.dumps(stale), encoding="utf-8")

    action, merged_doc, _ = catalog_script.sync_release_catalog(
        tag="v0.19.2",
        existing_bytes=stale_path.read_bytes(),
    )
    assert action == "create"
    assert merged_doc["catalog_version"] == "v0.19.2"
    assert merged_doc["data_packs"]["bootstrap"]["version"] == BOOTSTRAP_VERSION
    assert merged_doc["data_packs"]["aadr"]["version"] == "v99.p1"
    assert len(merged_doc["genomes"]) == len(built["genomes"])


def test_copilot_review_fixes_omitted_fields_cache_fallback_bootstrap_major_and_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import data_catalog as catalog_script
    from wgsextract_cli.commands.ref.genomes import _catalog_genome
    from wgsextract_cli.commands.ref.library_status import (
        _pack_installed_version_defaults,
        _ybrowse_snapshot_date,
    )
    from wgsextract_cli.core.constants import BOOTSTRAP_MAJOR
    from wgsextract_cli.core.ref_library.catalog import library_mirrors

    # 1. Mirror-only remote genome entry omitting md5/tag/description preserves bundled values.
    mirror_only = data_catalog.validate_catalog_document(
        {
            "schema_version": 1,
            "data_packs": {},
            "genomes": [
                {
                    "code": "T2Tv20",
                    "source": "GitHub",
                    "final": "chm13v2.0_maskedY.fa.gz",
                    "url": "https://mirror.example.org/chm13v2.0_maskedY.fa.gz",
                    "label": "T2T CHM13 v2.0 (masked Y PAR) (Rec)",
                    "sha256": SHA_B,
                    "min_app_version": "0.17.0",
                }
            ],
        }
    )
    assert "md5" not in mirror_only["genomes"][0]
    bundled = [
        {
            "code": "T2Tv20",
            "tag": "T2T CHM13",
            "source": "GitHub",
            "final": "chm13v2.0_maskedY.fa.gz",
            "url": "https://old.example.org/chm13v2.0_maskedY.fa.gz",
            "label": "T2T CHM13 v2.0 (masked Y PAR) (Rec)",
            "description": "original description",
            "sn_count": 25,
            "md5": MD5_A,
            "sha256": SHA_A,
            "size": 100,
            "y_par_masked": True,
            "terms": {"license": "CC0-1.0"},
        }
    ]
    merged = merge_genome_catalog(bundled, mirror_only["genomes"], terms_by_code={})
    assert merged[0]["url"] == "https://mirror.example.org/chm13v2.0_maskedY.fa.gz"
    assert merged[0]["sha256"] == SHA_B
    assert merged[0]["md5"] == MD5_A
    assert merged[0]["tag"] == "T2T CHM13"
    assert merged[0]["description"] == "original description"

    # 2. Corrupt library cache falls back to valid app-state cache for genomes too.
    app_root = tmp_path / "app"
    lib_b = tmp_path / "lib_b"
    (app_root / "state").mkdir(parents=True)
    lib_b.mkdir()
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: app_root)
    (app_root / "state" / data_catalog.STATE_CACHE_FILENAME).write_text(
        json.dumps(_sample_catalog()), encoding="utf-8"
    )
    (lib_b / data_catalog.CACHE_FILENAME).write_text("{corrupt", encoding="utf-8")
    data_catalog.clear_catalog_caches()
    assert data_catalog.active_cache_path(lib_b) == (
        app_root / "state" / data_catalog.STATE_CACHE_FILENAME
    )
    assert any(g["code"] == "T2Tv99" for g in get_available_genomes(lib_b))

    # 3. Scoped genome lookup & removal honor reflib_dir even when app state has no cache.
    (app_root / "state" / data_catalog.STATE_CACHE_FILENAME).unlink()
    (lib_b / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(_sample_catalog()), encoding="utf-8"
    )
    data_catalog.clear_catalog_caches()
    assert library_mirrors("T2Tv99", reflib_dir=lib_b)[0]["sha256"] == SHA_C
    assert _catalog_genome("T2Tv99", reflib_dir=lib_b)["final"] == "chm13v99.fa.gz"

    # 4. Cross-major bootstrap in remote catalog does not surface updateAvailable in ref status.
    (lib_b / f".bootstrap-{BOOTSTRAP_VERSION}").write_text("ok\n", encoding="utf-8")
    (lib_b / "downloads").mkdir()
    (lib_b / "downloads" / "cytobands_hg38.tsv").write_text("c\n", encoding="utf-8")
    cross_major = _sample_catalog(
        data_packs={
            "bootstrap": {
                "version": f"{BOOTSTRAP_MAJOR + 1}.0.0",
                "min_app_version": "0.17.0",
                "url": "https://example.org/bootstrap-v2.tar.gz",
                "sha256": SHA_B,
            },
            "cytobands-hg38": {
                "version": "2099-01-01",
                "min_app_version": "0.17.0",
                "url": "https://example.org/cytobands_hg38.txt.gz",
                "sha256": SHA_A,
            },
        }
    )
    (lib_b / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(cross_major), encoding="utf-8"
    )
    data_catalog.clear_catalog_caches()
    st_raw = api.ref.status(RefStatusParams(ref=lib_b)).details
    assert st_raw is not None
    st: dict[str, Any] = dict(st_raw)
    assert st["bootstrap"]["updateAvailable"] is False
    assert st["bootstrap"]["availableVersion"] == BOOTSTRAP_VERSION
    inv_raw = api.ref.status(RefStatusParams(ref=lib_b, inventory_only=True)).details
    assert inv_raw is not None
    inv: dict[str, Any] = dict(inv_raw)
    assert inv["managedResources"]["hg38"]["cytobands"] == "update"

    # 5. Yleaf / Haplogrep defaults have real versions; yBrowse date reads manifest.json.
    defaults = _pack_installed_version_defaults()
    assert defaults["yleaf"] is not None
    assert defaults["haplogrep"] is not None
    snap = tmp_path / "abcdef0123456789"
    snap.mkdir()
    (snap / "manifest.json").write_text(
        json.dumps({"retrieved_at": "2026-11-10T12:00:00Z"}), encoding="utf-8"
    )
    assert _ybrowse_snapshot_date(snap) == "2026-11-10"

    # 6. Revision-aware sync_release preserves newer out-of-band genome mirror updates.
    current = catalog_script.build_catalog(
        catalog_version="v0.19.0",
        min_app_version="0.19.0",
        generated_at="2026-12-22T00:00:00Z",
    )
    published = json.loads(json.dumps(current))
    published["genomes"][0]["url"] = "https://cdn.example.org/new-mirror.fa.gz"
    published["genomes"][0]["sha256"] = SHA_B
    published["genomes"][0]["revision"] = 2
    assert (
        catalog_script.reusable_existing_catalog(
            published, current, app_version="0.19.0"
        )
        is True
    )
    merged_rel = catalog_script.merge_for_new_release(
        published, current, catalog_version="v0.19.1", app_version="0.19.1"
    )
    assert merged_rel["genomes"][0]["url"] == "https://cdn.example.org/new-mirror.fa.gz"
    assert merged_rel["genomes"][0]["revision"] == 2


def test_bootstrap_version_format_restricted() -> None:
    for bad in ("v1.0.99", "1.1", "1.0.99-rc1"):
        doc = _sample_catalog(
            data_packs={
                "bootstrap": {
                    "version": bad,
                    "min_app_version": "0.17.0",
                    "url": "https://example.org/bootstrap.tar.gz",
                    "sha256": SHA_A,
                }
            }
        )
        with pytest.raises(ValueError, match="major.minor.patch"):
            data_catalog.validate_catalog_document(doc)

    good = _sample_catalog(
        data_packs={
            "bootstrap": {
                "version": "1.0.99",
                "min_app_version": "0.17.0",
                "url": "https://example.org/bootstrap.tar.gz",
                "sha256": SHA_A,
            }
        }
    )
    validated = data_catalog.validate_catalog_document(good)
    assert validated["data_packs"]["bootstrap"]["version"] == "1.0.99"


def test_spliceai_comparable_baseline_version() -> None:
    from wgsextract_cli.commands.ref.library_status import _bundled_mirror_version

    baseline = _bundled_mirror_version("spliceai-hg38")
    assert baseline == "1.4"
    assert data_catalog.compare_versions("1.5", baseline) == 1
    assert data_catalog.compare_versions("1.4", baseline) == 0


def test_gene_map_updates_are_compared_per_build(tmp_path: Path) -> None:
    from wgsextract_cli import api
    from wgsextract_cli.api._specs.ref import RefStatusParams

    reflib = tmp_path / "reflib"
    gene_dir = reflib / "downloads"
    gene_dir.mkdir(parents=True)
    (gene_dir / "genes_hg19.tsv").write_text("hg19\n", encoding="utf-8")
    (gene_dir / "genes_hg38.tsv").write_text("hg38\n", encoding="utf-8")
    doc = _sample_catalog(
        data_packs={
            "gene-map-hg19": {
                "version": "2099-01-01",
                "min_app_version": "0.17.0",
                "url": "https://example.org/genes_hg19.gtf.gz",
                "sha256": SHA_A,
                "size": 1234,
            },
            "gene-map-hg38": {
                "version": "2020-01-01",
                "min_app_version": "0.17.0",
                "url": "https://example.org/genes_hg38.gtf.gz",
                "sha256": SHA_B,
                "size": 5678,
            },
        }
    )
    (reflib / data_catalog.CACHE_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    data_catalog.clear_catalog_caches()

    inv: dict[str, Any] = dict(
        api.ref.status(RefStatusParams(ref=reflib, inventory_only=True)).details or {}
    )
    assert inv["managedResources"]["hg19"]["gene-map"] == "update"
    assert inv["managedResources"]["hg38"]["gene-map"] == "installed"

    full: dict[str, Any] = dict(
        api.ref.status(RefStatusParams(ref=reflib)).details or {}
    )
    assert full["geneMap"]["updateAvailable"] is True
    assert full["geneMap"]["availableVersion"] == "2099-01-01"
    assert full["geneMap"]["downloadBytes"] == 1234


def test_explicit_library_remote_genome_used_in_rerun_plan_and_checksums(
    tmp_path: Path,
) -> None:
    from wgsextract_cli.api._specs.ref import RefGetParams
    from wgsextract_cli.server.job_rerun_plan import catalog_files
    from wgsextract_cli.server.reference_checksum_paths import _genome_checksum_paths

    reflib = tmp_path / "custom_reflib"
    reflib.mkdir()
    doc = _sample_catalog(
        genomes=[
            {
                "code": "CUSTOM_PLAN_99",
                "tag": "custom99",
                "source": "Example",
                "final": "custom_plan_99.fa.gz",
                "url": "https://example.org/custom_plan_99.fa.gz",
                "label": "Custom Plan 99",
                "sha256": SHA_A,
                "size": 987654321,
                "min_app_version": "0.17.0",
            }
        ]
    )
    (reflib / data_catalog.CACHE_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    data_catalog.clear_catalog_caches()

    params = RefGetParams(genome="CUSTOM_PLAN_99", ref=reflib)
    planned = catalog_files(params)
    assert planned == [
        (
            "https://example.org/custom_plan_99.fa.gz",
            reflib / "genomes" / "custom_plan_99.fa.gz",
        )
    ]
    checksum_paths = list(_genome_checksum_paths(params))
    assert any(p.name.startswith("custom_plan_99.fa.gz") for p in checksum_paths)


def test_ref_list_prefers_merged_catalog_size_over_pinned_fallback(
    tmp_path: Path,
) -> None:
    from wgsextract_cli import api
    from wgsextract_cli.api._specs.ref import RefListParams
    from wgsextract_cli.core.ref_library.catalog import (
        PINNED_GENOME_SIZES,
        get_available_genomes,
    )

    pinned = next(
        g for g in get_available_genomes() if g.get("url") in PINNED_GENOME_SIZES
    )
    new_size = PINNED_GENOME_SIZES[pinned["url"]] + 4242
    reflib = tmp_path / "reflib"
    reflib.mkdir()
    doc = _sample_catalog(
        genomes=[
            {
                "code": pinned["code"],
                "source": pinned["source"],
                "final": pinned["final"],
                "url": pinned["url"],
                "label": pinned["label"],
                "sha256": SHA_B,
                "size": new_size,
                "revision": 2,
                "min_app_version": "0.17.0",
            }
        ]
    )
    (reflib / data_catalog.CACHE_FILENAME).write_text(json.dumps(doc), encoding="utf-8")
    data_catalog.clear_catalog_caches()

    details: dict[str, Any] = dict(
        api.ref.list(RefListParams(ref=reflib)).details or {}
    )
    entry = next(g for g in details["genomes"] if g["code"] == pinned["code"])
    assert entry["remote_bytes"] == new_size


def test_bootstrap_upgrade_replaces_managed_files_and_keeps_user_files(
    tmp_path: Path,
) -> None:
    import io
    import tarfile

    from wgsextract_cli.core.ref_library.bootstrap_scope import (
        BOOTSTRAP_REPLACE_FILES,
        BOOTSTRAP_REPLACE_PREFIXES,
    )
    from wgsextract_cli.core.ref_library.processing import extract_archive_keep_existing

    reflib = tmp_path / "reflib"
    (reflib / "microarray" / "raw_file_templates").mkdir(parents=True)
    managed = reflib / "microarray" / "raw_file_templates" / "sample.csv"
    managed.write_text("old-template\n", encoding="utf-8")
    readme = reflib / "00README.txt"
    readme.write_text("old-readme\n", encoding="utf-8")
    user_file = reflib / "custom_user_notes.txt"
    user_file.write_text("keep-me\n", encoding="utf-8")

    archive = tmp_path / "bootstrap.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for arcname, payload in (
            ("00README.txt", b"new-readme\n"),
            ("microarray/raw_file_templates/sample.csv", b"new-template\n"),
            ("custom_user_notes.txt", b"overwrite-attempt\n"),
        ):
            info = tarfile.TarInfo(name=arcname)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

    extract_archive_keep_existing(
        str(archive),
        str(reflib),
        replace_files=BOOTSTRAP_REPLACE_FILES,
        replace_prefixes=BOOTSTRAP_REPLACE_PREFIXES,
    )
    assert readme.read_text(encoding="utf-8") == "new-readme\n"
    assert managed.read_text(encoding="utf-8") == "new-template\n"
    assert user_file.read_text(encoding="utf-8") == "keep-me\n"


def test_cli_main_loads_config_network_mode_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from wgsextract_cli.core import config as core_config
    from wgsextract_cli.core._context_state import ConfigState
    from wgsextract_cli.core.execution_context import bound

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "config.toml"
    cfg_path.write_text('network_mode = "off"\n', encoding="utf-8")
    monkeypatch.setattr(core_config, "config_layer_paths", lambda: [cfg_path])
    with bound(config=ConfigState(path=cfg_path, values={}, loaded=False)):
        rc = data_catalog._cli_main(
            [
                "--allow-update-checks",
                "--ref",
                str(tmp_path),
                "--url",
                "https://127.0.0.1:1/data-catalog.json",
            ]
        )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "offline"


def test_online_only_cache_and_ybrowse_manifest_do_not_recall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    from wgsextract_cli.commands.ref.library_status import _ybrowse_snapshot_date
    from wgsextract_cli.core import ybrowse as ybrowse_core
    from wgsextract_cli.core.dataless_io import OnlineOnlyError

    reflib = tmp_path / "reflib"
    reflib.mkdir()
    cache = reflib / data_catalog.CACHE_FILENAME
    cache.write_text(json.dumps(_sample_catalog()), encoding="utf-8")
    data_catalog.clear_catalog_caches()

    @contextmanager
    def _raise_online_only(path: object) -> Iterator[None]:
        raise OnlineOnlyError(str(path))
        yield  # pragma: no cover

    monkeypatch.setattr(data_catalog, "reference_read", _raise_online_only)
    assert data_catalog.load_cached_catalog(reflib) is None

    snap = tmp_path / "2026-10-01"
    snap.mkdir()
    (snap / "manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(ybrowse_core, "reference_read", _raise_online_only)
    assert _ybrowse_snapshot_date(snap) == "2026-10-01"


def test_stale_cached_catalog_does_not_override_newer_bundled_genome() -> None:
    from wgsextract_cli.core.ref_library.catalog import merge_genome_catalog

    bundled = [
        {
            "code": "HS38",
            "source": "NIH",
            "final": "hs38.fa.gz",
            "url": "https://new-bundled.example.org/hs38.fa.gz",
            "label": "GRCh38",
            "sha256": SHA_B,
        }
    ]
    stale_remote = [
        {
            "code": "HS38",
            "source": "NIH",
            "final": "hs38.fa.gz",
            "url": "https://old-cached.example.org/hs38.fa.gz",
            "label": "GRCh38",
            "sha256": SHA_A,
            "min_app_version": "0.18.0",
            "revision": 1,
        }
    ]
    # Cached catalog from v0.18.0 must not revert bundled v0.19.0 URL/checksum.
    merged_stale = merge_genome_catalog(
        bundled,
        stale_remote,
        catalog_version="v0.18.0",
        app_version="0.19.0",
    )
    assert merged_stale[0]["url"] == "https://new-bundled.example.org/hs38.fa.gz"
    assert merged_stale[0]["sha256"] == SHA_B

    # A bumped out-of-band revision (> 1) still overrides the bundled row.
    fresher_remote = [{**stale_remote[0], "revision": 2}]
    merged_fresh = merge_genome_catalog(
        bundled,
        fresher_remote,
        catalog_version="v0.18.0",
        app_version="0.19.0",
    )
    assert merged_fresh[0]["url"] == "https://old-cached.example.org/hs38.fa.gz"
    assert merged_fresh[0]["sha256"] == SHA_A


def test_bootstrap_upgrade_skips_in_library_symlinked_template_dir(
    tmp_path: Path,
) -> None:
    import io
    import tarfile

    from wgsextract_cli.core.ref_library.bootstrap_scope import (
        BOOTSTRAP_REPLACE_FILES,
        BOOTSTRAP_REPLACE_PREFIXES,
    )
    from wgsextract_cli.core.ref_library.processing import extract_archive_keep_existing

    reflib = tmp_path / "reflib"
    user_dir = reflib / "my_custom_templates"
    user_dir.mkdir(parents=True)
    user_target = user_dir / "sample.csv"
    user_target.write_text("user-owned-content\n", encoding="utf-8")
    (reflib / "microarray").mkdir(parents=True)
    (reflib / "microarray" / "raw_file_templates").symlink_to(
        user_dir, target_is_directory=True
    )

    archive = tmp_path / "flat-bootstrap.tar.gz"
    payload = b"overwritten-by-archive\n"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(name="microarray/raw_file_templates/sample.csv")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))

    extract_archive_keep_existing(
        str(archive),
        str(reflib),
        replace_files=BOOTSTRAP_REPLACE_FILES,
        replace_prefixes=BOOTSTRAP_REPLACE_PREFIXES,
    )
    assert user_target.read_text(encoding="utf-8") == "user-owned-content\n"


def test_data_catalog_script_runs_from_sparse_helpers_dir(tmp_path: Path) -> None:
    """Release publish runs data_catalog.py from run-helpers/ without run-helpers/src/."""
    import os
    import shutil
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[1]
    helpers_scripts = tmp_path / "run-helpers" / "scripts"
    helpers_scripts.mkdir(parents=True)
    script_copy = helpers_scripts / "data_catalog.py"
    shutil.copy2(repo_root / "scripts" / "data_catalog.py", script_copy)

    out_catalog = tmp_path / "release-assets" / "data-catalog.json"
    out_ref = tmp_path / "release-assets" / "data-catalog-ref.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    proc = subprocess.run(
        [
            sys.executable,
            str(script_copy),
            "sync-release",
            "--tag",
            "v0.18.2",
            "--output",
            str(out_catalog),
            "--ref-output",
            str(out_ref),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert out_catalog.is_file()
    assert out_ref.is_file()

    validate_proc = subprocess.run(
        [sys.executable, str(script_copy), "validate", str(out_catalog)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validate_proc.returncode == 0, (
        f"stderr:\n{validate_proc.stderr}\nstdout:\n{validate_proc.stdout}"
    )


def test_release_workflow_publish_sets_up_pixi_for_data_catalog() -> None:
    """publish must set up Pixi before running data_catalog.py (#3131)."""
    import yaml

    repo_root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (repo_root / ".github" / "workflows" / "release.yml").read_text(
            encoding="utf-8"
        )
    )
    steps = workflow["jobs"]["publish"]["steps"]
    pixi_idx = next(
        (
            i
            for i, step in enumerate(steps)
            if isinstance(step.get("uses"), str) and "setup-pixi" in step["uses"]
        ),
        None,
    )
    catalog_idx = next(
        (i for i, step in enumerate(steps) if step.get("id") == "data_catalog"),
        None,
    )
    assert pixi_idx is not None, "publish job must invoke setup-pixi"
    assert catalog_idx is not None, "publish job must have data_catalog step"
    assert pixi_idx < catalog_idx, "setup-pixi must run before data_catalog"
    run_script = steps[catalog_idx]["run"]
    assert "pixi run" in run_script and "data_catalog.py" in run_script


def test_genome_id_uses_reference_fasta_library_catalog(tmp_path, monkeypatch):
    from wgsextract_cli.core.config import settings
    from wgsextract_cli.core.ref_library.catalog import genome_id_fasta

    library = tmp_path / "library"
    genomes = library / "genomes"
    genomes.mkdir(parents=True)
    fasta = genomes / "local.fa"
    fasta.touch()
    (library / data_catalog.CACHE_FILENAME).write_text(json.dumps(_sample_catalog()))
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: tmp_path / "app")
    monkeypatch.setitem(settings, "reference_fasta", str(fasta))
    monkeypatch.setitem(settings, "reference_library", "")
    data_catalog.clear_catalog_caches()
    resolved = genome_id_fasta("T2Tv99")
    assert resolved is not None
    assert resolved.library == str(library)
    assert resolved.fasta == genomes / "chm13v99.fa.gz"
