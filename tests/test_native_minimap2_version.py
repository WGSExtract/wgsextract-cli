"""The next native minimap2 package must not reuse a published asset name."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_minimap2_version_agrees_and_does_not_reuse_macos_aligners_18_asset() -> None:
    cmake = (ROOT / "native/minimap2/CMakeLists.txt").read_text(encoding="utf-8")
    match = re.search(r"set\(WGSE_MINIMAP2_VERSION (\d+\.\d+\.\d+)\)", cmake)
    assert match is not None
    version = match[1]
    for recipe_path in (
        "packaging/wgse-minimap2/recipe.yaml",
        "packaging/windows/recipes/wgse-minimap2/recipe.yaml",
    ):
        recipe = yaml.safe_load((ROOT / recipe_path).read_text(encoding="utf-8"))
        assert recipe["context"]["version"] == version, recipe_path
    # macOS derives both archive and conda versions from the executable.
    assert tuple(map(int, version.split("."))) > (0, 4, 1)
