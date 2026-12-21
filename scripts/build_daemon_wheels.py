#!/usr/bin/env python3
"""Build 6-platform PEP 427 Python wheels bundling the native wgsextractd binary.

Stdlib-only local/release packaging script (zero PR CI load). Cross-compiles
``daemon/cmd/wgsextractd`` with ``CGO_ENABLED=0 -trimpath`` and release-version ldflags
and packages each binary into ``<dist>.data/scripts/wgsextractd[.exe]`` with
valid PEP 427 ``METADATA``, ``WHEEL``, and SHA-256 ``RECORD`` entries.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DAEMON_DIR = ROOT / "daemon"
DEFAULT_OUT_DIR = ROOT / "out" / "wheels"
DIST_NAME = "wgsextract-daemon"
DIST_PREFIX = "wgsextract_daemon"
BINARY_BASENAME = "wgsextractd"
ZIP_FIXED_TIMESTAMP = (2025, 1, 1, 0, 0, 0)
_PEP440_RE = re.compile(
    r"^\s*v?"
    r"(?:(?P<epoch>[0-9]+)!)?"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:-(?P<post_n1>[0-9]+))|(?:[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?))?"
    r"(?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?"
    r"\s*$",
    re.IGNORECASE,
)
_PRE_CANONICAL = {
    "a": "a",
    "alpha": "a",
    "b": "b",
    "beta": "b",
    "c": "rc",
    "pre": "rc",
    "preview": "rc",
    "rc": "rc",
}
_MACOS_TAG_RE = re.compile(r"^macosx_(\d+)_(\d+)_")
_LC_VERSION_MIN_MACOSX = 0x24
_LC_BUILD_VERSION = 0x32
_MACHO_PLATFORM_MACOS = 1


@dataclass(frozen=True)
class WheelTarget:
    """One Go cross-compilation target and its PEP 427 wheel platform tag."""

    goos: str
    goarch: str
    platform_tag: str

    @property
    def key(self) -> str:
        return f"{self.goos}/{self.goarch}"

    @property
    def binary_name(self) -> str:
        suffix = ".exe" if self.goos == "windows" else ""
        return f"{BINARY_BASENAME}{suffix}"

    @property
    def expanded_platform_tags(self) -> tuple[str, ...]:
        return tuple(self.platform_tag.split("."))


TARGETS: tuple[WheelTarget, ...] = (
    WheelTarget(
        goos="linux",
        goarch="amd64",
        platform_tag="manylinux_2_17_x86_64.manylinux2014_x86_64",
    ),
    WheelTarget(
        goos="linux",
        goarch="arm64",
        platform_tag="manylinux_2_17_aarch64.manylinux2014_aarch64",
    ),
    WheelTarget(
        goos="darwin",
        goarch="amd64",
        platform_tag="macosx_13_0_x86_64",
    ),
    WheelTarget(
        goos="darwin",
        goarch="arm64",
        platform_tag="macosx_13_0_arm64",
    ),
    WheelTarget(
        goos="windows",
        goarch="amd64",
        platform_tag="win_amd64",
    ),
    WheelTarget(
        goos="windows",
        goarch="arm64",
        platform_tag="win_arm64",
    ),
)

TARGETS_BY_KEY: dict[str, WheelTarget] = {target.key: target for target in TARGETS}


@dataclass(frozen=True)
class BuiltWheel:
    """Summary of one built daemon wheel."""

    target: WheelTarget
    wheel_path: Path
    binary_bytes: int
    wheel_bytes: int
    elapsed_seconds: float


def read_project_version(pyproject_path: Path | None = None) -> str:
    """Read ``[project].version`` from ``pyproject.toml`` using only the stdlib."""
    path = pyproject_path or (ROOT / "pyproject.toml")
    text = path.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        import tomllib

        parsed = tomllib.loads(text)
        project = parsed.get("project")
        if isinstance(project, dict):
            version = project.get("version")
            if isinstance(version, str) and version.strip():
                return version.strip()
        raise ValueError(f"Could not find [project].version in {path}")

    in_project = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project:
            match = re.match(r'^version\s*=\s*"([^"]+)"', line)
            if match:
                return match.group(1).strip()
    raise ValueError(f"Could not find [project].version in {path}")


def normalize_wheel_version(version: str) -> str:
    """Validate and canonicalize a PEP 440 version for both wheel filename and METADATA."""
    match = _PEP440_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"Invalid PEP 440 wheel version {version!r}.")

    parts: list[str] = []
    epoch_raw = match.group("epoch")
    if epoch_raw is not None:
        epoch = int(epoch_raw)
        if epoch != 0:
            parts.append(f"{epoch}!")

    release = ".".join(str(int(seg)) for seg in match.group("release").split("."))
    parts.append(release)

    pre_l = match.group("pre_l")
    if pre_l is not None:
        pre_n = int(match.group("pre_n") or 0)
        parts.append(f"{_PRE_CANONICAL[pre_l.lower()]}{pre_n}")

    post_n1 = match.group("post_n1")
    post_l = match.group("post_l")
    if post_n1 is not None:
        parts.append(f".post{int(post_n1)}")
    elif post_l is not None:
        parts.append(f".post{int(match.group('post_n2') or 0)}")

    if match.group("dev_l") is not None:
        parts.append(f".dev{int(match.group('dev_n') or 0)}")

    local_raw = match.group("local")
    if local_raw is not None:
        local_segs = [
            str(int(seg)) if seg.isdigit() else seg.lower()
            for seg in re.split(r"[-_.]", local_raw)
        ]
        parts.append("+" + ".".join(local_segs))

    return "".join(parts)


def parse_targets(raw_targets: Sequence[str] | None) -> tuple[WheelTarget, ...]:
    """Resolve ``--targets`` values (comma-separated or repeated) in declared order."""
    if not raw_targets:
        return TARGETS
    selected: list[WheelTarget] = []
    seen: set[str] = set()
    for entry in raw_targets:
        for item in entry.split(","):
            key = item.strip()
            if not key:
                continue
            if key == "all":
                return TARGETS
            target = TARGETS_BY_KEY.get(key)
            if target is None:
                valid = ", ".join(TARGETS_BY_KEY)
                raise ValueError(f"Unknown target {key!r}; expected one of: {valid}")
            if key not in seen:
                seen.add(key)
                selected.append(target)
    if not selected:
        return TARGETS
    return tuple(selected)


def record_digest(data: bytes) -> str:
    """PEP 427 ``sha256=<urlsafe-base64-no-padding>`` digest for ``RECORD``."""
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={encoded}"


def build_metadata(version: str) -> bytes:
    """Construct PEP 427 / Core Metadata 2.1 ``METADATA`` contents."""
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {DIST_NAME}",
        f"Version: {version}",
        "Summary: Native Go daemon (wgsextractd) for WGS Extract",
        "License: GPL-3.0-or-later",
        "Requires-Python: >=3.10",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def build_wheel_file(target: WheelTarget) -> bytes:
    """Construct PEP 427 ``WHEEL`` metadata with expanded ``Tag:`` headers."""
    lines = [
        "Wheel-Version: 1.0",
        "Generator: build_daemon_wheels.py",
        "Root-Is-Purelib: false",
        *(f"Tag: py3-none-{tag}" for tag in target.expanded_platform_tags),
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def build_record(entries: Sequence[tuple[str, bytes]], record_arcname: str) -> bytes:
    """Construct PEP 427 ``RECORD`` CSV with SHA-256 hashes and byte sizes."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for arcname, data in entries:
        writer.writerow([arcname, record_digest(data), str(len(data))])
    writer.writerow([record_arcname, "", ""])
    return buffer.getvalue().encode("utf-8")


def _make_zip_info(arcname: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=arcname, date_time=ZIP_FIXED_TIMESTAMP)
    info.create_system = 3  # Unix so POSIX permissions are preserved
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (stat.S_IFREG | mode) << 16
    return info


def cross_compile_daemon(
    target: WheelTarget,
    output_binary: Path,
    *,
    daemon_dir: Path = DEFAULT_DAEMON_DIR,
    go_bin: str = "go",
    version: str,
) -> None:
    """Cross-compile ``daemon/cmd/wgsextractd`` for ``target``."""
    env = dict(os.environ)
    env["CGO_ENABLED"] = "0"
    env["GOOS"] = target.goos
    env["GOARCH"] = target.goarch
    cmd = [
        go_bin,
        "build",
        "-trimpath",
        f"-ldflags=-s -w -X main.releaseVersion={normalize_wheel_version(version)}",
        "-o",
        str(output_binary),
        "./cmd/wgsextractd",
    ]
    subprocess.run(cmd, cwd=daemon_dir, env=env, check=True)


def package_wheel(
    target: WheelTarget,
    binary_data: bytes,
    version: str,
    out_dir: Path,
    *,
    repo_root: Path = ROOT,
) -> Path:
    """Package ``binary_data`` into a PEP 427 wheel inside ``out_dir``."""
    wheel_version = normalize_wheel_version(version)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = f"{DIST_PREFIX}-{wheel_version}-py3-none-{target.platform_tag}.whl"
    wheel_path = out_dir / wheel_name

    data_dir = f"{DIST_PREFIX}-{wheel_version}.data"
    dist_info = f"{DIST_PREFIX}-{wheel_version}.dist-info"

    script_arcname = f"{data_dir}/scripts/{target.binary_name}"
    metadata_arcname = f"{dist_info}/METADATA"
    wheel_arcname = f"{dist_info}/WHEEL"
    record_arcname = f"{dist_info}/RECORD"

    files_with_modes: list[tuple[str, bytes, int]] = [
        (script_arcname, binary_data, 0o755),
        (metadata_arcname, build_metadata(wheel_version), 0o644),
        (wheel_arcname, build_wheel_file(target), 0o644),
    ]
    for license_name in ("LICENSE", "NOTICE"):
        license_path = repo_root / license_name
        if license_path.is_file():
            files_with_modes.append(
                (f"{dist_info}/{license_name}", license_path.read_bytes(), 0o644)
            )

    record_bytes = build_record(
        [(arcname, data) for arcname, data, _ in files_with_modes],
        record_arcname,
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=".wgsextract-wheel-", suffix=".whl.tmp", dir=out_dir
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(
            tmp_path, mode="w", compression=zipfile.ZIP_DEFLATED
        ) as zf:
            for arcname, data, mode in files_with_modes:
                zf.writestr(_make_zip_info(arcname, mode), data)
            zf.writestr(_make_zip_info(record_arcname, 0o644), record_bytes)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, wheel_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return wheel_path


def extract_macho_min_macos(binary_data: bytes) -> tuple[int, int, int]:
    """Return ``(major, minor, patch)`` macOS deployment target from a 64-bit Mach-O binary."""
    if len(binary_data) < 32 or binary_data[:4] != b"\xcf\xfa\xed\xfe":
        raise ValueError("expected 64-bit little-endian Mach-O header")
    ncmds, sizeofcmds = struct.unpack_from("<II", binary_data, 16)
    end_cmds = 32 + sizeofcmds
    if end_cmds > len(binary_data):
        raise ValueError("Mach-O load commands extend past end of binary")
    offset = 32
    for _ in range(ncmds):
        if offset + 8 > end_cmds:
            raise ValueError("truncated Mach-O load command header")
        cmd, cmdsize = struct.unpack_from("<II", binary_data, offset)
        if cmdsize < 8 or offset + cmdsize > end_cmds:
            raise ValueError(f"invalid Mach-O load command size {cmdsize}")
        if cmd == _LC_BUILD_VERSION and cmdsize >= 24:
            platform, minos, _sdk, _ntools = struct.unpack_from(
                "<IIII", binary_data, offset + 8
            )
            if platform != _MACHO_PLATFORM_MACOS:
                raise ValueError(
                    f"Mach-O LC_BUILD_VERSION platform {platform} != macOS ({_MACHO_PLATFORM_MACOS})"
                )
            return ((minos >> 16) & 0xFFFF, (minos >> 8) & 0xFF, minos & 0xFF)
        if cmd == _LC_VERSION_MIN_MACOSX and cmdsize >= 16:
            ver, _sdk = struct.unpack_from("<II", binary_data, offset + 8)
            return ((ver >> 16) & 0xFFFF, (ver >> 8) & 0xFF, ver & 0xFF)
        offset += cmdsize
    raise ValueError(
        "Mach-O binary is missing LC_BUILD_VERSION / LC_VERSION_MIN_MACOSX"
    )


def verify_binary_header(target: WheelTarget, binary_data: bytes) -> None:
    """Verify the executable header matches the target OS, CPU arch, and deployment floor."""
    if target.goos == "linux":
        if len(binary_data) < 20 or binary_data[:4] != b"\x7fELF":
            raise ValueError(f"{target.key}: expected ELF binary header")
        if binary_data[4] != 2 or binary_data[5] != 1:
            raise ValueError(f"{target.key}: expected 64-bit little-endian ELF binary")
        (e_machine,) = struct.unpack_from("<H", binary_data, 18)
        expected_elf = {"amd64": 0x3E, "arm64": 0xB7}[target.goarch]
        if e_machine != expected_elf:
            raise ValueError(
                f"{target.key}: ELF e_machine 0x{e_machine:x} != 0x{expected_elf:x}"
            )
        return

    if target.goos == "darwin":
        if len(binary_data) < 32 or binary_data[:4] != b"\xcf\xfa\xed\xfe":
            raise ValueError(f"{target.key}: expected 64-bit Mach-O binary header")
        (cputype,) = struct.unpack_from("<I", binary_data, 4)
        expected_macho = {"amd64": 0x01000007, "arm64": 0x0100000C}[target.goarch]
        if cputype != expected_macho:
            raise ValueError(
                f"{target.key}: Mach-O cputype 0x{cputype:x} != 0x{expected_macho:x}"
            )
        tag_match = _MACOS_TAG_RE.match(target.platform_tag)
        if tag_match is None:
            raise ValueError(
                f"{target.key}: unexpected macOS platform tag {target.platform_tag!r}"
            )
        tag_floor = (int(tag_match.group(1)), int(tag_match.group(2)))
        bin_major, bin_minor, bin_patch = extract_macho_min_macos(binary_data)
        if (bin_major, bin_minor) > tag_floor:
            raise ValueError(
                f"{target.key}: Mach-O minimum macOS {bin_major}.{bin_minor}.{bin_patch} "
                f"exceeds wheel tag floor {tag_floor[0]}.{tag_floor[1]} "
                f"({target.platform_tag})"
            )
        return

    if target.goos == "windows":
        if len(binary_data) < 0x40 or binary_data[:2] != b"MZ":
            raise ValueError(f"{target.key}: expected Windows PE/MZ header")
        (pe_offset,) = struct.unpack_from("<I", binary_data, 0x3C)
        if (
            pe_offset + 6 > len(binary_data)
            or binary_data[pe_offset : pe_offset + 4] != b"PE\x00\x00"
        ):
            raise ValueError(f"{target.key}: missing PE signature")
        (machine,) = struct.unpack_from("<H", binary_data, pe_offset + 4)
        expected_pe = {"amd64": 0x8664, "arm64": 0xAA64}[target.goarch]
        if machine != expected_pe:
            raise ValueError(
                f"{target.key}: PE machine 0x{machine:x} != 0x{expected_pe:x}"
            )
        return

    raise ValueError(f"Unsupported target OS {target.goos!r}")


def _verify_wheel_filename_independent(
    wheel_name: str, expected_version: str, target: WheelTarget
) -> None:
    """Verify wheel filename with ``packaging.utils.parse_wheel_filename`` when installed."""
    try:
        from packaging.utils import parse_wheel_filename
    except ImportError:
        return
    parsed_name, parsed_version, _build, parsed_tags = parse_wheel_filename(wheel_name)
    if parsed_name != DIST_NAME:
        raise ValueError(
            f"{wheel_name}: parsed distribution {parsed_name!r} != {DIST_NAME!r}"
        )
    if str(parsed_version) != expected_version:
        raise ValueError(
            f"{wheel_name}: parsed PEP 440 version {str(parsed_version)!r} "
            f"!= {expected_version!r}"
        )
    got_tags = {str(tag) for tag in parsed_tags}
    want_tags = {f"py3-none-{tag}" for tag in target.expanded_platform_tags}
    if got_tags != want_tags:
        raise ValueError(
            f"{wheel_name}: parsed tags {sorted(got_tags)!r} != {sorted(want_tags)!r}"
        )


def verify_wheel(wheel_path: Path, target: WheelTarget, version: str) -> None:
    """Verify PEP 427 wheel layout, metadata, tags, POSIX mode, RECORD, and binary."""
    wheel_version = normalize_wheel_version(version)
    expected_name = f"{DIST_PREFIX}-{wheel_version}-py3-none-{target.platform_tag}.whl"
    if wheel_path.name != expected_name:
        raise ValueError(
            f"Wheel filename {wheel_path.name!r} != expected {expected_name!r}"
        )
    _verify_wheel_filename_independent(wheel_path.name, wheel_version, target)

    data_dir = f"{DIST_PREFIX}-{wheel_version}.data"
    dist_info = f"{DIST_PREFIX}-{wheel_version}.dist-info"
    script_arcname = f"{data_dir}/scripts/{target.binary_name}"
    metadata_arcname = f"{dist_info}/METADATA"
    wheel_arcname = f"{dist_info}/WHEEL"
    record_arcname = f"{dist_info}/RECORD"

    with zipfile.ZipFile(wheel_path, mode="r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"{wheel_path.name}: corrupt zip entry {bad_member!r}")

        names = zf.namelist()
        if len(names) != len(set(names)):
            raise ValueError(f"{wheel_path.name}: duplicate entries in wheel archive")
        for name in names:
            if name.startswith("/") or ".." in Path(name).parts:
                raise ValueError(f"{wheel_path.name}: unsafe zip path {name!r}")

        for required in (
            script_arcname,
            metadata_arcname,
            wheel_arcname,
            record_arcname,
        ):
            if required not in names:
                raise ValueError(
                    f"{wheel_path.name}: missing required entry {required!r}"
                )

        if names[-1] != record_arcname:
            raise ValueError(
                f"{wheel_path.name}: RECORD must be the final entry in the wheel"
            )

        script_info = zf.getinfo(script_arcname)
        unix_mode = script_info.external_attr >> 16
        if not stat.S_ISREG(unix_mode) or (unix_mode & 0o777) != 0o755:
            raise ValueError(
                f"{wheel_path.name}: script {script_arcname!r} mode is "
                f"{oct(unix_mode)}, expected regular file 0o755"
            )
        if script_info.create_system != 3:
            raise ValueError(
                f"{wheel_path.name}: script {script_arcname!r} create_system="
                f"{script_info.create_system}, expected 3 (Unix)"
            )

        binary_data = zf.read(script_arcname)
        verify_binary_header(target, binary_data)

        metadata_text = zf.read(metadata_arcname).decode("utf-8")
        if f"Name: {DIST_NAME}\n" not in metadata_text:
            raise ValueError(f"{wheel_path.name}: METADATA missing Name: {DIST_NAME}")
        if f"Version: {wheel_version}\n" not in metadata_text:
            raise ValueError(
                f"{wheel_path.name}: METADATA missing Version: {wheel_version}"
            )

        wheel_text = zf.read(wheel_arcname).decode("utf-8")
        wheel_lines = wheel_text.splitlines()
        if "Wheel-Version: 1.0" not in wheel_lines:
            raise ValueError(f"{wheel_path.name}: WHEEL missing Wheel-Version: 1.0")
        if "Root-Is-Purelib: false" not in wheel_lines:
            raise ValueError(f"{wheel_path.name}: WHEEL missing Root-Is-Purelib: false")
        got_tags = [
            line.removeprefix("Tag: ")
            for line in wheel_lines
            if line.startswith("Tag: ")
        ]
        want_tags = [f"py3-none-{tag}" for tag in target.expanded_platform_tags]
        if got_tags != want_tags:
            raise ValueError(
                f"{wheel_path.name}: WHEEL tags {got_tags!r} != expected {want_tags!r}"
            )

        record_text = zf.read(record_arcname).decode("utf-8")
        rows = list(csv.reader(io.StringIO(record_text)))
        recorded: dict[str, tuple[str, str]] = {}
        for row in rows:
            if len(row) != 3:
                raise ValueError(f"{wheel_path.name}: malformed RECORD row {row!r}")
            arcname, digest, size_str = row
            if arcname in recorded:
                raise ValueError(
                    f"{wheel_path.name}: duplicate RECORD entry {arcname!r}"
                )
            recorded[arcname] = (digest, size_str)

        if set(recorded) != set(names):
            missing = sorted(set(names) - set(recorded))
            extra = sorted(set(recorded) - set(names))
            raise ValueError(
                f"{wheel_path.name}: RECORD mismatch (missing={missing}, extra={extra})"
            )

        if recorded[record_arcname] != ("", ""):
            raise ValueError(
                f"{wheel_path.name}: RECORD self-entry must have empty hash and size"
            )

        for name in names:
            if name == record_arcname:
                continue
            payload = zf.read(name)
            got_digest, got_size = recorded[name]
            want_digest = record_digest(payload)
            want_size = str(len(payload))
            if got_digest != want_digest or got_size != want_size:
                raise ValueError(
                    f"{wheel_path.name}: RECORD mismatch for {name!r}: "
                    f"got ({got_digest!r}, {got_size!r}), "
                    f"want ({want_digest!r}, {want_size!r})"
                )


def build_wheels(
    targets: Sequence[WheelTarget],
    *,
    version: str,
    out_dir: Path,
    verify: bool = False,
    daemon_dir: Path = DEFAULT_DAEMON_DIR,
    go_bin: str = "go",
    repo_root: Path = ROOT,
) -> list[BuiltWheel]:
    """Cross-build and package wheels for each target in ``targets``."""
    results: list[BuiltWheel] = []
    with tempfile.TemporaryDirectory(prefix="wgsextractd-wheels-") as stage_raw:
        stage_dir = Path(stage_raw)
        for target in targets:
            started = time.monotonic()
            binary_out = (
                stage_dir / f"{target.goos}_{target.goarch}" / target.binary_name
            )
            binary_out.parent.mkdir(parents=True, exist_ok=True)
            cross_compile_daemon(
                target,
                binary_out,
                daemon_dir=daemon_dir,
                go_bin=go_bin,
                version=version,
            )
            binary_data = binary_out.read_bytes()
            wheel_path = package_wheel(
                target,
                binary_data,
                version,
                out_dir,
                repo_root=repo_root,
            )
            if verify:
                verify_wheel(wheel_path, target, version)
            elapsed = time.monotonic() - started
            results.append(
                BuiltWheel(
                    target=target,
                    wheel_path=wheel_path,
                    binary_bytes=len(binary_data),
                    wheel_bytes=wheel_path.stat().st_size,
                    elapsed_seconds=elapsed,
                )
            )
    return results


def _format_mib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MiB"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Cross-build wgsextractd and package 6-platform PEP 427 Python wheels."
        )
    )
    parser.add_argument(
        "--targets",
        action="append",
        help=(
            "Target(s) to build as os/arch (comma-separated or repeated), "
            f"or 'all'. Supported: {', '.join(TARGETS_BY_KEY)}."
        ),
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Wheel version (defaults to [project].version in pyproject.toml).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output directory for built .whl files (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify PEP 427 layout, RECORD SHA-256 digests, POSIX 0o755 mode, and binary headers.",
    )
    parser.add_argument(
        "--daemon-dir",
        type=Path,
        default=DEFAULT_DAEMON_DIR,
        help="Path to the Go daemon module directory (default: daemon/).",
    )
    parser.add_argument(
        "--go-bin",
        default="go",
        help="Go compiler executable to invoke (default: go).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    version = args.version if args.version is not None else read_project_version()
    normalize_wheel_version(version)
    targets = parse_targets(args.targets)
    started = time.monotonic()
    built = build_wheels(
        targets,
        version=version,
        out_dir=args.out_dir,
        verify=args.verify,
        daemon_dir=args.daemon_dir,
        go_bin=args.go_bin,
    )
    total_elapsed = time.monotonic() - started
    for item in built:
        status = "verified" if args.verify else "built"
        print(
            f"[{status}] {item.target.key:14s} "
            f"{item.wheel_path.name} "
            f"(binary={_format_mib(item.binary_bytes)}, "
            f"wheel={_format_mib(item.wheel_bytes)}, "
            f"{item.elapsed_seconds:.2f}s)"
        )
    print(
        f"Built {len(built)} wheel(s) for version {version} in {total_elapsed:.2f}s "
        f"-> {args.out_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
