"""packaging/macos-aligners/pin.py pins only the aligners it is asked to."""

import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from wgsextract_cli.core._mac_aligner_paths import MAC_PACKAGES

ROOT = Path(__file__).parents[1]
MANIFEST = (
    "[target.osx-arm64.dependencies]\n"
    'wgse-mimalloc = "*"\n'
    "# macos-aligners-begin\n"
    'wgse-bwa = { url = "old", sha256 = "old" }\n'
    "# macos-aligners-end\n"
    "[target.win-64.dependencies]\n"
    'wgse-bwa = "*"\n'
)


@pytest.fixture
def pin_tool() -> ModuleType:
    script = ROOT / "packaging/macos-aligners/pin.py"
    spec = importlib.util.spec_from_file_location("macos_aligners_pin", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _packages(*tools: str, digest: str = "1" * 64) -> dict[str, dict[str, str]]:
    return {
        f"{tool}-1.2.3-osxarm64_wgse_0.conda": {"url": f"new/{tool}", "sha256": digest}
        for tool in tools
    }


def _run(module, monkeypatch, *argv) -> None:
    monkeypatch.setattr(module, "release_packages", lambda _: _packages(*MAC_PACKAGES))
    monkeypatch.setattr("sys.argv", ["pin.py", *map(str, argv)])
    module.main()


def test_each_tool_is_pinned_on_its_own(tmp_path, monkeypatch, pin_tool):
    manifest = tmp_path / "pixi.toml"
    manifest.write_text(MANIFEST, encoding="utf-8")

    def pins() -> dict[str, dict[str, str]]:
        document = tomllib.loads(manifest.read_text(encoding="utf-8"))["target"]
        assert document["win-64"]["dependencies"] == {"wgse-bwa": "*"}
        mac = document["osx-arm64"]["dependencies"]
        assert mac.pop("wgse-mimalloc") == "*"
        return mac

    release = ("macos-aligners-19", "--manifest", manifest)
    _run(pin_tool, monkeypatch, *release, "wgse-minimap2")
    assert {tool: pin["url"] for tool, pin in pins().items()} == {
        "wgse-bwa": "old",
        "wgse-minimap2": "new/wgse-minimap2",
    }
    _run(pin_tool, monkeypatch, *release, "wgse-bwa")
    assert pins()["wgse-bwa"] == {"url": "new/wgse-bwa", "sha256": "1" * 64}


def test_bwa_mem2_and_local_packages_stay_out_of_the_default_install(
    tmp_path, monkeypatch, pin_tool, capsys
):
    # wgse-bwa-mem2 would change which records --aligner auto writes.
    with pytest.raises(SystemExit):
        _run(pin_tool, monkeypatch, "macos-aligners-19", "wgse-bwa-mem2")
    assert "invalid choice" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        _run(pin_tool, monkeypatch, tmp_path, "wgse-bwa")
    assert "pass --manifest with a copy" in capsys.readouterr().err

    pixi = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    pins = pixi["feature"]["bio-tools"]["target"]["osx-arm64"]["dependencies"]
    aligners = {tool for tool in pins if tool != "wgse-mimalloc"}
    assert aligners <= set(MAC_PACKAGES)
    assert all("/macos-aligners-" in pins[tool]["url"] for tool in aligners)


@pytest.mark.parametrize(
    ("packages", "problem"),
    [
        ({}, "Expected one conda package"),
        (
            _packages("wgse-bwa") | {"wgse-bwa-1.2.4-osxarm64_wgse_0.conda": {}},
            "Expected one conda package",
        ),
        (_packages("wgse-bwa", digest=""), "no SHA-256 digest"),
    ],
)
def test_an_ambiguous_or_unverified_package_is_refused(pin_tool, packages, problem):
    with pytest.raises(SystemExit, match=problem):
        pin_tool.pin(MANIFEST, packages, ["wgse-bwa"])
