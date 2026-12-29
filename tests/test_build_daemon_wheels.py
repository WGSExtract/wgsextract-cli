"""Focused regressions for ``scripts/build_daemon_wheels.py``."""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path

import pytest
from packaging.utils import parse_wheel_filename

from scripts import build_daemon_wheels as wheels


def _make_macho64_with_build_version(
    cputype: int, major: int, minor: int, patch: int = 0
) -> bytes:
    """Build a minimal 64-bit little-endian Mach-O header with LC_BUILD_VERSION."""
    minos = (major << 16) | (minor << 8) | patch
    # LC_BUILD_VERSION (0x32), cmdsize=24, platform=1 (PLATFORM_MACOS), minos, sdk, ntools=0
    load_cmd = struct.pack("<IIIIII", 0x32, 24, 1, minos, minos, 0)
    # 32-byte mach_header_64: magic, cputype, cpusubtype, filetype, ncmds, sizeofcmds, flags, reserved
    header = struct.pack(
        "<IIIIIIII",
        0xFEEDFACF,
        cputype,
        0,
        2,
        1,
        len(load_cmd),
        0,
        0,
    )
    return header + load_cmd


def test_macos_wheel_targets_match_go_127_deployment_floor() -> None:
    assert wheels.TARGETS_BY_KEY["darwin/amd64"].platform_tag == "macosx_13_0_x86_64"
    assert wheels.TARGETS_BY_KEY["darwin/arm64"].platform_tag == "macosx_13_0_arm64"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.16.1", "0.16.1"),
        ("1.2+local", "1.2+local"),
        ("1.2+Local-Build.01", "1.2+local.build.1"),
        ("v1.2.0-rc.1", "1.2.0rc1"),
        ("1!2.3.post1.dev2", "1!2.3.post1.dev2"),
    ],
)
def test_normalize_wheel_version_produces_canonical_pep440(
    raw: str, expected: str
) -> None:
    assert wheels.normalize_wheel_version(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "abc", "1.2..3", "1.2_local", "1.2/3"])
def test_normalize_wheel_version_rejects_non_pep440(bad: str) -> None:
    with pytest.raises(ValueError, match="PEP 440"):
        wheels.normalize_wheel_version(bad)


def test_package_and_verify_wheel_uses_canonical_version_for_local_override(
    tmp_path: Path,
) -> None:
    for key, cputype in (("darwin/amd64", 0x01000007), ("darwin/arm64", 0x0100000C)):
        target = wheels.TARGETS_BY_KEY[key]
        macho = _make_macho64_with_build_version(cputype, 13, 0, 0)
        wheel_path = wheels.package_wheel(
            target, macho, "1.2+Local_1", tmp_path, repo_root=tmp_path
        )
        wheels.verify_wheel(wheel_path, target, "1.2+Local_1")

        dist, ver, _build, tags = parse_wheel_filename(wheel_path.name)
        assert dist == "wgsextract-daemon"
        assert str(ver) == "1.2+local.1"
        assert {str(tag) for tag in tags} == {f"py3-none-{target.platform_tag}"}

        with zipfile.ZipFile(wheel_path) as zf:
            metadata = zf.read(
                "wgsextract_daemon-1.2+local.1.dist-info/METADATA"
            ).decode("utf-8")
        assert "Version: 1.2+local.1\n" in metadata


def test_verify_binary_header_rejects_macos_deployment_target_above_tag() -> None:
    for key, cputype in (("darwin/amd64", 0x01000007), ("darwin/arm64", 0x0100000C)):
        target = wheels.TARGETS_BY_KEY[key]
        too_new = _make_macho64_with_build_version(cputype, 14, 0, 0)
        with pytest.raises(ValueError, match="14.0.0"):
            wheels.verify_binary_header(target, too_new)


def test_cross_compile_daemon_embeds_release_version(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(wheels.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    wheels.cross_compile_daemon(
        wheels.TARGETS_BY_KEY["linux/amd64"],
        tmp_path / "wgsextractd",
        daemon_dir=tmp_path,
        version="v0.17.2",
    )
    ((args, kwargs),) = calls
    assert "-ldflags=-s -w -X main.releaseVersion=0.17.2" in args[0]
    assert kwargs["cwd"] == tmp_path
    assert kwargs["env"]["CGO_ENABLED"] == "0"


def test_package_wheel_cleans_temporary_archive_on_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(zipfile.ZipFile, "writestr", interrupt)
    with pytest.raises(KeyboardInterrupt):
        wheels.package_wheel(
            wheels.TARGETS_BY_KEY["linux/amd64"],
            b"binary",
            "1.2.3",
            tmp_path,
            repo_root=tmp_path,
        )
    assert list(tmp_path.glob(".wgsextract-wheel-*")) == []
