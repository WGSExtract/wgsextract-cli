"""Tests for prebuilt FASTA sidecar bundles, prebuilt dbSNP SQLite indexes, and build script (#3023)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import random
import re
import struct
import subprocess
import sys
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from scripts import build_prebuilt_indexes as builder
from tests.htslib_helpers import needs_htslib
from tests.http_server import serving
from wgsextract_cli.api._specs.data import DataGetParams
from wgsextract_cli.api._specs.ref import RefGetParams
from wgsextract_cli.core import data_catalog, dbsnp, paths, prebuilt_indexes
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.ref_library import processing as rp
from wgsextract_cli.core.ref_library import sidecars as ref_sidecars
from wgsextract_cli.core.ref_library.assets import (
    reference_dict_path,
    sequence_signature,
)
from wgsextract_cli.core.ref_library.catalog import get_genome_status
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.server.job_rerun_plan import public_download_plan
from wgsextract_cli.server.path_guard import PathGuard
from wgsextract_cli.server.preflight_downloads import estimate_downloads
from wgsextract_cli.server.reference_resources import resource_download_files

_SAMPLE_VCF = (
    "##fileformat=VCFv4.2\n"
    "##source=dbSNP\n"
    "##dbSNP_BUILD_ID=157\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t10177\trs367896724\tA\tAC\t.\t.\tCOMMON\n"
    "1\t13116\trs62635286;rs999999999\tT\tG\t.\t.\tCOMMON\n"
    "19\t44908684\trs429358\tT\tC\t.\t.\tCOMMON;OLDRS=rs777,rs123456\n"
    "X\t154032200\trs123456\tG\tA\t.\t.\tCOMMON\n"
)


def _make_bgzf_fasta(path: Path, *, large: bool = False) -> tuple[bytes, str]:
    """Write a real BGZF FASTA using bgzip and return ``(bytes, sn_ln_signature)``."""
    rng = random.Random(3023)
    if large:
        # Exceed 64 KiB uncompressed so BGZF produces multiple blocks and non-empty .gzi.
        seq_a = "".join(rng.choice("ACGT") for _ in range(90_000))
        seq_b = "".join(rng.choice("ACGT") for _ in range(40_000))
        lines = [">chrA"]
        lines.extend(seq_a[i : i + 60] for i in range(0, len(seq_a), 60))
        lines.append(">chrB")
        lines.extend(seq_b[i : i + 60] for i in range(0, len(seq_b), 60))
        raw = ("\n".join(lines) + "\n").encode("ascii")
        sig = sequence_signature({"chrA": len(seq_a), "chrB": len(seq_b)})
    else:
        seq_a = "ACGT" * 50
        seq_b = "TGCA" * 30
        raw = f">chrA\n{seq_a}\n>chrB\n{seq_b}\n".encode("ascii")
        sig = sequence_signature({"chrA": len(seq_a), "chrB": len(seq_b)})
    bgzip = get_tool_path("bgzip") or "bgzip"
    compressed = subprocess.run(
        [bgzip, "-c"], input=raw, capture_output=True, check=True
    ).stdout
    path.write_bytes(compressed)
    return compressed, sig


def _make_bgzf_vcf(
    tmp_dir: Path, content: str = _SAMPLE_VCF
) -> tuple[Path, bytes, bytes]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    raw = tmp_dir / "sample.vcf"
    raw.write_bytes(content.encode("utf-8"))
    gz = tmp_dir / "sample.vcf.gz"
    bgzip = get_tool_path("bgzip") or "bgzip"
    tabix = get_tool_path("tabix") or "tabix"
    with gz.open("wb") as out_fh:
        run_command([bgzip, "-c", str(raw)], stdout=out_fh)
    run_command([tabix, "-f", "-p", "vcf", str(gz)], capture_output=True)
    tbi = Path(f"{gz}.tbi")
    return gz, gz.read_bytes(), tbi.read_bytes()


def _set_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: dict[str, Any]
) -> Path:
    manifest = tmp_path / "prebuilt_indexes.json"
    manifest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(prebuilt_indexes, "MANIFEST", manifest)
    prebuilt_indexes.clear_cache()
    return manifest


# --- Catalog lookup & data-catalog.json (#3020) compatibility -----------------


def test_prebuilt_catalog_lookup_respects_source_pins_and_data_catalog_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta_sha = "a" * 64
    sidecar_sha = "b" * 64
    vcf_sha = "c" * 64
    sqlite_sha = "d" * 64
    _set_manifest(
        monkeypatch,
        tmp_path,
        {
            "schema_version": 1,
            "genome_sidecars": {
                fasta_sha: {
                    "final": "hs38.fa.gz",
                    "fasta_url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/hs38.fa.gz",
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-1/hs38.fa.gz.sidecars.tar.gz",
                    "sha256": sidecar_sha,
                    "size": 123_456,
                }
            },
            "dbsnp_sqlite": {
                "hg38": {
                    "release": "157",
                    "vcf_sha256": vcf_sha,
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-1/dbsnp_common_hg38.rsid.sqlite.zst",
                    "sha256": sqlite_sha,
                    "size": 250_000_000,
                    "format": "zst",
                }
            },
        },
    )

    # GitHub mirror resolves; -Alt mirror and unpinned genome do not.
    pin = prebuilt_indexes.lookup_genome_sidecars(
        source="GitHub", fasta_sha256=fasta_sha, final="hs38.fa.gz"
    )
    assert pin is not None
    assert pin.sha256 == sidecar_sha
    assert pin.size == 123_456
    assert (
        prebuilt_indexes.lookup_genome_sidecars(
            source="NIH-Alt", fasta_sha256=fasta_sha, final="hs38.fa.gz"
        )
        is None
    )
    assert (
        prebuilt_indexes.lookup_genome_sidecars(
            source="GitHub", fasta_sha256="", final="hs38.fa.gz"
        )
        is None
    )

    # dbSNP pin matches exact VCF SHA-256 and release; rejects mismatched VCF.
    db_pin = prebuilt_indexes.lookup_dbsnp_sqlite(
        "hg38", vcf_sha256=vcf_sha, release="157"
    )
    assert db_pin is not None
    assert db_pin.sha256 == sqlite_sha
    assert db_pin.format == "zst"
    assert (
        prebuilt_indexes.lookup_dbsnp_sqlite("hg38", vcf_sha256="e" * 64, release="157")
        is None
    )

    # Cached #3020 .data-catalog.json overrides when min_app_version is compatible
    # and is ignored when min_app_version is too high.
    reflib = tmp_path / "reflib"
    reflib.mkdir()
    remote_sidecar_sha = "1" * 64
    remote_sqlite_sha = "2" * 64
    (reflib / ".data-catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "genome-sidecars-hs38.fa.gz": {
                        "version": "1",
                        "min_app_version": "0.1.0",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-2/hs38.fa.gz.sidecars.tar.gz",
                        "sha256": remote_sidecar_sha,
                        "fasta_sha256": fasta_sha,
                        "size": 111_111,
                    },
                    "dbsnp-sqlite-hg38": {
                        "version": "157",
                        "min_app_version": "0.1.0",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-2/dbsnp_common_hg38.rsid.sqlite.zst",
                        "sha256": remote_sqlite_sha,
                        "vcf_sha256": vcf_sha,
                        "size": 240_000_000,
                    },
                    "dbsnp-sqlite-hg19": {
                        "version": "157",
                        "min_app_version": "99.0.0",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-2/dbsnp_common_hg19.rsid.sqlite.zst",
                        "sha256": "3" * 64,
                        "vcf_sha256": vcf_sha,
                    },
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )
    remote_pin = prebuilt_indexes.lookup_genome_sidecars(
        source="GitHub", fasta_sha256=fasta_sha, final="hs38.fa.gz", reflib_dir=reflib
    )
    assert remote_pin is not None and remote_pin.sha256 == remote_sidecar_sha
    remote_db = prebuilt_indexes.lookup_dbsnp_sqlite(
        "hg38", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
    )
    assert remote_db is not None and remote_db.sha256 == remote_sqlite_sha
    assert (
        prebuilt_indexes.lookup_dbsnp_sqlite(
            "hg19", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
        )
        is None
    )


# --- Prebuilt FASTA sidecars: download, verification, extraction & fallback ---


@needs_htslib
def test_ref_get_uses_prebuilt_sidecars_and_skips_local_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_fasta = tmp_path / "src" / "mini.fa.gz"
    src_fasta.parent.mkdir()
    fasta_bytes, sig = _make_bgzf_fasta(src_fasta, large=True)
    fasta_sha = hashlib.sha256(fasta_bytes).hexdigest()

    # Build a real reproducible sidecar bundle using scripts/build_prebuilt_indexes.py.
    out_dir = tmp_path / "built"
    record = builder.build_sidecars(
        "mini.fa.gz", out_dir, fasta=src_fasta, tag="reference-sidecars-test"
    )
    bundle_bytes = (out_dir / record["asset_name"]).read_bytes()
    bundle_sha = record["sha256"]

    with serving(data=None) as server:
        server.files["mini.fa.gz"] = fasta_bytes
        server.files[record["asset_name"]] = bundle_bytes
        fasta_url = server.url_for("mini.fa.gz")
        bundle_url = server.url_for(record["asset_name"])
        _set_manifest(
            monkeypatch,
            tmp_path,
            {
                "schema_version": 1,
                "genome_sidecars": {
                    fasta_sha: {
                        "final": "mini.fa.gz",
                        "fasta_url": fasta_url,
                        "url": bundle_url,
                        "sha256": bundle_sha,
                        "size": len(bundle_bytes),
                    }
                },
                "dbsnp_sqlite": {},
            },
        )

        # Ensure local samtools dict / faidx are NEVER spawned during install.
        monkeypatch.setattr(
            rp,
            "popen",
            lambda *_a, **_kw: pytest.fail(
                "local indexing should be skipped when prebuilt sidecars succeed"
            ),
        )

        lib = tmp_path / "reflib"
        genome_row = {
            "code": "mini",
            "source": "GitHub",
            "final": "mini.fa.gz",
            "url": fasta_url,
            "label": "Mini Test",
            "md5": sig,
            "sha256": fasta_sha,
            "sn_count": 2,
        }
        assert rp.download_and_process_genome(genome_row, str(lib)) is True

        installed = lib / "genomes" / "mini.fa.gz"
        assert (
            get_genome_status("mini.fa.gz", str(lib), require_gzi=True) == "installed"
        )
        assert Path(f"{installed}.fai").is_file()
        assert Path(f"{installed}.gzi").is_file()
        assert Path(reference_dict_path(installed)).is_file()
        # Confirm samtools faidx region queries work using the prebuilt .fai + .gzi.
        fetched = run_command(
            [
                get_tool_path("samtools") or "samtools",
                "faidx",
                str(installed),
                "chrB:1-20",
            ],
            capture_output=True,
        ).stdout
        assert fetched.startswith(">chrB:1-20\n")
        assert len(fetched.splitlines()[1]) == 20
        # No leftover sidecar staging directories in genomes directory.
        leftovers = [
            p.name
            for p in installed.parent.iterdir()
            if p.name.startswith(".wgse_sidecars")
        ]
        assert leftovers == []


@needs_htslib
@pytest.mark.parametrize(
    "failure_mode",
    [
        "missing_404",
        "sha256_mismatch",
        "corrupt_tar",
        "path_traversal",
        "symlink_entry",
        "missing_gzi_member",
        "dict_contig_mismatch",
        "corrupt_gzi_offset",
        "zero_gzi_on_multiblock",
    ],
)
def test_ref_get_falls_back_to_local_generation_on_bad_sidecar_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    src_fasta = tmp_path / "src" / "mini.fa.gz"
    src_fasta.parent.mkdir()
    fasta_bytes, sig = _make_bgzf_fasta(
        src_fasta,
        large=failure_mode not in {"missing_404", "sha256_mismatch", "corrupt_tar"},
    )
    fasta_sha = hashlib.sha256(fasta_bytes).hexdigest()

    out_dir = tmp_path / "built"
    record = builder.build_sidecars(
        "mini.fa.gz", out_dir, fasta=src_fasta, tag="reference-sidecars-test"
    )
    good_bundle = out_dir / record["asset_name"]

    def _repack(transform: Any) -> bytes:
        buf = io.BytesIO()
        with (
            tarfile.open(good_bundle, "r:gz") as src_tar,
            gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz_out,
            tarfile.open(fileobj=gz_out, mode="w") as dst_tar,
        ):
            transform(src_tar, dst_tar)
        return buf.getvalue()

    if failure_mode == "missing_404":
        served_bytes: bytes | None = None
        pinned_sha = record["sha256"]
    elif failure_mode == "sha256_mismatch":
        served_bytes = good_bundle.read_bytes()
        pinned_sha = "0" * 64
    elif failure_mode == "corrupt_tar":
        served_bytes = b"not a valid tar.gz archive"
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    elif failure_mode == "path_traversal":

        def _trav(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                raw = src_tar.extractfile(member)
                assert raw is not None
                data = raw.read()
                info = tarfile.TarInfo(
                    name="../evil.fai" if member.name.endswith(".fai") else member.name
                )
                info.size = len(data)
                dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_trav)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    elif failure_mode == "symlink_entry":

        def _sym(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                if member.name.endswith(".fai"):
                    info = tarfile.TarInfo(name=member.name)
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    dst_tar.addfile(info)
                else:
                    raw = src_tar.extractfile(member)
                    assert raw is not None
                    data = raw.read()
                    info = tarfile.TarInfo(name=member.name)
                    info.size = len(data)
                    dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_sym)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    elif failure_mode == "missing_gzi_member":

        def _drop_gzi(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                if member.name.endswith(".gzi"):
                    continue
                raw = src_tar.extractfile(member)
                assert raw is not None
                data = raw.read()
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_drop_gzi)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    elif failure_mode == "dict_contig_mismatch":

        def _bad_dict(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                raw = src_tar.extractfile(member)
                assert raw is not None
                data = raw.read()
                if member.name.endswith(".dict"):
                    data = data.replace(b"SN:chrB", b"SN:chrWRONG")
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_bad_dict)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    elif failure_mode == "corrupt_gzi_offset":

        def _bad_gzi(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                raw = src_tar.extractfile(member)
                assert raw is not None
                data = raw.read()
                if member.name.endswith(".gzi"):
                    # Point to offset 5 (not a BGZF block boundary).
                    data = struct.pack("<QQQ", 1, 5, 100)
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_bad_gzi)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()
    else:  # zero_gzi_on_multiblock

        def _zero_gzi(src_tar: tarfile.TarFile, dst_tar: tarfile.TarFile) -> None:
            for member in src_tar.getmembers():
                raw = src_tar.extractfile(member)
                assert raw is not None
                data = raw.read()
                if member.name.endswith(".gzi"):
                    data = struct.pack("<Q", 0)
                info = tarfile.TarInfo(name=member.name)
                info.size = len(data)
                dst_tar.addfile(info, io.BytesIO(data))

        served_bytes = _repack(_zero_gzi)
        pinned_sha = hashlib.sha256(served_bytes).hexdigest()

    with serving(data=None) as server:
        server.files["mini.fa.gz"] = fasta_bytes
        if served_bytes is not None:
            server.files["mini.fa.gz.sidecars.tar.gz"] = served_bytes
        fasta_url = server.url_for("mini.fa.gz")
        bundle_url = server.url_for("mini.fa.gz.sidecars.tar.gz")
        _set_manifest(
            monkeypatch,
            tmp_path,
            {
                "schema_version": 1,
                "genome_sidecars": {
                    fasta_sha: {
                        "final": "mini.fa.gz",
                        "fasta_url": fasta_url,
                        "url": bundle_url,
                        "sha256": pinned_sha,
                        "size": len(served_bytes) if served_bytes else 1234,
                    }
                },
                "dbsnp_sqlite": {},
            },
        )
        lib = tmp_path / "reflib"
        genome_row = {
            "code": "mini",
            "source": "GitHub",
            "final": "mini.fa.gz",
            "url": fasta_url,
            "label": "Mini Test",
            "md5": sig,
            "sha256": fasta_sha,
            "sn_count": 2,
        }
        assert rp.download_and_process_genome(genome_row, str(lib)) is True
        installed = lib / "genomes" / "mini.fa.gz"
        assert (
            get_genome_status("mini.fa.gz", str(lib), require_gzi=True) == "installed"
        )
        assert Path(f"{installed}.fai").is_file()
        assert Path(f"{installed}.gzi").is_file()
        assert Path(reference_dict_path(installed)).is_file()


@needs_htslib
def test_ref_get_alt_mirror_and_custom_fasta_skip_prebuilt_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src_fasta = tmp_path / "src" / "mini.fa.gz"
    src_fasta.parent.mkdir()
    fasta_bytes, sig = _make_bgzf_fasta(src_fasta, large=False)
    fasta_sha = hashlib.sha256(fasta_bytes).hexdigest()

    with serving(data=None) as server:
        server.files["mini.fa.gz"] = fasta_bytes
        fasta_url = server.url_for("mini.fa.gz")
        _set_manifest(
            monkeypatch,
            tmp_path,
            {
                "schema_version": 1,
                "genome_sidecars": {
                    fasta_sha: {
                        "final": "mini.fa.gz",
                        "fasta_url": fasta_url,
                        "url": server.url_for("should-not-fetch.tar.gz"),
                        "sha256": "a" * 64,
                        "size": 100,
                    }
                },
                "dbsnp_sqlite": {},
            },
        )
        lib = tmp_path / "reflib"
        alt_row = {
            "code": "mini",
            "source": "NIH-Alt",
            "final": "mini.fa.gz",
            "url": fasta_url,
            "label": "Mini Alt",
            "md5": sig,
            "sha256": "",
        }
        assert rp.download_and_process_genome(alt_row, str(lib)) is True
        assert all("should-not-fetch" not in str(req) for req in server.requests)
        assert (
            get_genome_status("mini.fa.gz", str(lib), require_gzi=True) == "installed"
        )

    # Custom/uncataloged FASTA processed directly also generates locally.
    custom = tmp_path / "custom.fa.gz"
    custom.write_bytes(fasta_bytes)
    assert rp.process_reference_file(str(custom)) is True
    assert Path(f"{custom}.fai").is_file()
    assert Path(f"{custom}.gzi").is_file()
    assert Path(reference_dict_path(custom)).is_file()


@needs_htslib
def test_prebuilt_sidecars_cancel_stops_without_local_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "mini.fa.gz"
    fasta_bytes, sig = _make_bgzf_fasta(fasta, large=False)
    fasta_sha = hashlib.sha256(fasta_bytes).hexdigest()
    cancel = threading.Event()
    pin = prebuilt_indexes.SidecarBundlePin(
        url="https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-1/mini.fa.gz.sidecars.tar.gz",
        sha256="a" * 64,
        fasta_sha256=fasta_sha,
    )

    def _cancel_download(*_args: object, **_kwargs: object) -> bool:
        cancel.set()
        return False

    monkeypatch.setattr(rp, "download_file", _cancel_download)
    monkeypatch.setattr(
        rp,
        "popen",
        lambda *_a, **_kw: pytest.fail("cancelled install must not fall back locally"),
    )
    assert (
        rp.process_reference_file(
            str(fasta),
            cancel_event=cancel,
            sidecar_pin=pin,
            expected_signature=sig,
        )
        is False
    )
    assert not Path(f"{fasta}.fai").exists()


# --- Prebuilt dbSNP SQLite: download, verification, decompression & fallback --


@needs_htslib
@pytest.mark.parametrize(
    ("build", "fmt"), [("hg38", "zst"), ("hg19", "gz"), ("t2t", "zst")]
)
def test_dbsnp_install_uses_prebuilt_sqlite_and_skips_local_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build: str,
    fmt: str,
) -> None:
    vcf_path, vcf_bytes, tbi_bytes = _make_bgzf_vcf(tmp_path / "src")
    vcf_sha = hashlib.sha256(vcf_bytes).hexdigest()
    tbi_sha = hashlib.sha256(tbi_bytes).hexdigest()

    built_dir = tmp_path / "built"
    record = builder.build_dbsnp_index(
        build, built_dir, vcf=vcf_path, fmt=fmt, allow_unpinned=True
    )
    archive_bytes = (built_dir / record["asset_name"]).read_bytes()

    with serving(data=None) as server:
        server.files[f"dbsnp_{build}.vcf.gz"] = vcf_bytes
        server.files[f"dbsnp_{build}.vcf.gz.tbi"] = tbi_bytes
        server.files[record["asset_name"]] = archive_bytes
        vcf_url = server.url_for(f"dbsnp_{build}.vcf.gz")
        sqlite_url = server.url_for(record["asset_name"])
        monkeypatch.setitem(dbsnp.DBSNP_SOURCES, build, (vcf_url, vcf_sha))
        monkeypatch.setitem(dbsnp.DBSNP_INDEX_SHA256, f"{vcf_url}.tbi", tbi_sha)
        monkeypatch.setitem(dbsnp.DBSNP_SIZES, vcf_url, len(vcf_bytes))
        _set_manifest(
            monkeypatch,
            tmp_path,
            {
                "schema_version": 1,
                "genome_sidecars": {},
                "dbsnp_sqlite": {
                    build: {
                        "release": "157",
                        "vcf_sha256": vcf_sha,
                        "url": sqlite_url,
                        "sha256": record["sha256"],
                        "size": len(archive_bytes),
                        "format": fmt,
                        "uncompressed_sha256": record["uncompressed_sha256"],
                        "uncompressed_size": record["uncompressed_size"],
                    }
                },
            },
        )
        # Local builder MUST NOT run when the prebuilt SQLite succeeds.
        monkeypatch.setattr(
            dbsnp,
            "build_rsid_sqlite",
            lambda *_a, **_kw: pytest.fail("local SQLite build should be skipped"),
        )

        reflib = tmp_path / "reflib"
        installed = dbsnp.install_dbsnp(reflib, (build,))
        sqlite_dest = dbsnp.dbsnp_sqlite_path(reflib, build)
        assert sqlite_dest in installed
        assert sqlite_dest.is_file()
        assert dbsnp.validate_rsid_sqlite(sqlite_dest, build)
        assert dbsnp.rsid_sqlite_release(sqlite_dest) == "157"
        assert dbsnp.lookup_rsid(sqlite_dest, "rs429358") == ("19", 44908684)
        assert dbsnp.lookup_rsid(sqlite_dest, "rs777") == ("19", 44908684)
        # No temp staging files left behind.
        assert not [
            p for p in sqlite_dest.parent.iterdir() if p.name.startswith(".dbsnp-")
        ]


@needs_htslib
@pytest.mark.parametrize(
    "failure_mode",
    [
        "missing_404",
        "sha256_mismatch",
        "corrupt_zst",
        "wrong_uncompressed_sha256",
        "wrong_build_sqlite",
    ],
)
def test_dbsnp_falls_back_to_local_build_on_corrupt_or_missing_prebuilt_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    vcf_path, vcf_bytes, tbi_bytes = _make_bgzf_vcf(tmp_path / "src")
    vcf_sha = hashlib.sha256(vcf_bytes).hexdigest()
    tbi_sha = hashlib.sha256(tbi_bytes).hexdigest()

    built_dir = tmp_path / "built"
    build_for_archive = "hg19" if failure_mode == "wrong_build_sqlite" else "hg38"
    record = builder.build_dbsnp_index(
        build_for_archive, built_dir, vcf=vcf_path, fmt="zst", allow_unpinned=True
    )
    good_bytes = (built_dir / record["asset_name"]).read_bytes()

    if failure_mode == "missing_404":
        served: bytes | None = None
        pin_sha = record["sha256"]
        uncomp_sha = record["uncompressed_sha256"]
    elif failure_mode == "sha256_mismatch":
        served = good_bytes
        pin_sha = "0" * 64
        uncomp_sha = record["uncompressed_sha256"]
    elif failure_mode == "corrupt_zst":
        served = good_bytes[:-8]  # truncated zstd frame
        pin_sha = hashlib.sha256(served).hexdigest()
        uncomp_sha = None
    elif failure_mode == "wrong_uncompressed_sha256":
        served = good_bytes
        pin_sha = record["sha256"]
        uncomp_sha = "f" * 64
    else:  # wrong_build_sqlite
        served = good_bytes
        pin_sha = record["sha256"]
        uncomp_sha = record["uncompressed_sha256"]

    with serving(data=None) as server:
        server.files["dbsnp_hg38.vcf.gz"] = vcf_bytes
        server.files["dbsnp_hg38.vcf.gz.tbi"] = tbi_bytes
        if served is not None:
            server.files["dbsnp_common_hg38.rsid.sqlite.zst"] = served
        vcf_url = server.url_for("dbsnp_hg38.vcf.gz")
        sqlite_url = server.url_for("dbsnp_common_hg38.rsid.sqlite.zst")
        monkeypatch.setitem(dbsnp.DBSNP_SOURCES, "hg38", (vcf_url, vcf_sha))
        monkeypatch.setitem(dbsnp.DBSNP_INDEX_SHA256, f"{vcf_url}.tbi", tbi_sha)
        monkeypatch.setitem(dbsnp.DBSNP_SIZES, vcf_url, len(vcf_bytes))
        entry: dict[str, Any] = {
            "release": "157",
            "vcf_sha256": vcf_sha,
            "url": sqlite_url,
            "sha256": pin_sha,
            "size": len(served) if served else 100,
            "format": "zst",
        }
        if uncomp_sha is not None:
            entry["uncompressed_sha256"] = uncomp_sha
        _set_manifest(
            monkeypatch,
            tmp_path,
            {
                "schema_version": 1,
                "genome_sidecars": {},
                "dbsnp_sqlite": {"hg38": entry},
            },
        )

        reflib = tmp_path / "reflib"
        dbsnp.install_dbsnp(reflib, ("hg38",))
        sqlite_dest = dbsnp.dbsnp_sqlite_path(reflib, "hg38")
        assert dbsnp.validate_rsid_sqlite(sqlite_dest, "hg38")
        assert dbsnp.lookup_rsid(sqlite_dest, "rs429358") == ("19", 44908684)


@needs_htslib
def test_dbsnp_offline_and_custom_vcf_fall_back_to_local_builder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vcf_path, vcf_bytes, tbi_bytes = _make_bgzf_vcf(tmp_path / "src")
    vcf_sha = hashlib.sha256(vcf_bytes).hexdigest()

    reflib = tmp_path / "reflib"
    dest_vcf = dbsnp.dbsnp_vcf_path(reflib, "hg38")
    dest_vcf.parent.mkdir(parents=True)
    dest_vcf.write_bytes(vcf_bytes)
    Path(f"{dest_vcf}.tbi").write_bytes(tbi_bytes)

    vcf_url = "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-1/dbsnp157_common_hg38.vcf.gz"
    monkeypatch.setitem(dbsnp.DBSNP_SOURCES, "hg38", (vcf_url, vcf_sha))
    monkeypatch.setitem(dbsnp.DBSNP_SIZES, vcf_url, len(vcf_bytes))
    _set_manifest(
        monkeypatch,
        tmp_path,
        {
            "schema_version": 1,
            "genome_sidecars": {},
            "dbsnp_sqlite": {
                "hg38": {
                    "release": "157",
                    "vcf_sha256": vcf_sha,
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-1/dbsnp_common_hg38.rsid.sqlite.zst",
                    "sha256": "a" * 64,
                    "size": 100,
                    "format": "zst",
                }
            },
        },
    )

    # 1. Offline mode: network is blocked, so it falls back cleanly to local builder.
    with network_options("off", False):
        dbsnp.install_dbsnp(reflib, ("hg38",))
    sqlite_dest = dbsnp.dbsnp_sqlite_path(reflib, "hg38")
    assert dbsnp.validate_rsid_sqlite(sqlite_dest, "hg38")
    assert dbsnp.lookup_rsid(sqlite_dest, "rs429358") == ("19", 44908684)

    # 2. Custom/unpinned VCF (bytes differ from pin.vcf_sha256): skips prebuilt download.
    sqlite_dest.unlink()
    custom_vcf_text = _SAMPLE_VCF.replace("rs429358", "rs555555")
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    _, custom_bytes, custom_tbi = _make_bgzf_vcf(custom_dir, custom_vcf_text)
    dest_vcf.write_bytes(custom_bytes)
    Path(f"{dest_vcf}.tbi").write_bytes(custom_tbi)
    monkeypatch.setitem(dbsnp.DBSNP_SIZES, vcf_url, len(custom_bytes))
    monkeypatch.setattr(
        dbsnp,
        "download_file",
        lambda *_a, **_kw: pytest.fail("custom VCF must not download prebuilt SQLite"),
    )
    dbsnp.install_dbsnp(reflib, ("hg38",))
    assert dbsnp.lookup_rsid(sqlite_dest, "rs555555") == ("19", 44908684)


# --- Offline download plan & preflight size disclosure ------------------------


def test_download_plan_discloses_pinned_sidecar_and_dbsnp_sqlite_sizes_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hs38_sha = "3006daf69d79db2ec6796937975015986f2114d1da145e5a838304945fe34d57"
    hg38_vcf_sha = dbsnp.DBSNP_SOURCES["hg38"][1]
    sidecar_size = 512_000
    sqlite_size = 260_000_000
    _set_manifest(
        monkeypatch,
        tmp_path,
        {
            "schema_version": 1,
            "genome_sidecars": {
                hs38_sha: {
                    "final": "hs38.fa.gz",
                    "fasta_url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/hs38.fa.gz",
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-1/hs38.fa.gz.sidecars.tar.gz",
                    "sha256": "a" * 64,
                    "size": sidecar_size,
                }
            },
            "dbsnp_sqlite": {
                "hg38": {
                    "release": dbsnp.DBSNP_RELEASE,
                    "vcf_sha256": hg38_vcf_sha,
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-common-1/dbsnp_common_hg38.rsid.sqlite.zst",
                    "sha256": "b" * 64,
                    "size": sqlite_size,
                    "format": "zst",
                }
            },
        },
    )

    guard = PathGuard([tmp_path])
    ref_params = RefGetParams(genome="hs38", ref=tmp_path)
    ref_plan = public_download_plan(ref_params, guard)
    expected_ref = 791_434_568 + sidecar_size
    assert ref_plan["download_bytes"] == expected_ref
    assert estimate_downloads(ref_params, guard, set(), installer=True) == expected_ref

    db_params = DataGetParams(dataset="dbsnp", build="hg38", ref=tmp_path)
    db_files = resource_download_files(db_params)
    assert len(db_files) == 3
    db_plan = public_download_plan(db_params, guard)
    expected_db = (
        dbsnp.DBSNP_SIZES[dbsnp.DBSNP_SOURCES["hg38"][0]]
        + dbsnp.DBSNP_SIZES[f"{dbsnp.DBSNP_SOURCES['hg38'][0]}.tbi"]
        + sqlite_size
    )
    assert db_plan["download_bytes"] == expected_db


# --- Reproducible build/publish script tests ----------------------------------


def test_overlapping_sidecar_writers_report_their_own_bundle(tmp_path: Path) -> None:
    output = tmp_path / "reference.sidecars.tar.gz"
    barrier = threading.Barrier(2)

    class ConcurrentMember(Path):
        def read_bytes(self) -> bytes:
            barrier.wait(timeout=10)
            return super().read_bytes()

    sources = [tmp_path / "first", tmp_path / "second"]
    for source in sources:
        source.write_bytes(source.name.encode())
    expected = [
        builder.pack_reproducible_sidecars_tar_gz(
            [("ref.fai", source)], source.with_suffix(".tar.gz")
        )
        for source in sources
    ]

    def pack(source: Path) -> str:
        return builder.pack_reproducible_sidecars_tar_gz(
            [("ref.fai", ConcurrentMember(source))], output
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(pack, sources)) == expected
    assert hashlib.sha256(output.read_bytes()).hexdigest() in expected


class WindowsAccessDenied(PermissionError):
    winerror = 5


def test_pack_sidecars_retries_windows_publication_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "ref.fai"
    source.write_bytes(b"new index")
    output = tmp_path / "reference.sidecars.tar.gz"
    replace = Path.replace
    attempts: list[Path] = []

    def deny_first_publish(path: Path, target: Path) -> Path:
        attempts.append(path)
        if len(attempts) == 1:
            raise WindowsAccessDenied(13, "Access is denied")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        patch.setattr(paths.time, "sleep", lambda seconds: None)
        patch.setattr(Path, "replace", deny_first_publish)
        digest = builder.pack_reproducible_sidecars_tar_gz(
            [("ref.fai", source)], output
        )

    first, second = attempts
    assert first == second
    assert not first.exists()
    assert digest == hashlib.sha256(output.read_bytes()).hexdigest()
    with tarfile.open(output, "r:gz") as archive:
        assert archive.getnames() == ["ref.fai"]
        member = archive.extractfile("ref.fai")
        assert member is not None
        with member:
            assert member.read() == b"new index"


def test_pack_sidecars_preserves_previous_bundle_on_permanent_windows_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "ref.fai"
    source.write_bytes(b"previous index")
    output = tmp_path / "reference.sidecars.tar.gz"
    builder.pack_reproducible_sidecars_tar_gz([("ref.fai", source)], output)
    previous_bytes = output.read_bytes()
    source.write_bytes(b"new index")
    attempts: list[Path] = []

    def deny_publish(path: Path, target: Path) -> Path:
        attempts.append(path)
        raise WindowsAccessDenied(13, "Access is denied")

    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        patch.setattr(paths.time, "sleep", lambda seconds: None)
        patch.setattr(Path, "replace", deny_publish)
        with pytest.raises(WindowsAccessDenied, match="Access is denied"):
            builder.pack_reproducible_sidecars_tar_gz([("ref.fai", source)], output)

    assert len(attempts) == paths.WINDOWS_FILE_IN_USE_ATTEMPTS
    assert len(set(attempts)) == 1
    assert not attempts[0].exists()
    assert output.read_bytes() == previous_bytes


@needs_htslib
def test_build_script_is_reproducible_updates_catalog_and_supports_dry_run_publish(
    tmp_path: Path,
) -> None:
    # 1. plan-sidecars deduplicates shared SHA-256 (HPPv1/HPPv11) and filters --skip-uploaded.
    all_plan = builder.plan_sidecars()
    assert len(all_plan) >= 20
    assert len({row["sha256"] for row in all_plan}) == len(all_plan)
    subset = builder.plan_sidecars(
        only=["hs38.fa.gz", "hs37d5.fa.gz"], uploaded={"hs38.fa.gz.sidecars.tar.gz"}
    )
    assert [row["final"] for row in subset] == ["hs37d5.fa.gz"]

    # 2. Reproducible sidecar bundle: two builds yield identical bytes and SHA-256.
    src_fasta = tmp_path / "src" / "mini.fa.gz"
    src_fasta.parent.mkdir()
    _make_bgzf_fasta(src_fasta, large=True)
    rec1 = builder.build_sidecars(
        "mini.fa.gz", tmp_path / "run1", fasta=src_fasta, tag="reference-sidecars-1"
    )
    rec2 = builder.build_sidecars(
        "mini.fa.gz", tmp_path / "run2", fasta=src_fasta, tag="reference-sidecars-1"
    )
    assert rec1["sha256"] == rec2["sha256"]
    assert (tmp_path / "run1" / rec1["asset_name"]).read_bytes() == (
        tmp_path / "run2" / rec2["asset_name"]
    ).read_bytes()

    # 3. Reproducible dbSNP SQLite build (.zst): two builds yield identical bytes and SHA-256.
    vcf_path, _, _ = _make_bgzf_vcf(tmp_path / "vcf")
    db1 = builder.build_dbsnp_index(
        "hg38", tmp_path / "run1", vcf=vcf_path, fmt="zst", allow_unpinned=True
    )
    db2 = builder.build_dbsnp_index(
        "hg38", tmp_path / "run2", vcf=vcf_path, fmt="zst", allow_unpinned=True
    )
    assert db1["sha256"] == db2["sha256"]
    assert db1["uncompressed_sha256"] == db2["uncompressed_sha256"]
    assert (tmp_path / "run1" / db1["asset_name"]).read_bytes() == (
        tmp_path / "run2" / db2["asset_name"]
    ).read_bytes()

    # 4. update-catalog writes prebuilt_indexes.json and #3020 data-catalog fragment.
    manifest = tmp_path / "prebuilt_indexes.json"
    fragment = tmp_path / "data-catalog-fragment.json"
    updated = builder.update_catalog(
        [rec1, db1],
        manifest_path=manifest,
        data_catalog_fragment=fragment,
        min_app_version="0.17.2",
    )
    assert rec1["fasta_sha256"] in updated["genome_sidecars"]
    assert "hg38" in updated["dbsnp_sqlite"]
    frag_data = json.loads(fragment.read_text(encoding="utf-8"))
    assert "dbsnp-sqlite-hg38" in frag_data["data_packs"]
    assert "genome-sidecars-mini.fa.gz" in frag_data["data_packs"]

    # 5. notes & dry-run publish validate artifacts against records.
    notes = builder.format_notes([rec1, db1])
    assert rec1["sha256"] in notes
    assert db1["sha256"] in notes
    actions = builder.publish(
        "prebuilt-test-1",
        [
            tmp_path / "run1" / f"{rec1['asset_name']}.json",
            tmp_path / "run1" / f"{db1['asset_name']}.json",
        ],
        create_release=True,
        dry_run=True,
    )
    assert any("gh release create prebuilt-test-1" in a for a in actions)
    assert any("SHA256SUMS" in a for a in actions)

    # Tampering with a staged artifact causes publish to abort before uploading.
    (tmp_path / "run1" / rec1["asset_name"]).write_bytes(b"corrupted")
    with pytest.raises(SystemExit, match="SHA-256 mismatch"):
        builder.publish(
            "prebuilt-test-1",
            [tmp_path / "run1" / f"{rec1['asset_name']}.json"],
            dry_run=True,
        )


def test_extract_sidecar_bundle_rejects_duplicate_and_extra_entries(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "bad.tar.gz"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("a.fai", "a.gzi", "a.dict", "extra.txt"):
            info = tarfile.TarInfo(name=name)
            data = b"x"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with pytest.raises(WGSExtractError, match="Unexpected file"):
        ref_sidecars.extract_sidecar_bundle(archive, out_dir)


def test_bundled_prebuilt_catalog_covers_all_github_genomes_and_dbsnp_builds() -> None:
    """Every GitHub-hosted BGZF genome in seed_genomes.csv and every dbSNP build
    is pinned with a valid HTTPS URL, SHA-256, and byte size in prebuilt_indexes.json."""
    prebuilt_indexes.clear_cache()
    github_plan = builder.plan_sidecars()
    assert len(github_plan) == 30
    for item in github_plan:
        pin = prebuilt_indexes.lookup_genome_sidecars(
            source="GitHub",
            fasta_sha256=item["sha256"],
            final=item["final"],
            fasta_url=item["url"],
        )
        assert pin is not None, f"Missing sidecar pin for {item['final']}"
        assert pin.url.startswith(
            "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
        )
        assert pin.size is not None and pin.size > 0

    for build in dbsnp.DBSNP_BUILDS:
        db_pin = dbsnp.dbsnp_sqlite_pin(build)
        assert db_pin is not None, f"Missing dbSNP SQLite pin for {build}"
        assert db_pin.release == dbsnp.DBSNP_RELEASE
        assert db_pin.vcf_sha256 == dbsnp.DBSNP_SOURCES[build][1]
        assert db_pin.format == "zst"
        assert db_pin.size is not None and db_pin.size > 0
        assert db_pin.uncompressed_sha256 is not None
        assert (
            db_pin.uncompressed_size is not None
            and db_pin.uncompressed_size > db_pin.size
        )


@needs_htslib
def test_ref_get_skips_prebuilt_sidecars_for_already_installed_unchecked_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An already-installed reference (e.g. from an -Alt mirror) is not verified
    against the GitHub FASTA SHA-256, so prebuilt sidecars must not overwrite its indexes."""
    src_fasta = tmp_path / "src" / "mini.fa.gz"
    src_fasta.parent.mkdir()
    fasta_bytes, sig = _make_bgzf_fasta(src_fasta, large=False)
    github_sha = "f" * 64  # Different from the already-installed FASTA bytes.

    lib = tmp_path / "reflib"
    genomes_dir = lib / "genomes"
    genomes_dir.mkdir(parents=True)
    installed = genomes_dir / "mini.fa.gz"
    installed.write_bytes(fasta_bytes)
    assert rp.process_reference_file(str(installed)) is True
    assert get_genome_status("mini.fa.gz", str(lib), require_gzi=True) == "installed"

    _set_manifest(
        monkeypatch,
        tmp_path,
        {
            "schema_version": 1,
            "genome_sidecars": {
                github_sha: {
                    "final": "mini.fa.gz",
                    "fasta_url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/mini.fa.gz",
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-1/mini.fa.gz.sidecars.tar.gz",
                    "sha256": "a" * 64,
                    "size": 1234,
                }
            },
            "dbsnp_sqlite": {},
        },
    )
    monkeypatch.setattr(
        rp,
        "install_prebuilt_sidecars",
        lambda *_a, **_kw: pytest.fail(
            "prebuilt sidecars must not run on unchecked already-installed FASTA"
        ),
    )
    genome_row = {
        "code": "mini",
        "source": "GitHub",
        "final": "mini.fa.gz",
        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/mini.fa.gz",
        "label": "Mini GitHub",
        "md5": sig,
        "sha256": github_sha,
    }
    assert rp.download_and_process_genome(genome_row, str(lib), restart=False) is True


def test_prebuilt_catalog_ignores_malformed_urls_and_cloud_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli.core import online_only

    fasta_sha = "a" * 64
    bundled_sidecar_sha = "b" * 64
    vcf_sha = "c" * 64
    bundled_sqlite_sha = "d" * 64
    _set_manifest(
        monkeypatch,
        tmp_path,
        {
            "schema_version": 1,
            "genome_sidecars": {
                fasta_sha: {
                    "final": "hs38.fa.gz",
                    "fasta_url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/hs38.fa.gz",
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-1/hs38.fa.gz.sidecars.tar.gz",
                    "sha256": bundled_sidecar_sha,
                    "size": 300_000,
                }
            },
            "dbsnp_sqlite": {
                "hg38": {
                    "release": "157",
                    "vcf_sha256": vcf_sha,
                    "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-sqlite-1/dbsnp_common_hg38.rsid.sqlite.zst",
                    "sha256": bundled_sqlite_sha,
                    "size": 300_000_000,
                    "format": "zst",
                }
            },
        },
    )

    reflib = tmp_path / "reflib"
    reflib.mkdir()
    catalog_file = reflib / ".data-catalog.json"
    # Malformed URL authorities (which make urlsplit() raise ValueError) must be ignored.
    catalog_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "dbsnp-sqlite-hg38": {
                        "version": "157",
                        "min_app_version": "0.1.0",
                        "url": "https://[broken",
                        "sha256": "1" * 64,
                        "vcf_sha256": vcf_sha,
                    }
                },
                "genomes": [
                    {
                        "code": "hs38",
                        "source": "GitHub",
                        "final": "hs38.fa.gz",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/v0.1.0/hs38.fa.gz",
                        "sha256": fasta_sha,
                        "min_app_version": "0.1.0",
                        "sidecars": {
                            "url": "https://[broken",
                            "sha256": "2" * 64,
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sidecar_pin = prebuilt_indexes.lookup_genome_sidecars(
        source="GitHub",
        fasta_sha256=fasta_sha,
        final="hs38.fa.gz",
        genome_data={"sidecars": {"url": "https://[broken", "sha256": "2" * 64}},
        reflib_dir=reflib,
    )
    assert sidecar_pin is not None and sidecar_pin.sha256 == bundled_sidecar_sha
    db_pin = prebuilt_indexes.lookup_dbsnp_sqlite(
        "hg38", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
    )
    assert db_pin is not None and db_pin.sha256 == bundled_sqlite_sha

    # Cloud-placeholder .data-catalog.json must not be read/hydrated during offline lookup.
    data_catalog.clear_catalog_caches()
    catalog_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "dbsnp-sqlite-hg38": {
                        "version": "157",
                        "min_app_version": "0.1.0",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-sqlite-9/dbsnp_common_hg38.rsid.sqlite.zst",
                        "sha256": "9" * 64,
                        "vcf_sha256": vcf_sha,
                    }
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        online_only, "is_cloud_offline_path", lambda path: Path(path) == catalog_file
    )
    fallback_db = prebuilt_indexes.lookup_dbsnp_sqlite(
        "hg38", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
    )
    assert fallback_db is not None and fallback_db.sha256 == bundled_sqlite_sha


def test_public_download_plan_returns_none_when_sidecar_size_is_unknown(
    tmp_path: Path,
) -> None:
    hs38_sha = "3006daf69d79db2ec6796937975015986f2114d1da145e5a838304945fe34d57"
    data_catalog.clear_catalog_caches()
    (tmp_path / ".data-catalog.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "genome-sidecars-hs38.fa.gz": {
                        "version": "1",
                        "min_app_version": "0.1.0",
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-99/hs38.fa.gz.sidecars.tar.gz",
                        "sha256": "e" * 64,
                        "fasta_sha256": hs38_sha,
                    }
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )
    guard = PathGuard([tmp_path])
    params = RefGetParams(genome="hs38", ref=tmp_path)
    plan = public_download_plan(params, guard)
    assert plan["download_bytes"] is None
    assert estimate_downloads(params, guard, set(), installer=True) is None


def test_publish_preserves_existing_release_asset_checksums_in_sha256sums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asset = tmp_path / "new.fa.gz.sidecars.tar.gz"
    asset.write_bytes(b"new-bundle-bytes")
    new_sha = hashlib.sha256(b"new-bundle-bytes").hexdigest()
    old_sha = "1" * 64
    rec = tmp_path / "new.fa.gz.sidecars.tar.gz.json"
    rec.write_text(
        json.dumps(
            {
                "kind": "genome_sidecars",
                "final": "new.fa.gz",
                "fasta_sha256": "2" * 64,
                "asset_name": asset.name,
                "sha256": new_sha,
                "size": asset.stat().st_size,
            }
        ),
        encoding="utf-8",
    )

    uploaded_sums: list[str] = []

    def fake_run(*_args: object, **_kwargs: object) -> Any:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

    def fake_gh(*args: str) -> str:
        if args[:2] == ("release", "view"):
            return json.dumps(
                {
                    "assets": [
                        {
                            "name": "earlier.fa.gz.sidecars.tar.gz",
                            "digest": f"sha256:{old_sha}",
                        },
                        {"name": asset.name, "digest": f"sha256:{new_sha}"},
                        {"name": "SHA256SUMS", "digest": f"sha256:{'0' * 64}"},
                    ]
                }
            )
        if args[:2] == ("release", "upload") and Path(args[3]).name == "SHA256SUMS":
            uploaded_sums.append(Path(args[3]).read_text(encoding="utf-8"))
        return ""

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(builder, "_gh", fake_gh)

    actions = builder.publish("reference-sidecars-1", [rec], clobber=True)
    assert "uploaded SHA256SUMS" in actions
    assert len(uploaded_sums) == 1
    assert uploaded_sums[0] == (
        f"{old_sha}  earlier.fa.gz.sidecars.tar.gz\n{new_sha}  {asset.name}\n"
    )


@needs_htslib
def test_validate_sidecars_rejects_gzi_with_wrong_uncompressed_offset(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fasta = tmp_path / "multi.fa.gz"
    _make_bgzf_fasta(fasta, large=True)
    samtools = get_tool_path("samtools") or "samtools"
    run_command([samtools, "faidx", str(fasta)], capture_output=True)
    dict_path = Path(reference_dict_path(fasta))
    run_command(
        [samtools, "dict", "-o", str(dict_path), str(fasta)], capture_output=True
    )
    fai_path = Path(f"{fasta}.fai")
    gzi_path = Path(f"{fasta}.gzi")

    # Valid sidecars pass.
    ref_sidecars.validate_sidecars_for_fasta(
        fasta, fai_path=fai_path, gzi_path=gzi_path, dict_path=dict_path
    )

    # Keep exact BGZF compressed block boundaries and strictly increasing
    # uncompressed offsets, but shift an uncompressed offset by +1 byte.
    raw_gzi = bytearray(gzi_path.read_bytes())
    num_entries = struct.unpack_from("<Q", raw_gzi, 0)[0]
    assert num_entries >= 2
    comp0, uncomp0 = struct.unpack_from("<QQ", raw_gzi, 8)
    comp1, uncomp1 = struct.unpack_from("<QQ", raw_gzi, 24)
    assert uncomp0 + 1 < uncomp1
    struct.pack_into("<QQ", raw_gzi, 8, comp0, uncomp0 + 1)
    tampered_gzi = tmp_path / "tampered.fa.gz.gzi"
    tampered_gzi.write_bytes(bytes(raw_gzi))

    with pytest.raises(WGSExtractError, match="mismatch"):
        ref_sidecars.validate_sidecars_for_fasta(
            fasta, fai_path=fai_path, gzi_path=tampered_gzi, dict_path=dict_path
        )

    # Also ensure bundle install rejects a tampered .gzi without publishing sidecars.
    tampered_bundle = tmp_path / "tampered.sidecars.tar.gz"
    with tarfile.open(tampered_bundle, "w:gz") as tf:
        tf.add(fai_path, arcname=fai_path.name)
        tf.add(tampered_gzi, arcname=gzi_path.name)
        tf.add(dict_path, arcname=dict_path.name)
    bundle_bytes = tampered_bundle.read_bytes()
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    target_fasta = install_dir / fasta.name
    target_fasta.write_bytes(fasta.read_bytes())
    fasta_sha = hashlib.sha256(target_fasta.read_bytes()).hexdigest()

    with serving(files={tampered_bundle.name: bundle_bytes}) as server:
        pin = prebuilt_indexes.SidecarBundlePin(
            url=server.url_for(tampered_bundle.name),
            sha256=bundle_sha,
            fasta_sha256=fasta_sha,
            final=target_fasta.name,
            size=len(bundle_bytes),
        )
        with network_options("full", allow_large=True):
            assert not ref_sidecars.install_prebuilt_sidecars(
                str(target_fasta), pin, downloader=rp.download_file
            )

    assert re.search(r"\.gzi entry 0 mismatch", caplog.text), caplog.text
    assert not Path(f"{target_fasta}.fai").exists()
    assert not Path(f"{target_fasta}.gzi").exists()
    assert not Path(reference_dict_path(target_fasta)).exists()


def test_build_prebuilt_indexes_data_catalog_fragment_validates_with_data_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta_sha = "1" * 64
    sidecar_sha = "2" * 64
    vcf_sha = "3" * 64
    sqlite_sha = "4" * 64
    sqlite_raw_sha = "5" * 64

    sidecar_rec: dict[str, Any] = {
        "kind": "genome_sidecars",
        "final": "hs38.fa.gz",
        "fasta_url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/ref/hs38.fa.gz",
        "fasta_sha256": fasta_sha,
        "asset_name": "hs38.fa.gz.sidecars.tar.gz",
        "sha256": sidecar_sha,
        "size": 123456,
        "tag": "reference-sidecars-1",
    }
    dbsnp_rec: dict[str, Any] = {
        "kind": "dbsnp_sqlite",
        "build": "hg38",
        "release": "157",
        "vcf_sha256": vcf_sha,
        "asset_name": "dbsnp_157_hg38.rsid.sqlite.zst",
        "sha256": sqlite_sha,
        "size": 987654,
        "format": "zst",
        "uncompressed_sha256": sqlite_raw_sha,
        "uncompressed_size": 2345678,
        "tag": "dbsnp-157-sqlite-1",
    }

    manifest_out = tmp_path / "prebuilt_indexes.json"
    fragment_out = tmp_path / "data-catalog-fragment.json"
    builder.update_catalog(
        [sidecar_rec, dbsnp_rec],
        manifest_path=manifest_out,
        data_catalog_fragment=fragment_out,
        min_app_version="0.17.0",
    )
    fragment = json.loads(fragment_out.read_text(encoding="utf-8"))

    catalog_doc = {
        "schema_version": 1,
        "catalog_version": "2026.12.25",
        "generated_at": "2026-12-25T00:00:00Z",
        "data_packs": fragment["data_packs"],
        "genomes": [],
    }
    schema_path = (
        Path(__file__).resolve().parents[1]
        / "src/wgsextract_cli/assets/schemas/wgsextract.data-catalog.1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.validate(instance=catalog_doc, schema=schema)
    validated = data_catalog.validate_catalog_document(catalog_doc)

    sidecar_pack = validated["data_packs"]["genome-sidecars-hs38.fa.gz"]
    assert sidecar_pack["fasta_sha256"] == fasta_sha
    dbsnp_pack = validated["data_packs"]["dbsnp-sqlite-hg38"]
    assert dbsnp_pack["vcf_sha256"] == vcf_sha
    assert dbsnp_pack["format"] == "zst"
    assert dbsnp_pack["uncompressed_sha256"] == sqlite_raw_sha
    assert dbsnp_pack["uncompressed_size"] == 2345678

    # End-to-end: writing the validated catalog into .data-catalog.json resolves both pins.
    _set_manifest(
        monkeypatch,
        tmp_path,
        {"schema_version": 1, "genome_sidecars": {}, "dbsnp_sqlite": {}},
    )
    reflib = tmp_path / "reflib"
    reflib.mkdir()
    (reflib / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(validated), encoding="utf-8"
    )
    sc_pin = prebuilt_indexes.lookup_genome_sidecars(
        source="GitHub",
        fasta_sha256=fasta_sha,
        final="hs38.fa.gz",
        reflib_dir=reflib,
    )
    assert sc_pin is not None
    assert sc_pin.sha256 == sidecar_sha
    db_pin = prebuilt_indexes.lookup_dbsnp_sqlite(
        "hg38", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
    )
    assert db_pin is not None
    assert db_pin.sha256 == sqlite_sha
    assert db_pin.uncompressed_sha256 == sqlite_raw_sha
    assert db_pin.uncompressed_size == 2345678

    # Invalid prebuilt pack fields are rejected by validate_catalog_document().
    bad_fmt = json.loads(json.dumps(catalog_doc))
    bad_fmt["data_packs"]["dbsnp-sqlite-hg38"]["format"] = "bz2"
    with pytest.raises(ValueError, match="format"):
        data_catalog.validate_catalog_document(bad_fmt)
    bad_size = json.loads(json.dumps(catalog_doc))
    bad_size["data_packs"]["dbsnp-sqlite-hg38"]["uncompressed_size"] = 0
    with pytest.raises(ValueError, match="uncompressed_size"):
        data_catalog.validate_catalog_document(bad_size)
    bad_sha = json.loads(json.dumps(catalog_doc))
    bad_sha["data_packs"]["genome-sidecars-hs38.fa.gz"]["fasta_sha256"] = "not-hex"
    with pytest.raises(ValueError, match="fasta_sha256"):
        data_catalog.validate_catalog_document(bad_sha)


@needs_htslib
def test_validate_sidecars_rejects_fai_with_shifted_offset_or_bad_geometry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fasta = tmp_path / "geom.fa.gz"
    _make_bgzf_fasta(fasta, large=True)
    samtools = get_tool_path("samtools") or "samtools"
    run_command([samtools, "faidx", str(fasta)], capture_output=True)
    dict_path = Path(reference_dict_path(fasta))
    run_command(
        [samtools, "dict", "-o", str(dict_path), str(fasta)], capture_output=True
    )
    fai_path = Path(f"{fasta}.fai")
    gzi_path = Path(f"{fasta}.gzi")
    orig_lines = fai_path.read_text(encoding="utf-8").splitlines()
    assert len(orig_lines) == 2

    # 1. Shifted sequence offset (+1 byte) with identical contig names/lengths.
    parts0 = orig_lines[0].split("\t")
    shifted_parts0 = [
        parts0[0],
        parts0[1],
        str(int(parts0[2]) + 1),
        parts0[3],
        parts0[4],
    ]
    shifted_fai = tmp_path / "shifted.fa.gz.fai"
    shifted_fai.write_text(
        "\n".join(["\t".join(shifted_parts0), orig_lines[1]]) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="FASTA header|offset"):
        ref_sidecars.validate_sidecars_for_fasta(
            fasta, fai_path=shifted_fai, gzi_path=gzi_path, dict_path=dict_path
        )

    # 2. Wrong linebases/linewidth (59/60 instead of 60/61).
    bad_geom_parts0 = [
        parts0[0],
        parts0[1],
        parts0[2],
        str(int(parts0[3]) - 1),
        str(int(parts0[4]) - 1),
    ]
    bad_geom_fai = tmp_path / "bad_geom.fa.gz.fai"
    bad_geom_fai.write_text(
        "\n".join(["\t".join(bad_geom_parts0), orig_lines[1]]) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="linewidth|linebases|geometry"):
        ref_sidecars.validate_sidecars_for_fasta(
            fasta, fai_path=bad_geom_fai, gzi_path=gzi_path, dict_path=dict_path
        )

    # 3. Prebuilt bundle install rejects shifted .fai and publishes nothing.
    shifted_bundle = tmp_path / "shifted.sidecars.tar.gz"
    with tarfile.open(shifted_bundle, "w:gz") as tf:
        tf.add(shifted_fai, arcname=fai_path.name)
        tf.add(gzi_path, arcname=gzi_path.name)
        tf.add(dict_path, arcname=dict_path.name)
    bundle_bytes = shifted_bundle.read_bytes()
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    target_fasta = install_dir / fasta.name
    target_fasta.write_bytes(fasta.read_bytes())
    fasta_sha = hashlib.sha256(target_fasta.read_bytes()).hexdigest()

    with serving(files={shifted_bundle.name: bundle_bytes}) as server:
        pin = prebuilt_indexes.SidecarBundlePin(
            url=server.url_for(shifted_bundle.name),
            sha256=bundle_sha,
            fasta_sha256=fasta_sha,
            final=target_fasta.name,
            size=len(bundle_bytes),
        )
        with network_options("full", allow_large=True):
            assert not ref_sidecars.install_prebuilt_sidecars(
                str(target_fasta), pin, downloader=rp.download_file
            )

    assert re.search(r"FASTA header", caplog.text), caplog.text
    assert not Path(f"{target_fasta}.fai").exists()
    assert not Path(f"{target_fasta}.gzi").exists()
    assert not Path(reference_dict_path(target_fasta)).exists()


def test_prebuilt_lookup_uses_state_catalog_fallback_and_zero_padded_app_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wgsextract_cli import __version__

    fasta_sha = "a" * 64
    state_sidecar_sha = "b" * 64
    lib_sidecar_sha = "c" * 64
    vcf_sha = "d" * 64
    state_sqlite_sha = "e" * 64
    _set_manifest(
        monkeypatch,
        tmp_path,
        {"schema_version": 1, "genome_sidecars": {}, "dbsnp_sqlite": {}},
    )
    data_catalog.clear_catalog_caches()

    app_data = tmp_path / "app_data"
    state_file = app_data / "state" / data_catalog.STATE_CACHE_FILENAME
    state_file.parent.mkdir(parents=True)
    monkeypatch.setattr(data_catalog, "app_data_root", lambda: app_data)

    # Zero-padded version (e.g. "0.17.2.0" for current "0.17.2") must be accepted.
    padded_min = f"{__version__.split('-')[0].split('+')[0]}.0"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "genome-sidecars-hs38.fa.gz": {
                        "version": "1",
                        "min_app_version": padded_min,
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-state/hs38.fa.gz.sidecars.tar.gz",
                        "sha256": state_sidecar_sha,
                        "fasta_sha256": fasta_sha,
                        "size": 222_222,
                    },
                    "dbsnp-sqlite-hg38": {
                        "version": "157",
                        "min_app_version": padded_min,
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/dbsnp-157-state/dbsnp_common_hg38.rsid.sqlite.zst",
                        "sha256": state_sqlite_sha,
                        "vcf_sha256": vcf_sha,
                        "size": 333_333,
                    },
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )

    # Both reflib_dir=None and a library lacking .data-catalog.json fall back to app state.
    empty_lib = tmp_path / "empty_lib"
    empty_lib.mkdir()
    for reflib in (None, empty_lib):
        sc_pin = prebuilt_indexes.lookup_genome_sidecars(
            source="GitHub",
            fasta_sha256=fasta_sha,
            final="hs38.fa.gz",
            reflib_dir=reflib,
        )
        assert sc_pin is not None and sc_pin.sha256 == state_sidecar_sha
        db_pin = prebuilt_indexes.lookup_dbsnp_sqlite(
            "hg38", vcf_sha256=vcf_sha, release="157", reflib_dir=reflib
        )
        assert db_pin is not None and db_pin.sha256 == state_sqlite_sha

    # Library .data-catalog.json takes precedence over app-state catalog when present.
    (empty_lib / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "genome-sidecars-hs38.fa.gz": {
                        "version": "1",
                        "min_app_version": padded_min,
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-lib/hs38.fa.gz.sidecars.tar.gz",
                        "sha256": lib_sidecar_sha,
                        "fasta_sha256": fasta_sha,
                        "size": 444_444,
                    }
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )
    lib_pin = prebuilt_indexes.lookup_genome_sidecars(
        source="GitHub",
        fasta_sha256=fasta_sha,
        final="hs38.fa.gz",
        reflib_dir=empty_lib,
    )
    assert lib_pin is not None and lib_pin.sha256 == lib_sidecar_sha

    # A cached genome-sidecars-<final> pack omitting fasta_sha256 must NOT override.
    data_catalog.clear_catalog_caches()
    (empty_lib / data_catalog.CACHE_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "data_packs": {
                    "genome-sidecars-hs38.fa.gz": {
                        "version": "1",
                        "min_app_version": padded_min,
                        "url": "https://github.com/WGSExtract/wgsextract-cli/releases/download/reference-sidecars-stale/hs38.fa.gz.sidecars.tar.gz",
                        "sha256": "f" * 64,
                        "size": 444_444,
                    }
                },
                "genomes": [],
            }
        ),
        encoding="utf-8",
    )
    assert (
        prebuilt_indexes.lookup_genome_sidecars(
            source="GitHub",
            fasta_sha256=fasta_sha,
            final="hs38.fa.gz",
            reflib_dir=empty_lib,
        )
        is None
    )


@needs_htslib
def test_validate_sidecars_rejects_reordered_dict_contigs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fasta = tmp_path / "order.fa.gz"
    _make_bgzf_fasta(fasta, large=True)
    samtools = get_tool_path("samtools") or "samtools"
    run_command([samtools, "faidx", str(fasta)], capture_output=True)
    dict_path = Path(reference_dict_path(fasta))
    run_command(
        [samtools, "dict", "-o", str(dict_path), str(fasta)], capture_output=True
    )
    fai_path = Path(f"{fasta}.fai")
    gzi_path = Path(f"{fasta}.gzi")

    dict_lines = dict_path.read_text(encoding="utf-8").splitlines()
    hd_lines = [line for line in dict_lines if line.startswith("@HD\t")]
    sq_lines = [line for line in dict_lines if line.startswith("@SQ\t")]
    assert len(sq_lines) == 2
    reordered_dict = tmp_path / "reordered.dict"
    reordered_dict.write_text(
        "\n".join([*hd_lines, sq_lines[1], sq_lines[0]]) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(WGSExtractError, match=r"\.dict sidecar contigs do not match"):
        ref_sidecars.validate_sidecars_for_fasta(
            fasta, fai_path=fai_path, gzi_path=gzi_path, dict_path=reordered_dict
        )

    reordered_bundle = tmp_path / "reordered.sidecars.tar.gz"
    with tarfile.open(reordered_bundle, "w:gz") as tf:
        tf.add(fai_path, arcname=fai_path.name)
        tf.add(gzi_path, arcname=gzi_path.name)
        tf.add(reordered_dict, arcname=dict_path.name)
    bundle_bytes = reordered_bundle.read_bytes()
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()

    install_dir = tmp_path / "install"
    install_dir.mkdir()
    target_fasta = install_dir / fasta.name
    target_fasta.write_bytes(fasta.read_bytes())
    fasta_sha = hashlib.sha256(target_fasta.read_bytes()).hexdigest()

    with serving(files={reordered_bundle.name: bundle_bytes}) as server:
        pin = prebuilt_indexes.SidecarBundlePin(
            url=server.url_for(reordered_bundle.name),
            sha256=bundle_sha,
            fasta_sha256=fasta_sha,
            final=target_fasta.name,
            size=len(bundle_bytes),
        )
        with network_options("full", allow_large=True):
            assert not ref_sidecars.install_prebuilt_sidecars(
                str(target_fasta), pin, downloader=rp.download_file
            )

    assert re.search(r"\.dict sidecar contigs do not match", caplog.text), caplog.text
    assert not Path(f"{target_fasta}.fai").exists()
    assert not Path(f"{target_fasta}.gzi").exists()
    assert not Path(reference_dict_path(target_fasta)).exists()


@pytest.mark.parametrize("error", ["HTTP 401: Bad credentials", "connection refused"])
def test_uploaded_does_not_treat_lookup_errors_as_an_empty_release(
    monkeypatch: pytest.MonkeyPatch, error: str
) -> None:
    monkeypatch.setattr(
        builder.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", error),
    )
    with pytest.raises(RuntimeError, match=error):
        builder._uploaded("reference-v1")


def test_uploaded_accepts_a_confirmed_absent_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        builder.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, "", "release not found\n"),
    )
    assert builder._uploaded("reference-v1") == set()
