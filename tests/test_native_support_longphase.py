"""The known Linux ARM64 LongPhase package must fail before parsing options."""

import argparse
import json
import platform
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from wgsextract_cli.commands.call import phasing
from wgsextract_cli.core import (
    dependencies,
    native_support,
    optional_tools,
    pixi_tools,
)
from wgsextract_cli.core.dependency_checks import get_tool_version, verify_dependencies
from wgsextract_cli.core.errors import WGSExtractError

REASON = (
    "LongPhase 2.1.1 build h02b7777_0 is unavailable on Linux ARM64: its option "
    "parser loops indefinitely. Use --phaser whatshap; "
    "see https://github.com/WGSExtract/wgsextract-cli/issues/2971."
)


def install_longphase(tmp_path: Path, version: str, build: str) -> Path:
    prefix = tmp_path / "phasing"
    executable = prefix / "bin" / "longphase"
    executable.parent.mkdir(parents=True)
    executable.touch()
    metadata = prefix / "conda-meta" / f"longphase-{version}-{build}.json"
    metadata.parent.mkdir()
    metadata.write_text(
        json.dumps(
            {
                "name": "longphase",
                "version": version,
                "build": build,
                "subdir": "linux-aarch64",
            }
        ),
        encoding="utf-8",
    )
    return executable


@pytest.fixture
def broken_longphase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable = install_longphase(tmp_path, "2.1.1", "h02b7777_0")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: str(executable))
    monkeypatch.setattr(phasing, "get_tool_path", dependencies.get_tool_path)


@pytest.mark.parametrize("reads_platform", ["ont", "pacbio"])
def test_2971_default_long_read_phaser_refuses_broken_longphase(
    broken_longphase: None, reads_platform: str
) -> None:
    with pytest.raises(WGSExtractError) as error:
        phasing.choose_phaser(None, reads_platform)
    assert str(error.value) == REASON


def test_2971_broken_longphase_does_not_skip_whatshap_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = install_longphase(tmp_path, "2.1.1", "h02b7777_0")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: str(executable))
    monkeypatch.setattr(phasing, "get_tool_path", dependencies.get_tool_path)
    checked: list[str] = []
    monkeypatch.setattr(phasing, "verify_dependencies", checked.extend)

    phasing.require_a_phaser(None)
    assert checked == ["whatshap"]


@pytest.mark.parametrize(
    ("build", "phasers"), [("h02b7777_0", ["whatshap"]), ("h02b7777_1", [])]
)
def test_2971_tool_needs_match_the_default_phaser_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: str, phasers: list[str]
) -> None:
    executable = install_longphase(tmp_path, "2.1.1", build)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: str(executable))

    args = argparse.Namespace(phaser=None)
    assert optional_tools.command_tools("call phase", args, (), ()) == phasers


@pytest.mark.parametrize(
    "launcher",
    [
        "path",
        "pixi",
        pytest.param(
            "symlink",
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink"),
        ),
    ],
)
def test_2971_broken_longphase_fails_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str
) -> None:
    executable = install_longphase(tmp_path, "2.1.1", "h02b7777_0")
    command = str(executable)
    if launcher == "pixi":
        command = "pixi run -e phasing longphase"
    elif launcher == "symlink":
        link = tmp_path / "bin" / "longphase"
        link.parent.mkdir()
        link.symlink_to(executable)
        command = str(link)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: command)
    monkeypatch.setattr(
        pixi_tools, "pixi_env_prefix", lambda _env: executable.parent.parent
    )

    assert native_support.tool_unsupported_reason("longphase") == REASON
    assert get_tool_version("longphase") == f"Error: {REASON}"
    with pytest.raises(WGSExtractError) as error:
        verify_dependencies(["longphase"])
    assert str(error.value) == REASON


@pytest.mark.parametrize(
    ("system", "machine", "version", "build"),
    [
        ("linux", "x86_64", "2.1.1", "h02b7777_0"),
        ("darwin", "arm64", "2.1.1", "h02b7777_0"),
        ("linux", "aarch64", "2.1.1", "h02b7777_1"),
        ("linux", "aarch64", "2.1.2", "h02b7777_0"),
    ],
)
def test_2971_other_platforms_and_corrected_builds_are_not_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    machine: str,
    version: str,
    build: str,
) -> None:
    executable = install_longphase(tmp_path, version, build)
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: str(executable))

    assert native_support.tool_unsupported_reason("longphase") is None


def test_2971_scientific_tool_marker_reports_the_native_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import conftest

    monkeypatch.setattr(native_support, "tool_unsupported_reason", lambda _tool: REASON)
    item = cast(
        pytest.Item,
        SimpleNamespace(
            iter_markers=lambda _name: [pytest.mark.needs_tools("longphase").mark],
            session=SimpleNamespace(config=SimpleNamespace(stash={})),
        ),
    )

    with pytest.raises(pytest.skip.Exception) as skipped:
        conftest._check_needs_tools(item)
    assert skipped.value.msg == REASON


@pytest.mark.parametrize("metadata", [None, "invalid JSON", "[]"])
def test_2971_unknown_longphase_build_is_not_assumed_broken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: str | None
) -> None:
    executable = install_longphase(tmp_path, "2.1.1", "h02b7777_0")
    record = executable.parent.parent / "conda-meta" / "longphase-2.1.1-h02b7777_0.json"
    if metadata is None:
        record.unlink()
    else:
        record.write_text(metadata, encoding="utf-8")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(dependencies, "get_tool_path", lambda _tool: str(executable))

    assert native_support.tool_unsupported_reason("longphase") is None
