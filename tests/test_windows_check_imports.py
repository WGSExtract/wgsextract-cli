"""The Windows package guard: only listed DLLs, and none that use a network."""

import struct
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "packaging/windows/check_imports.py"


def _image(imports: list[str], delayed: list[str]) -> bytes:
    """A PE32+ file with one section, holding only import and delay-import
    tables: file offset 0x200 is address 0x1000."""
    body = bytearray(0x400)
    text = 0x200
    directories = {}
    for index, names, at, size, name_at in (
        (1, imports, 0, 20, 12),
        (13, delayed, 0x100, 32, 4),
    ):
        directories[index] = 0x1000 + at if names else 0
        for i, name in enumerate(names):
            struct.pack_into("<I", body, at + size * i + name_at, 0x1000 + text)
            encoded = name.encode() + b"\0"
            body[text : text + len(encoded)] = encoded
            text += len(encoded)
    head = bytearray(0x200)
    struct.pack_into("<I", head, 0x3C, 0x40)
    struct.pack_into("<4sHH12xHH", head, 0x40, b"PE\0\0", 0x8664, 1, 240, 0)
    struct.pack_into("<H", head, 0x58, 0x20B)
    for index, address in directories.items():
        struct.pack_into("<I", head, 0x58 + 112 + 8 * index, address)
    struct.pack_into("<8sIIII", head, 0x58 + 240, b".rdata", 0x400, 0x1000, 0x400, 512)
    return bytes(head + body)


def _check(tmp_path: Path, imports: list[str], delayed: list[str]) -> tuple[int, str]:
    image = tmp_path / "tool.exe"
    image.write_bytes(_image(imports, delayed))
    done = subprocess.run(
        [sys.executable, str(SCRIPT), str(image), "--bundled", "Own.dll"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def test_1120_local_program_passes(tmp_path: Path) -> None:
    code, output = _check(
        tmp_path,
        ["KERNEL32.dll", "api-ms-win-crt-heap-l1-1-0.dll", "own.dll"],
        ["SHELL32.dll"],
    )
    assert code == 0, output
    assert "own.dll" in output


@pytest.mark.parametrize("delay", [False, True], ids=["imported", "delay-loaded"])
@pytest.mark.parametrize(
    "dll", ["WS2_32.dll", "WSOCK32.dll", "WINHTTP.dll", "WININET.dll", "libcurl-4.dll"]
)
def test_1120_network_dlls_fail(tmp_path: Path, dll: str, delay: bool) -> None:
    code, output = _check(
        tmp_path, ["KERNEL32.dll", *([] if delay else [dll])], [dll] if delay else []
    )
    assert code == 1
    assert f"must not import {dll.lower()}" in output
