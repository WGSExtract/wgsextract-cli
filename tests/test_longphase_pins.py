"""Keep Linux ARM64 LongPhase on the published, qualified OpenSSL 3 build."""

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LONGPHASE_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    "linux-longphase-2/longphase-2.1.1-linuxaarch64_wgse_4.conda"
)
LONGPHASE_SHA256 = "8eecb8bfe7f388e07db4fddd071e0c2eb022726d80afcd91d7239abaed424eae"


def test_3244_phasing_pin_and_lock_use_qualified_longphase() -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    assert manifest["feature"]["phasing"]["target"]["linux-aarch64"]["dependencies"][
        "longphase"
    ] == {"url": LONGPHASE_URL, "sha256": LONGPHASE_SHA256}

    lock = yaml.safe_load((ROOT / "pixi.lock").read_text(encoding="utf-8"))
    selected = lock["environments"]["phasing"]["packages"]["linux-aarch64"]
    assert [item for item in selected if "/longphase-" in item.get("conda", "")] == [
        {"conda": LONGPHASE_URL}
    ]
    packages = [
        package for package in lock["packages"] if package.get("conda") == LONGPHASE_URL
    ]
    assert len(packages) == 1
    assert packages[0]["sha256"] == LONGPHASE_SHA256
    assert "openssl >=3.6.5,<4.0a0" in packages[0]["depends"]
    assert "_openmp_mutex >=4.5" in packages[0]["depends"]


def test_3206_clair3_pin_and_lock_use_qualified_longphase() -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    target = manifest["feature"]["clair3"].get("target", {}).get("linux-aarch64", {})
    assert target.get("dependencies", {}).get("longphase") == {
        "url": LONGPHASE_URL,
        "sha256": LONGPHASE_SHA256,
    }

    lock = yaml.safe_load((ROOT / "pixi.lock").read_text(encoding="utf-8"))
    selected = lock["environments"]["clair3"]["packages"]["linux-aarch64"]
    assert [item for item in selected if "/longphase-" in item.get("conda", "")] == [
        {"conda": LONGPHASE_URL}
    ]
    assert not any("h02b7777_0" in item.get("conda", "") for item in selected)
    packages = [
        package for package in lock["packages"] if package.get("conda") == LONGPHASE_URL
    ]
    assert len(packages) == 1
    assert packages[0]["sha256"] == LONGPHASE_SHA256
    assert "openssl >=3.6.5,<4.0a0" in packages[0]["depends"]
    assert "_openmp_mutex >=4.5" in packages[0]["depends"]
