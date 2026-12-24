"""Keep GKL pins in GATK, including a GKL-only tool release."""

import importlib.util
import tomllib
from pathlib import Path

import pytest


@pytest.mark.parametrize("complete", [True, False])
def test_gkl_release_pin_is_scoped_to_gatk(tmp_path, monkeypatch, complete):
    script = Path(__file__).parents[1] / "packaging/windows/pin.py"
    spec = importlib.util.spec_from_file_location("windows_pin", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = tmp_path / "pixi.toml"
    manifest.write_text(
        "[target.win-64.dependencies]\n# windows-tools-begin\n"
        'bwa = {url = "old", sha256 = "old"}\n# windows-tools-end\n'
        "[feature.gatk.target.win-64.dependencies]\n"
        "# gatk-windows-tools-begin\n# gatk-windows-tools-end\n"
        "[feature.pharmcat.target.win-64.dependencies]\n"
        "# pharmcat-windows-tools-begin\n# pharmcat-windows-tools-end\n",
        encoding="utf-8",
    )
    assets = [
        {
            "name": "gkl-0.8.11-wgse_0.conda",
            "browser_download_url": "https://example.invalid/gkl",
            "digest": "sha256:" + "1" * 64,
        }
    ]
    if complete:
        assets.append(
            {
                "name": "bwa-0.7.19-wgse_0.conda",
                "browser_download_url": "https://example.invalid/bwa",
                "digest": "sha256:" + "2" * 64,
            }
        )
    monkeypatch.setattr(module, "MANIFEST", manifest)
    monkeypatch.setattr(module, "release_assets", lambda _: assets)
    monkeypatch.setattr(module.sys, "argv", ["pin.py", "windows-tools-test"])
    module.main()
    default, rest = manifest.read_text(encoding="utf-8").split(
        "[feature.gatk.target.win-64.dependencies]"
    )
    gatk, pharmcat = rest.split("[feature.pharmcat.target.win-64.dependencies]")
    assert "gkl =" not in default
    assert "gkl =" in gatk and "bwa =" not in gatk
    assert ('url = "old"' in default) == (not complete)
    assert "gkl =" not in pharmcat
    assert ("bwa =" in default) and "bwa =" not in pharmcat


def test_pharmcat_windows_pins_follow_bcftools_and_htslib(tmp_path, monkeypatch):
    script = Path(__file__).parents[1] / "packaging/windows/pin.py"
    spec = importlib.util.spec_from_file_location("windows_pin", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = tmp_path / "pixi.toml"
    manifest.write_text(
        "# windows-tools-begin\n# windows-tools-end\n"
        "# gatk-windows-tools-begin\n# gatk-windows-tools-end\n"
        "[feature.pharmcat.target.win-64.dependencies]\n"
        "# pharmcat-windows-tools-begin\n"
        'bcftools = {url = "old", sha256 = "old"}\n'
        "# pharmcat-windows-tools-end\n",
        encoding="utf-8",
    )
    assets = [
        {
            "name": f"{name}-1.0-wgse_0.conda",
            "browser_download_url": f"https://example.invalid/{name}",
            "digest": "sha256:" + "3" * 64,
        }
        for name in ("bcftools", "htslib", "samtools", "wgse-minimap2", "wgse-bwa-mem3")
    ]
    monkeypatch.setattr(module, "MANIFEST", manifest)
    monkeypatch.setattr(module, "release_assets", lambda _: assets)
    monkeypatch.setattr(module.sys, "argv", ["pin.py", "windows-tools-test"])
    module.main()
    document = tomllib.loads(manifest.read_text(encoding="utf-8"))
    pins = document["feature"]["pharmcat"]["target"]["win-64"]["dependencies"]
    assert sorted(pins) == ["bcftools", "htslib"]
    assert pins["bcftools"]["url"] == "https://example.invalid/bcftools"
    pharmcat = manifest.read_text(encoding="utf-8").split(
        "[feature.pharmcat.target.win-64"
    )[1]
    assert "example.invalid/bcftools" in pharmcat
    assert "example.invalid/htslib" in pharmcat
    assert "samtools" not in pharmcat
    # #1121: full-release re-pins keep the packaged CUDA long-read aligner in
    # the default environment only.
    default = manifest.read_text(encoding="utf-8").split("# gatk-windows-tools-begin")[
        0
    ]
    assert "example.invalid/wgse-minimap2" in default
    assert "wgse-bwa-mem3" not in default
    assert "wgse-minimap2" not in pharmcat


@pytest.mark.parametrize("part", ["resource", "code", "header", "overlay"])
def test_native_manifest_comparison_only_allows_resource_edits(part):
    import struct

    script = Path(__file__).parents[1] / "packaging/windows/windows_manifest.py"
    spec = importlib.util.spec_from_file_location("windows_manifest_comparison", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # A PE layout fixture, never loaded or executed: header, code, resource.
    before = bytearray(1536)
    before[:2] = b"MZ"
    struct.pack_into("<I", before, 0x3C, 128)
    before[128:132] = b"PE\0\0"
    struct.pack_into("<HH", before, 132, 0x8664, 2)
    struct.pack_into("<H", before, 148, 240)
    struct.pack_into("<H", before, 152, 0x20B)
    for number, name in enumerate((b".text", b".rsrc")):
        entry = 392 + number * 40
        before[entry : entry + len(name)] = name
        struct.pack_into(
            "<IIII",
            before,
            entry + 8,
            512,
            4096 * (number + 1),
            512,
            512 * (number + 1),
        )
    before[512:1024] = b"C" * 512
    before[1024:1536] = b"R" * 512
    after = bytearray(before)
    if part == "resource":
        after[1024] ^= 1
        struct.pack_into("<I", after, 152 + 64, 123)  # PE checksum
        module.verify_binary_unchanged(bytes(before), bytes(after))
    else:
        if part == "code":
            after[512] ^= 1
        elif part == "header":
            after[144] ^= 1
        else:
            after.extend(b"unexpected overlay")
        with pytest.raises(ValueError):
            module.verify_binary_unchanged(bytes(before), bytes(after))
