"""DeepVariant on native Windows: the optional wgse-deepvariant package (#1120)."""

import platform
import subprocess
import sys
from pathlib import Path

import pytest

from wgsextract_cli.api._platform_support import verify_platform_support
from wgsextract_cli.api._specs.call_variants import VcfDeepvariantParams
from wgsextract_cli.commands.call import deepvariant
from wgsextract_cli.commands.call.deepvariant_pipeline import stages
from wgsextract_cli.core import (
    native_deepvariant,
    process_registry,
    tool_catalog,
    windows_arm64,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError

PARAMS = VcfDeepvariantParams(input=Path("s.bam"))


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Windows x64; the list holds wgse-deepvariant's path while it's on PATH."""
    on_path: list[str] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(platform, "machine", lambda: "AMD64")
    # The product asks Windows itself too, which on an ARM64 host says so.
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)
    monkeypatch.setattr("shutil.which", lambda name: next(iter(on_path), None))
    monkeypatch.setattr(
        "wgsextract_cli.core.pixi_tools.pixi_env_prefix", lambda name: tmp_path / name
    )
    for setting in ("deepvariant_native", "deepvariant_weights"):
        monkeypatch.setitem(settings, setting, None)
    return on_path


def _report_version(
    monkeypatch: pytest.MonkeyPatch, version: str, banner: str = ""
) -> None:
    """Answer the build's --version, which this host can't run."""

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert command[1:] == ["--version"]
        text = f"wgse-deepvariant {version} (DeepVariant 1.10.0)\n{banner}\n"
        return subprocess.CompletedProcess(command, 0, text, "")

    monkeypatch.setattr(process_registry, "run_captured_pipes", run)


def test_1120_windows_refuses_deepvariant_without_the_package(
    windows: list[str],
) -> None:
    with pytest.raises(WGSExtractError) as error:
        verify_platform_support(PARAMS)
    message = str(error.value)
    assert message.startswith("DeepVariant is not supported on Windows without")
    assert "use this feature on Linux or macOS" in message
    assert "tools model deepvariant" in message


def test_1120_windows_hint_says_the_package_is_unreleased() -> None:
    hint = native_deepvariant.WINDOWS_INSTALL_HINT
    assert "has not been released yet" in hint
    assert "build it" in hint
    assert "packaging/windows/recipes/wgse-deepvariant" in hint
    assert "install the optional" not in hint
    tools_hint = tool_catalog.INSTALL_HINTS["wgse-deepvariant"]
    assert "has not been released yet" in tools_hint


@pytest.mark.parametrize("detected", ["pacbio", "clr"])
def test_1120_windows_refuses_detected_pacbio_reads(
    windows: list[str], detected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows.append(r"C:\dv\wgse-deepvariant.exe")
    _report_version(monkeypatch, "0.4.1")
    with pytest.raises(WGSExtractError, match="PacBio.*short-read"):
        deepvariant._model_type(PARAMS, platform=detected)
    assert deepvariant._model_type(PARAMS, platform="illumina") == "WGS"


def test_1120_windows_uses_the_installed_package(windows: list[str]) -> None:
    windows.append(r"C:\dv\wgse-deepvariant.exe")
    verify_platform_support(PARAMS)
    assert native_deepvariant.installed() == windows[0]


def test_1120_windows_finds_the_package_in_its_pixi_environment(
    windows: list[str], tmp_path: Path
) -> None:
    prefix = tmp_path / "deepvariant"
    binary = prefix / "Library" / "bin" / "wgse-deepvariant.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"")
    binary.chmod(0o755)
    assert native_deepvariant.installed() is None  # an unfinished install
    (prefix / "conda-meta").mkdir()
    (prefix / "conda-meta" / "pixi").write_bytes(b"")
    assert native_deepvariant.installed() == str(binary)


def test_1120_windows_honours_deepvariant_native_off(
    windows: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    windows.append(r"C:\dv\wgse-deepvariant.exe")
    monkeypatch.setitem(settings, "deepvariant_native", "off")
    with pytest.raises(WGSExtractError, match='deepvariant_native = "off"'):
        verify_platform_support(PARAMS)


def test_1120_windows_arm64_stays_refused(
    windows: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    windows.append(r"C:\dv\wgse-deepvariant.exe")
    monkeypatch.setattr(platform, "machine", lambda: "ARM64")
    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0xAA64)
    assert native_deepvariant.installed() is None
    assert not tool_catalog.HOST_ONLY_TOOLS["wgse-deepvariant"]()


def test_1120_windows_package_without_weights_says_how_to_convert_them(
    windows: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    banner = (
        "native port — x86_64, Windows (call_variants: ONNX Runtime 1.31.1, CPU only)"
    )
    _report_version(monkeypatch, "0.4.1", banner)
    with pytest.raises(WGSExtractError, match="isn't set.*tools model deepvariant"):
        native_deepvariant.require("wgse-deepvariant.exe")
    native = native_deepvariant.require("wgse-deepvariant.exe", weights=False)
    assert not native.cuda


def test_1120_windows_refuses_builds_older_than_its_first(
    windows: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _report_version(monkeypatch, "0.4.0")
    with pytest.raises(WGSExtractError, match="0.4.0 is too old; 0.4.1 or later"):
        native_deepvariant.require("wgse-deepvariant.exe", weights=False)


@pytest.mark.parametrize(
    ("model", "checkpoint"),
    [("ONT_R104", None), ("PACBIO", None), ("WES", None), ("WGS", "mine.ckpt")],
)
def test_1120_windows_refuses_models_it_isnt_qualified_for(
    windows: list[str], model: str, checkpoint: str | None
) -> None:
    with pytest.raises(WGSExtractError, match="isn't qualified on Windows.*WSL2"):
        deepvariant._native_model("wgse-deepvariant.exe", model, checkpoint)


def test_1120_windows_runs_the_planned_stage_without_a_shell(
    windows: list[str],
) -> None:
    command = (
        r"'C:\My tools\wgse-deepvariant.exe' make_examples "
        r"'--reads=D:/Ann'\''s data/s 1.bam' --haploid_contigs="
    )
    assert stages._stage_argv(command, image=False) == [
        r"C:\My tools\wgse-deepvariant.exe",
        "make_examples",
        "--reads=D:/Ann's data/s 1.bam",
        "--haploid_contigs=",
    ]


@pytest.mark.parametrize("system", ["linux", "darwin"])
def test_1120_other_systems_keep_the_shell(
    system: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", system)
    assert stages._stage_argv("a | b", image=False) == ["/bin/bash", "-c", "a | b"]
