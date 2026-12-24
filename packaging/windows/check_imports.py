"""Check that a self-contained Windows program can load, and can't use a network.

Every DLL that the given images import, at start or on first use, must be one
of the few Windows DLLs listed here or named with --bundled. Winsock, WinHTTP
and the other network DLLs aren't in the list, so any import from them fails.
"""

from __future__ import annotations

import argparse
import struct
from collections.abc import Iterator
from pathlib import Path

WINDOWS_DLLS = frozenset(
    {
        "advapi32.dll",
        "dbghelp.dll",
        "dxgi.dll",
        "kernel32.dll",
        "setupapi.dll",
        "shell32.dll",
    }
)
# The C runtime's and the kernel's API sets, which have no network functions.
API_SETS = ("api-ms-win-crt-", "api-ms-win-core-")
_IMPORTS, _DELAY_IMPORTS = 1, 13


def imported_dlls(image: bytes) -> set[str]:
    """The DLLs a PE32+ image imports, delay-loaded ones included, lowercase."""
    pe = struct.unpack_from("<I", image, 0x3C)[0]
    count, optional_size = struct.unpack_from("<H12xH", image, pe + 6)
    optional = pe + 24
    if image[pe : pe + 4] != b"PE\0\0" or image[optional : optional + 2] != b"\x0b\2":
        raise ValueError("Not a 64-bit Windows image")
    sections = [
        struct.unpack_from("<8xIIII", image, optional + optional_size + 40 * i)
        for i in range(count)
    ]

    def offset(address: int) -> int:
        for virtual_size, start, raw_size, raw in sections:
            if start <= address < start + max(virtual_size, raw_size):
                return address - start + raw
        raise ValueError(f"Address {address:#x} is outside the image")

    def names(directory: int, entry_size: int, name_at: int) -> Iterator[str]:
        address = struct.unpack_from("<I", image, optional + 112 + 8 * directory)[0]
        if not address:
            return
        at = offset(address)
        while name := struct.unpack_from("<I", image, at + name_at)[0]:
            start = offset(name)
            yield image[start : image.index(b"\0", start)].decode("ascii").lower()
            at += entry_size

    return {*names(_IMPORTS, 20, 12), *names(_DELAY_IMPORTS, 32, 4)}


def unexpected(dlls: set[str], bundled: set[str]) -> list[str]:
    allowed = WINDOWS_DLLS | {name.lower() for name in bundled}
    return sorted(d for d in dlls if d not in allowed and not d.startswith(API_SETS))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", nargs="+", type=Path)
    parser.add_argument("--bundled", action="append", default=[], metavar="DLL")
    args = parser.parse_args()
    failed = False
    for image in args.images:
        dlls = imported_dlls(image.read_bytes())
        extra = unexpected(dlls, set(args.bundled))
        failed |= bool(extra)
        print(f"{image.name}: {', '.join(sorted(dlls))}")
        if extra:
            print(f"{image.name} must not import {', '.join(extra)}")
    raise SystemExit(failed)


if __name__ == "__main__":
    main()
