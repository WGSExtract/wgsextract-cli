"""Build the unified AADR v66.p1 reference-data bundle (HO, 1240K, 2M).

Packages the pinned CC0 1.0 AADR v66.p1 SNP marker tables into a single
byte-reproducible ``wgsextract-aadr-<version>.tar.gz`` archive and writes
``SHA256SUMS`` beside it:

- ``aadr/v66.p1.tsv.gz`` (1240K + HO marker table, built from Reich Lab
  1240K and HO ``.snp`` files via ``scripts/microarray_aadr_markers.py``)
- ``aadr/v66.p1_2M.aadr.patch.PUB.snp.gz`` (deterministically gzipped
  v66.p1 2M ``.snp`` metadata from Harvard Dataverse)
- ``aadr/README.txt`` (provenance, CC0 1.0 terms, and pinned SHA-256s)

Usage:
    pixi run python scripts/build_aadr_bundle.py \\
        --ho-1240k path/to/v66.p1.tsv.gz \\
        --two-m path/to/v66.p1_2M.aadr.patch.PUB.snp \\
        --output out/aadr-bundle
"""

from __future__ import annotations

import argparse
import gzip
import io
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts.maintainer_files import sha256_file as sha256
else:
    from maintainer_files import sha256_file as sha256

VERSION = "v66.p1"
HO_1240K_FILENAME = "v66.p1.tsv.gz"
HO_1240K_SHA256 = "7ecbbc06a876c57236c36b4779f881648dbe7754851c42fd12d625ada8269b05"
TWO_M_UPSTREAM_URL = "https://dataverse.harvard.edu/api/access/datafile/13994517"
TWO_M_UPSTREAM_SHA256 = (
    "39312150ce88ec757a88e52a7921ca7fd1190d9cce11cfe39c756ea5737b7a9b"
)
TWO_M_GZ_FILENAME = "v66.p1_2M.aadr.patch.PUB.snp.gz"


def gzip_bytes(data: bytes) -> bytes:
    """Deterministic gzip (no filename, mtime 0)."""
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as packed:
        packed.write(data)
    return buffer.getvalue()


def _readme_text(two_m_gz_sha256: str) -> str:
    return (
        f"WGS Extract AADR {VERSION} SNP Panel Package (HO, 1240K, 2M)\n"
        "\n"
        "Source: Allen Ancient DNA Resource (AADR) v66.p1 (Reich Lab, Harvard\n"
        "Dataverse, https://doi.org/10.7910/DVN/FFIDCW).\n"
        "Licence: CC0 1.0 Universal (marker IDs, coordinates, and reference/alt\n"
        "alleles only; no sample genotypes).\n"
        "\n"
        "Files:\n"
        f"* {HO_1240K_FILENAME}\n"
        f"    SHA-256: {HO_1240K_SHA256}\n"
        f"* {TWO_M_GZ_FILENAME}\n"
        f"    SHA-256: {two_m_gz_sha256}\n"
        f"    Upstream: {TWO_M_UPSTREAM_URL}\n"
        f"    Upstream uncompressed SHA-256: {TWO_M_UPSTREAM_SHA256}\n"
    )


def _add_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    info.mode = 0o644
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    archive.addfile(info, io.BytesIO(payload))


def build(
    ho_1240k: Path, two_m: Path, output_dir: Path, version: str = VERSION
) -> Path:
    got_ho = sha256(ho_1240k)
    if got_ho != HO_1240K_SHA256:
        raise SystemExit(
            f"{ho_1240k} SHA-256 mismatch: expected {HO_1240K_SHA256}, got {got_ho}"
        )
    got_2m = sha256(two_m)
    if got_2m != TWO_M_UPSTREAM_SHA256:
        raise SystemExit(
            f"{two_m} SHA-256 mismatch: expected {TWO_M_UPSTREAM_SHA256}, got {got_2m}"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    two_m_gz_path = output_dir / TWO_M_GZ_FILENAME
    two_m_gz_bytes = gzip_bytes(two_m.read_bytes())
    two_m_gz_path.write_bytes(two_m_gz_bytes)
    two_m_gz_sha = sha256(two_m_gz_path)

    ho_bytes = ho_1240k.read_bytes()
    readme_bytes = _readme_text(two_m_gz_sha).encode("utf-8")

    archive_name = f"wgsextract-aadr-{version}.tar.gz"
    archive_path = output_dir / archive_name
    with (
        archive_path.open("wb") as raw_out,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz_out,
        tarfile.open(fileobj=gz_out, mode="w") as tar,
    ):
        _add_bytes(tar, f"aadr/{HO_1240K_FILENAME}", ho_bytes)
        _add_bytes(tar, f"aadr/{TWO_M_GZ_FILENAME}", two_m_gz_bytes)
        _add_bytes(tar, "aadr/README.txt", readme_bytes)

    archive_sha = sha256(archive_path)
    (output_dir / "SHA256SUMS").write_text(
        f"{archive_sha}  {archive_name}\n", encoding="utf-8"
    )
    print(f"ARCHIVE: {archive_path} ({archive_path.stat().st_size} bytes)")
    print(f"ARCHIVE_SHA256: {archive_sha}")
    print(f"HO_1240K_SHA256: {got_ho} ({len(ho_bytes)} bytes)")
    print(f"TWO_M_GZ_SHA256: {two_m_gz_sha} ({len(two_m_gz_bytes)} bytes)")
    return archive_path


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ho-1240k", type=Path, required=True)
    parser.add_argument("--two-m", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--version", default=VERSION)
    args = parser.parse_args(argv)
    build(args.ho_1240k, args.two_m, args.output, version=args.version)


if __name__ == "__main__":
    main()
