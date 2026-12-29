#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build, SHA-256-pin, and publish prebuilt FASTA sidecars and dbSNP SQLite indexes.

Generates reproducible, platform-independent index artifacts for GitHub Releases (#3023):

1. ``<genome>.sidecars.tar.gz`` containing ``.dict``, ``.fai``, and ``.gzi`` for each
   GitHub-hosted BGZF reference genome in ``seed_genomes.csv``.
2. ``dbsnp_common_<build>.rsid.sqlite.zst`` (or ``.gz``) for dbSNP common rsID builds
   (``hg38``, ``hg19``, ``t2t``).

Subcommands:

  plan-sidecars [--only FINAL,...] [--skip-uploaded TAG]
      JSON list of GitHub-hosted BGZF genomes from ``seed_genomes.csv``.
  build-sidecars FINAL --out DIR [--fasta PATH] [--tag TAG] [--allow-unpinned]
      Generate and verify ``<FINAL>.sidecars.tar.gz`` and its ``.json`` record.
  build-dbsnp --build <hg38|hg19|t2t|all> --out DIR [--vcf PATH] [--format zst|gz]
              [--level N] [--tag TAG] [--allow-unpinned]
      Build and compress ``dbsnp_common_<build>.rsid.sqlite.<format>`` and its record.
  update-catalog RECORD.json... [--tag TAG] [--manifest PATH]
                 [--data-catalog-fragment PATH] [--min-app-version VER]
      Update ``src/wgsextract_cli/assets/prebuilt_indexes.json`` (and optionally emit a
      ``data-catalog.json``-compatible fragment for #3020).
  notes RECORD.json...
      Render Markdown release notes with sizes and SHA-256 checksums.
  publish --tag TAG RECORD.json... [--title TITLE] [--create-release] [--clobber] [--dry-run]
      Upload artifacts + ``SHA256SUMS`` to GitHub Releases and verify release digests.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING or __package__:
    from scripts.maintainer_files import sha256_file as _sha256
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from maintainer_files import sha256_file as _sha256

from wgsextract_cli import __version__
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dbsnp import (
    DBSNP_BUILDS,
    DBSNP_RELEASE,
    DBSNP_SOURCES,
    build_rsid_sqlite,
    validate_rsid_sqlite,
    vcf_release,
)
from wgsextract_cli.core.file_lock import shared_file_lock
from wgsextract_cli.core.network_policy import network_options
from wgsextract_cli.core.paths import retry_windows_file_in_use
from wgsextract_cli.core.prebuilt_indexes import MANIFEST as DEFAULT_MANIFEST
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.ref_library.catalog import get_available_genomes
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.ref_library.sidecars import validate_sidecars_for_fasta
from wgsextract_cli.core.utils import run_command

GITHUB = "GitHub"
REPO = "WGSExtract/wgsextract-cli"
RELEASE_ROOT = f"https://github.com/{REPO}/releases/download"
DEFAULT_SIDECAR_TAG = "reference-sidecars-1"
DEFAULT_DBSNP_TAG = f"dbsnp-{DBSNP_RELEASE}-sqlite-1"
MAX_ASSET_BYTES = 2 * 1024**3 - 1
_CHUNK_BYTES = 1 << 20
_SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _load_zstd() -> Any:
    if sys.version_info >= (3, 14):
        return import_module("compression.zstd")
    return import_module("backports.zstd")


def _validate_tag(tag: str) -> str:
    if not _SAFE_TAG_RE.fullmatch(tag):
        raise SystemExit(f"Unsafe GitHub release tag: {tag!r}")
    return tag


def _uploaded(tag: str) -> set[str]:
    listed = subprocess.run(
        [
            "gh",
            "release",
            "view",
            tag,
            "--repo",
            REPO,
            "--json",
            "assets",
            "--jq",
            ".assets[].name",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if listed.returncode == 0:
        return set(listed.stdout.split())
    if listed.stderr.strip() == "release not found":
        return set()
    raise RuntimeError(f"Could not list release {tag}: {listed.stderr.strip()}")


def _github_genomes() -> list[dict[str, Any]]:
    """Distinct GitHub-hosted BGZF genomes from ``seed_genomes.csv``, deduplicated by SHA-256."""
    seen_sha: set[str] = set()
    rows: list[dict[str, Any]] = []
    for genome in get_available_genomes():
        if genome.get("source") != GITHUB:
            continue
        sha = str(genome.get("sha256") or "").strip().lower()
        final = str(genome.get("final") or "").strip()
        url = str(genome.get("url") or "").strip()
        if not (sha and final and url) or sha in seen_sha:
            continue
        seen_sha.add(sha)
        rows.append(genome)
    return rows


def plan_sidecars(
    only: Sequence[str] = (), uploaded: set[str] | None = None
) -> list[dict[str, str]]:
    """Return GitHub-hosted genomes needing prebuilt sidecar bundles."""
    uploaded_set = uploaded or set()
    only_set = set(only)
    catalog_rows = _github_genomes()
    known_finals = {str(row["final"]) for row in catalog_rows}
    unknown = only_set - known_finals
    if unknown:
        raise SystemExit(
            f"Not a GitHub-hosted catalog genome: {', '.join(sorted(unknown))}"
        )
    todo: list[dict[str, str]] = []
    for row in catalog_rows:
        final = str(row["final"])
        if only_set and final not in only_set:
            continue
        asset_name = f"{final}.sidecars.tar.gz"
        if asset_name in uploaded_set:
            continue
        todo.append(
            {
                "final": final,
                "code": str(row["code"]),
                "url": str(row["url"]),
                "sha256": str(row["sha256"]).lower(),
                "asset_name": asset_name,
            }
        )
    return todo


def pack_reproducible_sidecars_tar_gz(
    members: Sequence[tuple[str, Path]], output_path: Path
) -> str:
    """Create a byte-for-byte reproducible ``.tar.gz`` from ``(arcname, path)`` pairs."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.{uuid4().hex}.tmp")
    try:
        with (
            tmp_path.open("wb") as raw_out,
            gzip.GzipFile(
                filename="", mode="wb", fileobj=raw_out, compresslevel=9, mtime=0
            ) as gz_out,
            tarfile.open(
                fileobj=gz_out, mode="w", format=tarfile.PAX_FORMAT
            ) as archive,
        ):
            for arcname, source in sorted(members, key=lambda item: item[0]):
                data = source.read_bytes()
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                with source.open("rb") as fh:
                    archive.addfile(info, fh)
        digest = _sha256(tmp_path)
        if sys.platform == "win32":
            # A competing rename can briefly deny access to the shared output.
            retry_windows_file_in_use(lambda: tmp_path.replace(output_path))
        else:
            tmp_path.replace(output_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest


def _publish_asset(staged: Path, out: Path, record: dict[str, Any]) -> dict[str, Any]:
    size = staged.stat().st_size
    if size > MAX_ASSET_BYTES:
        raise SystemExit(f"{staged.name} is {size:,} bytes, over GitHub's 2 GiB limit.")
    record["size"] = size
    metadata = staged.with_name(f"{staged.name}.json")
    metadata.write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    with shared_file_lock(out / staged.name, follow_symlinks=False) as dest:
        staged.replace(dest)
        metadata.replace(out / metadata.name)
    return record


def build_sidecars(
    final: str,
    out: Path,
    *,
    fasta: Path | None = None,
    tag: str = DEFAULT_SIDECAR_TAG,
    allow_unpinned: bool = False,
) -> dict[str, Any]:
    """Generate and validate a reproducible ``<final>.sidecars.tar.gz`` bundle."""
    _validate_tag(tag)
    catalog_row = next(
        (row for row in _github_genomes() if row["final"] == final), None
    )
    if catalog_row is None and fasta is None:
        raise SystemExit(
            f"{final} is not a GitHub-hosted catalog genome; pass --fasta to build locally."
        )
    expected_fasta_sha = (
        str(catalog_row["sha256"]).lower() if catalog_row is not None else None
    )
    fasta_url = str(catalog_row["url"]) if catalog_row is not None else ""
    code = str(catalog_row["code"]) if catalog_row is not None else Path(final).stem
    expected_md5 = (
        str(catalog_row.get("md5") or "") or None if catalog_row is not None else None
    )

    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out, prefix=".sidecar-build-") as work:
        work_dir = Path(work)
        if fasta is not None:
            fasta_path = fasta.resolve()
            if not fasta_path.is_file():
                raise SystemExit(f"FASTA file not found: {fasta_path}")
            actual_fasta_sha = _sha256(fasta_path)
            if (
                expected_fasta_sha
                and not allow_unpinned
                and actual_fasta_sha != expected_fasta_sha
            ):
                raise SystemExit(
                    f"SHA-256 mismatch for {fasta_path.name}: expected "
                    f"{expected_fasta_sha}, got {actual_fasta_sha}."
                )
            fasta_sha256 = actual_fasta_sha
        else:
            assert expected_fasta_sha is not None and fasta_url
            fasta_path = work_dir / final
            logging.info("Downloading pinned GitHub FASTA %s...", final)
            with network_options("full", allow_large=True):
                downloaded = download_file(
                    fasta_url,
                    str(fasta_path),
                    expected_sha256=expected_fasta_sha,
                )
            if not downloaded:
                raise SystemExit(f"Failed to download {fasta_url}")
            fasta_sha256 = expected_fasta_sha

        if not is_bgzf(str(fasta_path)):
            raise SystemExit(f"{fasta_path.name} is not a BGZF-compressed FASTA.")

        dict_name = Path(reference_dict_path(final)).name
        fai_name = f"{final}.fai"
        gzi_name = f"{final}.gzi"
        staged_dict = work_dir / dict_name
        staged_fai = work_dir / fai_name
        staged_gzi = work_dir / gzi_name

        logging.info("Generating .dict for %s...", final)
        run_command(
            ["samtools", "dict", "-u", final, str(fasta_path), "-o", str(staged_dict)],
            capture_output=True,
        )
        logging.info("Generating .fai and .gzi for %s...", final)
        run_command(
            [
                "samtools",
                "faidx",
                "--fai-idx",
                str(staged_fai),
                "--gzi-idx",
                str(staged_gzi),
                str(fasta_path),
            ],
            capture_output=True,
        )

        validate_sidecars_for_fasta(
            fasta_path,
            fai_path=staged_fai,
            gzi_path=staged_gzi,
            dict_path=staged_dict,
            expected_signature=None if allow_unpinned else expected_md5,
        )

        asset_name = f"{final}.sidecars.tar.gz"
        bundle_path = work_dir / asset_name
        members = [
            (dict_name, staged_dict),
            (fai_name, staged_fai),
            (gzi_name, staged_gzi),
        ]
        bundle_sha256 = pack_reproducible_sidecars_tar_gz(members, bundle_path)

        record: dict[str, Any] = {
            "kind": "genome_sidecars",
            "final": final,
            "code": code,
            "fasta_url": fasta_url,
            "fasta_sha256": fasta_sha256,
            "tag": tag,
            "asset_name": asset_name,
            "url": f"{RELEASE_ROOT}/{tag}/{asset_name}",
            "sha256": bundle_sha256,
            "members": sorted(name for name, _ in members),
        }
        return _publish_asset(bundle_path, out, record)


def compress_file_reproducibly(
    source: Path, dest: Path, *, fmt: str = "zst", level: int | None = None
) -> str:
    """Compress ``source`` to ``dest`` deterministically (``.zst`` or ``.gz``) and return SHA-256."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f".{dest.name}.{uuid4().hex}.tmp")
    digest = hashlib.sha256()
    try:
        if fmt == "zst":
            zstd = _load_zstd()
            comp_level = 9 if level is None else level
            options = {
                zstd.CompressionParameter.compression_level: comp_level,
                zstd.CompressionParameter.checksum_flag: 1,
                zstd.CompressionParameter.content_size_flag: 1,
                zstd.CompressionParameter.nb_workers: 0,
            }
            compressor = zstd.ZstdCompressor(options=options)
            with source.open("rb") as src, tmp_path.open("wb") as out_fh:
                while chunk := src.read(_CHUNK_BYTES):
                    compressed = compressor.compress(chunk)
                    if compressed:
                        digest.update(compressed)
                        out_fh.write(compressed)
                tail = compressor.flush()
                if tail:
                    digest.update(tail)
                    out_fh.write(tail)
        elif fmt == "gz":
            comp_level = 6 if level is None else level
            with (
                source.open("rb") as src,
                tmp_path.open("wb") as raw_out,
                gzip.GzipFile(
                    filename="",
                    mode="wb",
                    fileobj=raw_out,
                    compresslevel=comp_level,
                    mtime=0,
                ) as gz_out,
            ):
                while chunk := src.read(_CHUNK_BYTES):
                    gz_out.write(chunk)
            digest = hashlib.sha256()
            with tmp_path.open("rb") as verify_fh:
                while chunk := verify_fh.read(_CHUNK_BYTES):
                    digest.update(chunk)
        else:
            raise SystemExit(f"Unsupported compression format: {fmt!r} (use zst or gz)")
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest.hexdigest()


def build_dbsnp_index(
    build: str,
    out: Path,
    *,
    vcf: Path | None = None,
    fmt: str = "zst",
    level: int | None = None,
    tag: str = DEFAULT_DBSNP_TAG,
    allow_unpinned: bool = False,
) -> dict[str, Any]:
    """Build and compress a reproducible dbSNP rsID SQLite lookup index."""
    _validate_tag(tag)
    if build not in DBSNP_SOURCES:
        raise SystemExit(
            f"Unsupported dbSNP build {build!r}; expected one of {', '.join(DBSNP_BUILDS)}."
        )
    if fmt not in {"zst", "gz"}:
        raise SystemExit(f"Unsupported format {fmt!r}; expected 'zst' or 'gz'.")
    vcf_url, expected_vcf_sha = DBSNP_SOURCES[build]
    out.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=out, prefix=f".dbsnp-build-{build}-") as work:
        work_dir = Path(work)
        if vcf is not None:
            vcf_path = vcf.resolve()
            if not vcf_path.is_file():
                raise SystemExit(f"VCF file not found: {vcf_path}")
            actual_vcf_sha = _sha256(vcf_path)
            if not allow_unpinned and actual_vcf_sha != expected_vcf_sha:
                raise SystemExit(
                    f"SHA-256 mismatch for {vcf_path.name}: expected "
                    f"{expected_vcf_sha}, got {actual_vcf_sha}."
                )
            vcf_sha256 = actual_vcf_sha
        else:
            vcf_path = work_dir / f"dbsnp_common_{build}.vcf.gz"
            logging.info(
                "Downloading pinned dbSNP %s VCF (%s)...", DBSNP_RELEASE, build
            )
            with network_options("full", allow_large=True):
                downloaded = download_file(
                    vcf_url, str(vcf_path), expected_sha256=expected_vcf_sha
                )
            if not downloaded:
                raise SystemExit(f"Failed to download {vcf_url}")
            vcf_sha256 = expected_vcf_sha

        sqlite_path = work_dir / f"dbsnp_common_{build}.rsid.sqlite"
        count = build_rsid_sqlite(vcf_path, sqlite_path, build)
        if not validate_rsid_sqlite(sqlite_path, build):
            raise SystemExit(f"Built SQLite index failed validation for {build}.")
        release = vcf_release(vcf_path) or DBSNP_RELEASE
        uncompressed_size = sqlite_path.stat().st_size
        uncompressed_sha256 = _sha256(sqlite_path)

        asset_name = f"dbsnp_common_{build}.rsid.sqlite.{fmt}"
        compressed_path = work_dir / asset_name
        logging.info("Compressing %s (%s)...", asset_name, fmt)
        compressed_sha256 = compress_file_reproducibly(
            sqlite_path, compressed_path, fmt=fmt, level=level
        )

        record: dict[str, Any] = {
            "kind": "dbsnp_sqlite",
            "build": build,
            "release": release,
            "rsid_count": count,
            "vcf_url": vcf_url,
            "vcf_sha256": vcf_sha256,
            "tag": tag,
            "asset_name": asset_name,
            "url": f"{RELEASE_ROOT}/{tag}/{asset_name}",
            "format": fmt,
            "sha256": compressed_sha256,
            "uncompressed_sha256": uncompressed_sha256,
            "uncompressed_size": uncompressed_size,
        }
        return _publish_asset(compressed_path, out, record)


def update_catalog(
    records: Sequence[dict[str, Any]],
    *,
    manifest_path: Path = DEFAULT_MANIFEST,
    tag: str | None = None,
    data_catalog_fragment: Path | None = None,
    min_app_version: str = __version__,
) -> dict[str, Any]:
    """Merge build records into ``prebuilt_indexes.json`` and optional #3020 fragment."""
    if tag is not None:
        _validate_tag(tag)
    if manifest_path.is_file():
        catalog: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        catalog = {"schema_version": 1, "genome_sidecars": {}, "dbsnp_sqlite": {}}
    genome_sidecars: dict[str, dict[str, Any]] = dict(
        catalog.get("genome_sidecars") or {}
    )
    dbsnp_sqlite: dict[str, dict[str, Any]] = dict(catalog.get("dbsnp_sqlite") or {})
    fragment_packs: dict[str, dict[str, Any]] = {}

    for record in records:
        kind = record.get("kind")
        record_tag = tag or str(record.get("tag") or "")
        asset_name = str(record["asset_name"])
        url = (
            f"{RELEASE_ROOT}/{record_tag}/{asset_name}"
            if record_tag
            else str(record["url"])
        )
        if kind == "genome_sidecars":
            fasta_sha = str(record["fasta_sha256"]).lower()
            entry: dict[str, Any] = {
                "final": str(record["final"]),
                "fasta_url": str(record.get("fasta_url") or ""),
                "url": url,
                "sha256": str(record["sha256"]).lower(),
                "size": int(record["size"]),
            }
            genome_sidecars[fasta_sha] = entry
            fragment_packs[f"genome-sidecars-{record['final']}"] = {
                "version": "1",
                "min_app_version": min_app_version,
                "url": url,
                "sha256": entry["sha256"],
                "size": entry["size"],
                "fasta_sha256": fasta_sha,
            }
        elif kind == "dbsnp_sqlite":
            build = str(record["build"])
            dbsnp_entry: dict[str, Any] = {
                "release": str(record["release"]),
                "vcf_sha256": str(record["vcf_sha256"]).lower(),
                "url": url,
                "sha256": str(record["sha256"]).lower(),
                "size": int(record["size"]),
                "format": str(record["format"]),
                "uncompressed_sha256": str(record["uncompressed_sha256"]).lower(),
                "uncompressed_size": int(record["uncompressed_size"]),
            }
            dbsnp_sqlite[build] = dbsnp_entry
            fragment_packs[f"dbsnp-sqlite-{build}"] = {
                "version": dbsnp_entry["release"],
                "min_app_version": min_app_version,
                "url": url,
                "sha256": dbsnp_entry["sha256"],
                "size": dbsnp_entry["size"],
                "build": build,
                "vcf_sha256": dbsnp_entry["vcf_sha256"],
                "format": dbsnp_entry["format"],
                "uncompressed_sha256": dbsnp_entry["uncompressed_sha256"],
                "uncompressed_size": dbsnp_entry["uncompressed_size"],
            }
        else:
            raise SystemExit(f"Unknown build record kind: {kind!r}")

    updated = {
        "schema_version": 1,
        "genome_sidecars": dict(sorted(genome_sidecars.items())),
        "dbsnp_sqlite": dict(sorted(dbsnp_sqlite.items())),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(updated, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    if data_catalog_fragment is not None:
        fragment = {
            "schema_version": 1,
            "data_packs": dict(sorted(fragment_packs.items())),
        }
        data_catalog_fragment.parent.mkdir(parents=True, exist_ok=True)
        data_catalog_fragment.write_text(
            json.dumps(fragment, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    return updated


def format_notes(records: Sequence[dict[str, Any]]) -> str:
    """Format Markdown release notes for prebuilt sidecar and dbSNP SQLite assets."""
    lines = [
        "(AI): Prebuilt, platform-independent index artifacts for WGS Extract (#3023).",
        "",
    ]
    sidecars = [r for r in records if r.get("kind") == "genome_sidecars"]
    dbsnp_rows = [r for r in records if r.get("kind") == "dbsnp_sqlite"]
    if sidecars:
        lines.extend(
            [
                "## Reference genome FASTA sidecars (`.fai`, `.gzi`, `.dict`)",
                "",
                "| Asset | Genome | Size | SHA-256 | FASTA SHA-256 |",
                "| --- | --- | ---: | --- | --- |",
            ]
        )
        for row in sorted(sidecars, key=lambda r: str(r["asset_name"])):
            size_kb = int(row["size"]) / 1024
            lines.append(
                f"| `{row['asset_name']}` | `{row['final']}` | {size_kb:,.1f} KiB "
                f"| `{row['sha256']}` | `{row['fasta_sha256']}` |"
            )
        lines.append("")
    if dbsnp_rows:
        lines.extend(
            [
                "## dbSNP common rsID SQLite lookup indexes",
                "",
                "| Asset | Build | Release | Compressed | Uncompressed | SHA-256 |",
                "| --- | --- | --- | ---: | ---: | --- |",
            ]
        )
        for row in sorted(dbsnp_rows, key=lambda r: str(r["build"])):
            comp_mb = int(row["size"]) / (1024 * 1024)
            raw_mb = int(row["uncompressed_size"]) / (1024 * 1024)
            lines.append(
                f"| `{row['asset_name']}` | `{row['build']}` | {row['release']} "
                f"| {comp_mb:,.1f} MiB | {raw_mb:,.1f} MiB | `{row['sha256']}` |"
            )
        lines.append("")
    return "\n".join(lines)


def _gh(*args: str) -> str:
    return subprocess.check_output(
        ["gh", *args, "--repo", REPO], text=True, encoding="utf-8"
    )


def publish(
    tag: str,
    record_paths: Sequence[Path],
    *,
    title: str | None = None,
    create_release: bool = False,
    clobber: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Verify local artifacts against records and upload them + ``SHA256SUMS`` to GitHub."""
    _validate_tag(tag)
    records: list[dict[str, Any]] = []
    assets: list[tuple[Path, str]] = []
    for rec_path in record_paths:
        record = json.loads(rec_path.read_text(encoding="utf-8"))
        asset_path = rec_path.parent / str(record["asset_name"])
        if not asset_path.is_file():
            raise SystemExit(f"Missing artifact for {rec_path}: {asset_path}")
        actual = _sha256(asset_path)
        expected = str(record["sha256"]).lower()
        if actual != expected:
            raise SystemExit(
                f"SHA-256 mismatch for {asset_path.name}: expected {expected}, got {actual}"
            )
        records.append(record)
        assets.append((asset_path, expected))

    notes_text = format_notes(records)
    actions: list[str] = []
    if dry_run:
        if create_release:
            actions.append(
                f"gh release create {tag} --repo {REPO} --prerelease --latest=false"
            )
        for asset_path, _ in assets:
            flag = " --clobber" if clobber else ""
            actions.append(f"gh release upload {tag} {asset_path}{flag} --repo {REPO}")
        actions.append(f"gh release upload {tag} SHA256SUMS --clobber --repo {REPO}")
        actions.append(f"gh release edit {tag} --notes-file <notes> --repo {REPO}")
        return actions

    with tempfile.TemporaryDirectory(prefix=".prebuilt-publish-") as work:
        work_dir = Path(work)
        notes_path = work_dir / "notes.md"
        notes_path.write_text(notes_text, encoding="utf-8", newline="\n")

        exists = (
            subprocess.run(
                ["gh", "release", "view", tag, "--repo", REPO],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        if not exists:
            if not create_release:
                raise SystemExit(
                    f"Release {tag!r} does not exist; pass --create-release to create it."
                )
            _gh(
                "release",
                "create",
                tag,
                "--title",
                title or f"Prebuilt indexes ({tag})",
                "--notes-file",
                str(notes_path),
                "--prerelease",
                "--latest=false",
            )
            actions.append(f"created release {tag}")

        upload_flags = ["--clobber"] if clobber else []
        for asset_path, _ in assets:
            _gh("release", "upload", tag, str(asset_path), *upload_flags)
            actions.append(f"uploaded {asset_path.name}")

        # Verify GitHub's recorded SHA-256 digests match every uploaded artifact,
        # and regenerate SHA256SUMS across all release assets so partial uploads
        # to an existing tag preserve earlier checksum entries.
        release_info = json.loads(_gh("release", "view", tag, "--json", "assets"))
        by_name = {asset["name"]: asset for asset in release_info.get("assets", [])}
        for asset_path, expected in assets:
            remote_digest = str(by_name.get(asset_path.name, {}).get("digest") or "")
            if remote_digest != f"sha256:{expected}":
                raise SystemExit(
                    f"Published digest mismatch for {asset_path.name}: "
                    f"expected sha256:{expected}, got {remote_digest!r}"
                )
        merged_sums: dict[str, str] = {}
        for name, asset in by_name.items():
            if name == "SHA256SUMS":
                continue
            remote_digest = str(asset.get("digest") or "")
            if re.fullmatch(r"sha256:[0-9a-f]{64}", remote_digest, re.IGNORECASE):
                merged_sums[name] = remote_digest.split(":", 1)[1].lower()
        for asset_path, expected in assets:
            merged_sums[asset_path.name] = expected
        sums_path = work_dir / "SHA256SUMS"
        merged_lines = [
            f"{digest}  {name}" for name, digest in sorted(merged_sums.items())
        ]
        sums_path.write_text(
            "\n".join(merged_lines) + "\n", encoding="utf-8", newline="\n"
        )
        _gh("release", "upload", tag, str(sums_path), "--clobber")
        actions.append("uploaded SHA256SUMS")
        if exists:
            _gh("release", "edit", tag, "--notes-file", str(notes_path))
            actions.append(f"updated release notes for {tag}")
    return actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan-sidecars")
    p_plan.add_argument("--only", default="", help="Comma-separated final file names")
    p_plan.add_argument("--skip-uploaded", default="", metavar="TAG")

    p_sidecars = sub.add_parser("build-sidecars")
    p_sidecars.add_argument("final", help="Catalog final filename, e.g. hs38.fa.gz")
    p_sidecars.add_argument("--out", type=Path, required=True)
    p_sidecars.add_argument("--fasta", type=Path, default=None)
    p_sidecars.add_argument("--tag", default=DEFAULT_SIDECAR_TAG)
    p_sidecars.add_argument("--allow-unpinned", action="store_true")

    p_dbsnp = sub.add_parser("build-dbsnp")
    p_dbsnp.add_argument("--build", required=True, choices=[*DBSNP_BUILDS, "all"])
    p_dbsnp.add_argument("--out", type=Path, required=True)
    p_dbsnp.add_argument("--vcf", type=Path, default=None)
    p_dbsnp.add_argument("--format", choices=["zst", "gz"], default="zst")
    p_dbsnp.add_argument("--level", type=int, default=None)
    p_dbsnp.add_argument("--tag", default=DEFAULT_DBSNP_TAG)
    p_dbsnp.add_argument("--allow-unpinned", action="store_true")

    p_cat = sub.add_parser("update-catalog")
    p_cat.add_argument("records", nargs="+", type=Path)
    p_cat.add_argument("--tag", default=None)
    p_cat.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p_cat.add_argument("--data-catalog-fragment", type=Path, default=None)
    p_cat.add_argument("--min-app-version", default=__version__)

    p_notes = sub.add_parser("notes")
    p_notes.add_argument("records", nargs="+", type=Path)

    p_pub = sub.add_parser("publish")
    p_pub.add_argument("--tag", required=True)
    p_pub.add_argument("records", nargs="+", type=Path)
    p_pub.add_argument("--title", default=None)
    p_pub.add_argument("--create-release", action="store_true")
    p_pub.add_argument("--clobber", action="store_true")
    p_pub.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    if args.cmd == "plan-sidecars":
        only = [item.strip() for item in args.only.split(",") if item.strip()]
        uploaded = _uploaded(args.skip_uploaded) if args.skip_uploaded else set()
        print(json.dumps(plan_sidecars(only, uploaded), indent=2))
    elif args.cmd == "build-sidecars":
        record = build_sidecars(
            args.final,
            args.out,
            fasta=args.fasta,
            tag=args.tag,
            allow_unpinned=args.allow_unpinned,
        )
        print(json.dumps(record, indent=2))
    elif args.cmd == "build-dbsnp":
        builds = list(DBSNP_BUILDS) if args.build == "all" else [args.build]
        if args.vcf is not None and len(builds) > 1:
            raise SystemExit("--vcf can only be used with a single --build.")
        records = [
            build_dbsnp_index(
                b,
                args.out,
                vcf=args.vcf,
                fmt=args.format,
                level=args.level,
                tag=args.tag,
                allow_unpinned=args.allow_unpinned,
            )
            for b in builds
        ]
        print(json.dumps(records if len(records) > 1 else records[0], indent=2))
    elif args.cmd == "update-catalog":
        loaded = [json.loads(p.read_text(encoding="utf-8")) for p in args.records]
        updated = update_catalog(
            loaded,
            manifest_path=args.manifest,
            tag=args.tag,
            data_catalog_fragment=args.data_catalog_fragment,
            min_app_version=args.min_app_version,
        )
        print(json.dumps(updated, indent=2))
    elif args.cmd == "notes":
        loaded = [json.loads(p.read_text(encoding="utf-8")) for p in args.records]
        sys.stdout.write(format_notes(loaded))
    elif args.cmd == "publish":
        actions = publish(
            args.tag,
            args.records,
            title=args.title,
            create_release=args.create_release,
            clobber=args.clobber,
            dry_run=args.dry_run,
        )
        for line in actions:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
