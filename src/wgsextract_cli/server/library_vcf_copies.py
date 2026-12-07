"""Pair a plain VCF only with a BGZF copy of those same bytes."""

import gzip
import zlib
from functools import lru_cache
from pathlib import Path

from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.vcf_repair import COPY_BYTES, copy_destination

from .library import file_stamp
from .transport import LibraryFile

# Leave room for BGZF block overhead even when the input barely compresses.
_COMPRESSED_BYTES = COPY_BYTES + (COPY_BYTES >> 6) + (64 << 10)


@lru_cache(maxsize=256)
def _compare_local_contents(
    source: Path, copy: Path, source_stamp: tuple[int, ...], copy_stamp: tuple[int, ...]
) -> bool:
    remaining = source_stamp[2]
    try:
        with source.open("rb") as left, gzip.open(copy, "rb") as right:
            while remaining:
                chunk = left.read(min(remaining, 256 << 10))
                if not chunk or chunk != right.read(len(chunk)):
                    return False
                remaining -= len(chunk)
            return (
                not left.read(1)
                and not right.read(1)
                and file_stamp(source.stat()) == source_stamp
                and file_stamp(copy.stat()) == copy_stamp
            )
    except (OSError, EOFError, zlib.error):
        return False


def _same_contents(
    source: Path, copy: Path, source_stamp: tuple[int, ...], copy_stamp: tuple[int, ...]
) -> bool:
    remaining = source_stamp[2]
    if not (0 < remaining <= COPY_BYTES and 0 < copy_stamp[2] <= _COMPRESSED_BYTES):
        return False
    try:
        source_info = source.lstat()
        copy_info = copy.lstat()
    except OSError:
        return False
    if (
        is_cloud_offline(source_info)
        or is_cloud_offline(copy_info)
        or file_stamp(source_info) != source_stamp
        or file_stamp(copy_info) != copy_stamp
    ):
        return False
    return _compare_local_contents(source, copy, source_stamp, copy_stamp)


def relate_vcf_copies(
    files: list[LibraryFile],
    locations: dict[str, Path],
    stamps: dict[str, tuple[int, ...]],
    exact_copies: set[tuple[str, str]],
) -> None:
    copies = {
        locations[file["id"]]: file
        for file in files
        if file["kind"] in {"VCF", "gVCF"}
        and file["status"] == "ready"
        and file.get("readiness", {}).get("index") in {"present", "missing"}
    }
    for source in files:
        if source["status"] == "online_only":
            continue
        readiness = source.get("readiness", {})
        path = locations[source["id"]]
        destination = copy_destination(path)
        if (copy := copies.get(destination)) is None:
            continue
        if (source["id"], copy["id"]) in exact_copies or (
            readiness.get("plain_vcf")
            and _same_contents(
                path, destination, stamps[source["id"]], stamps[copy["id"]]
            )
        ):
            source["compressed_copy_id"] = copy["id"]
            readiness.pop("index_blocker", None)
            readiness.pop("quick_compress", None)
