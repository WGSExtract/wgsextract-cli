"""Regression coverage for Windows native tool recipe wiring."""

from pathlib import Path

import pytest
import yaml

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"


@pytest.mark.parametrize(
    "directory",
    [
        "windows/recipes/samtools",
        "windows/recipes/bcftools",
        "windows/recipes/htslib",
        "windows-arm64/recipes/samtools",
        "windows-arm64/recipes/bcftools",
        "windows-arm64/recipes/htslib",
        "glimpse2",
    ],
)
def test_3005_cram_path_patch_is_applied_to_each_windows_htslib(directory):
    recipe = PACKAGING / directory / "recipe.yaml"
    source = yaml.safe_load(recipe.read_text(encoding="utf-8"))["source"]
    sources = source if isinstance(source, list) else [source]
    patches = [
        (recipe.parent / patch).resolve()
        for item in sources
        for patch in item.get("patches", [])
        if patch.endswith("-cram-reference-paths.patch")
    ]
    assert len(patches) == 1, f"{directory} must patch its own HTSlib copy"
    target = {
        "windows/recipes/samtools": "htslib-1.24/",
        "windows/recipes/bcftools": "htslib-1.25/",
        "windows-arm64/recipes/samtools": "htslib-1.24/",
        "windows-arm64/recipes/bcftools": "htslib-1.24/",
    }.get(directory, "")
    assert f"+++ b/{target}cram/cram_io.c" in patches[0].read_text(encoding="utf-8")
