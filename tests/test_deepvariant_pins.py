"""Keep the optional CUDA environment on the published, qualified native package."""

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CUDA_URL = (
    "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    "linux-deepvariant-6/wgse-deepvariant-0.4.3-linux64_cuda129_wgse_0.conda"
)
CUDA_SHA256 = "30373d6770985378c34f64c52d47f0d358dd3e591349f49b7fca983239295717"


def test_3166_deepvariant_cuda_pin_and_lock_use_qualified_release() -> None:
    manifest = tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))
    feature = manifest["feature"]["deepvariant"]
    assert feature["platforms"] == ["linux-64-cuda"]
    assert feature["dependencies"]["wgse-deepvariant"] == {
        "url": CUDA_URL,
        "sha256": CUDA_SHA256,
    }

    lock = yaml.safe_load((ROOT / "pixi.lock").read_text(encoding="utf-8"))
    environment = lock["environments"]["deepvariant"]["packages"]
    assert set(environment) == {"linux-64-cuda"}
    assert {"conda": CUDA_URL} in environment["linux-64-cuda"]
    packages = [
        package for package in lock["packages"] if package.get("conda") == CUDA_URL
    ]
    assert len(packages) == 1
    assert packages[0]["sha256"] == CUDA_SHA256
