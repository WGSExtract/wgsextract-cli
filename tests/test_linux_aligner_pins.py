"""The default Linux environments ship the qualified wgse-bwa package."""

import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]


@pytest.fixture(scope="module")
def parsed_pins():
    return (
        tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8")),
        yaml.safe_load((ROOT / "pixi.lock").read_text(encoding="utf-8")),
    )


@pytest.mark.parametrize(
    ("platform", "build", "digest"),
    [
        (
            "linux-64",
            "linux64_wgse_1",
            "992a703c49e9ff02ffa10e21bed4d22efd1944373322d5b523ac06196fceabb6",
        ),
        (
            "linux-aarch64",
            "linuxaarch64_wgse_1",
            "f82e99e36917ff11a33a27a5863d359192f36159de5941cd23704e89bf2e3341",
        ),
    ],
)
def test_default_linux_environment_pins_published_wgse_bwa(
    parsed_pins, platform, build, digest
):
    manifest, lock = parsed_pins
    url = (
        "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
        f"linux-aligners-5/wgse-bwa-0.14.2-{build}.conda"
    )
    bio = manifest["feature"]["bio-tools"]
    assert bio["target"][platform]["dependencies"]["wgse-bwa"] == {
        "url": url,
        "sha256": digest,
    }
    assert "bwa" in bio["target"]["unix"]["dependencies"]
    assert "bio-tools" in manifest["environments"]["default"]["features"]
    packages = lock["environments"]["default"]["packages"][platform]
    assert {"conda": url} in packages
    package = next(p for p in lock["packages"] if p.get("conda") == url)
    assert package["sha256"] == digest
