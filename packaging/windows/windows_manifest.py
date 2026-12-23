"""Embed native Windows path settings without changing executable code or data."""

from __future__ import annotations

import ctypes
import struct
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from wgsextract_cli.core.windows_native_paths import (  # noqa: E402
    APPLICATION,
    ASM,
    SETTINGS,
    has_path_settings,
    read_manifests,
    windows_api,
)

__all__ = [
    "embed",
    "has_path_settings",
    "merge_manifest",
    "read_manifests",
    "verify_binary_unchanged",
]


def merge_manifest(original: bytes | None) -> bytes:
    root = (
        ET.fromstring(original)
        if original
        else ET.Element(f"{{{ASM}}}assembly", manifestVersion="1.0")
    )
    if root.tag != f"{{{ASM}}}assembly":
        raise ValueError("Not an assembly manifest")
    application = root.find(f"{{{APPLICATION}}}application")
    if application is None:
        application = ET.SubElement(root, f"{{{APPLICATION}}}application")
    settings = application.find(f"{{{APPLICATION}}}windowsSettings")
    if settings is None:
        settings = ET.SubElement(application, f"{{{APPLICATION}}}windowsSettings")
    for tag, value in SETTINGS.items():
        matches = settings.findall(tag)
        if len(matches) > 1:
            raise ValueError(f"Duplicate manifest setting: {tag}")
        element = matches[0] if matches else ET.SubElement(settings, tag)
        element.text = value
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def embed(path: Path) -> None:
    originals = read_manifests(path)
    manifests = (
        {language: merge_manifest(data) for language, data in originals.items()}
        if originals
        else {0: merge_manifest(None)}
    )
    api = windows_api()
    handle = api.BeginUpdateResourceW(str(path.absolute()), False)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for language, data in manifests.items():
            if not api.UpdateResourceW(handle, 24, 1, language, data, len(data)):
                raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        api.EndUpdateResourceW(handle, True)
        raise
    if not api.EndUpdateResourceW(handle, False):
        raise ctypes.WinError(ctypes.get_last_error())
    actual = read_manifests(path)
    if actual.keys() != manifests.keys() or not all(
        has_path_settings(data) for data in actual.values()
    ):
        raise ValueError("Embedded manifests did not retain both Windows path settings")


def pe_parts(data: bytes) -> tuple[bytes, dict[bytes, tuple[int, bytes]], bytes]:
    """Return normalized headers, non-resource section bytes and file overlay."""
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe : pe + 4] != b"PE\0\0":
        raise ValueError("Not a PE executable")
    count = struct.unpack_from("<H", data, pe + 6)[0]
    optional_size = struct.unpack_from("<H", data, pe + 20)[0]
    optional = pe + 24
    magic = struct.unpack_from("<H", data, optional)[0]
    if magic not in {0x10B, 0x20B}:
        raise ValueError("Unsupported PE optional header")
    directories = optional + (112 if magic == 0x20B else 96)
    if any(struct.unpack_from("<II", data, directories + 4 * 8)):
        raise ValueError("Do not edit an Authenticode-signed executable")
    table = optional + optional_size
    header = bytearray(data[:table])
    # Resource insertion changes section count, initialized data size, image/header
    # sizes, checksum and the resource directory. No code-address fields may change.
    for offset, size in (
        (pe + 6, 2),
        (optional + 8, 4),
        (optional + 56, 12),
        (directories + 2 * 8, 8),
    ):
        header[offset : offset + size] = bytes(size)
    sections = {}
    end = 0
    for index in range(count):
        entry = table + 40 * index
        name = data[entry : entry + 8].rstrip(b"\0")
        virtual_size, address, size, offset = struct.unpack_from(
            "<IIII", data, entry + 8
        )
        if name != b".rsrc":
            # Preserve addresses, flags, virtual sizes and every raw byte, including padding.
            flags = struct.unpack_from("<I", data, entry + 36)[0]
            sections[name] = (
                address,
                struct.pack("<II", virtual_size, flags) + data[offset : offset + size],
            )
        end = max(end, offset + size)
    return bytes(header), sections, data[end:]


def verify_binary_unchanged(before: bytes, after: bytes) -> None:
    original_header, original_sections, original_overlay = pe_parts(before)
    header, sections, overlay = pe_parts(after)
    if original_header != header:
        raise ValueError("Manifest embedding changed an unrelated PE header field")
    if original_sections != sections:
        raise ValueError("Manifest embedding changed executable code or data")
    if original_overlay != overlay:
        raise ValueError("Manifest embedding changed the executable overlay")
