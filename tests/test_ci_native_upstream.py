from pathlib import Path

import pytest

from scripts.ci_native_upstream import check
from scripts.ci_select_tests import ci_test_targets

CI_POLICY = True


def test_1931_native_fork_pins_agree_with_checkout() -> None:
    assert check() == []
    assert "tests/test_ci_native_upstream.py" in ci_test_targets(
        ["native/bwa/CMakeLists.txt"]
    )


@pytest.mark.parametrize(
    ("recipe", "expected", "found"),
    [
        ("url: https://github.com/acme/tool/archive/refs/tags/v2.tar.gz", "v1", "v2"),
        (
            "# url: https://github.com/acme/tool/archive/refs/tags/v1.tar.gz",
            "v1",
            "(none)",
        ),
    ],
)
def test_1931_reports_changed_or_removed_upstream_pin(
    tmp_path: Path, recipe: str, expected: str, found: str
) -> None:
    native = tmp_path / "native"
    native.mkdir()
    (native / "upstream.toml").write_text(
        '[[source]]\nbuild = "our-tool"\nrepository = "acme/tool"\n'
        'ref = "v1"\nrecipes = ["native/recipe.yaml"]\n',
        encoding="utf-8",
    )
    (native / "recipe.yaml").write_text(recipe + "\n", encoding="utf-8")

    [drift] = check(tmp_path)
    assert "native/recipe.yaml" in drift
    assert "acme/tool" in drift
    assert f"expected {expected}" in drift
    assert f"found {found}" in drift


def test_1931_detects_windows_recipe_switching_patch_families(
    tmp_path: Path,
) -> None:
    native = tmp_path / "native"
    native.mkdir()
    (native / "upstream.toml").write_text(
        '[[source]]\nbuild = "ARM64"\nrepository = "acme/tool"\nref = "v1"\n'
        'recipes = ["native/recipe.yaml"]\n',
        encoding="utf-8",
    )
    (native / "pins.yaml").write_text(
        "arm64:\n  url: https://github.com/acme/tool/archive/refs/tags/v1.tar.gz\n"
        "x64:\n  url: https://github.com/acme/tool/archive/refs/tags/v2.tar.gz\n",
        encoding="utf-8",
    )
    (native / "recipe.yaml").write_text(
        'context:\n  pins: ${{ load_from_file("pins.yaml") }}\n'
        "source:\n  url: ${{ pins.x64.url }}\n",
        encoding="utf-8",
    )
    [drift] = check(tmp_path)
    assert "native/recipe.yaml" in drift and "expected v1; found v2" in drift
