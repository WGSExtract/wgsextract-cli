"""PR macOS routing keeps native coverage without duplicating portable tests."""

from pathlib import Path

import pytest

from scripts.ci_certifications import required_layers
from scripts.ci_macos_routes import macos_platform_relevant
from scripts.ci_select_tests import os_selection

CI_POLICY = True


@pytest.mark.parametrize(
    "source",
    [
        'if sys.platform == "darwin": pass',
        'if platform.system() == "Darwin": pass',
        'if os.name == "nt": pass',
        "#ifdef __APPLE__",
        'if runtime.GOOS == "linux" {}',
        '#[cfg(target_os = "macos")]',
    ],
)
def test_platform_branches_keep_macos(tmp_path: Path, source: str) -> None:
    (tmp_path / "module.py").write_text(source, encoding="utf-8")
    assert macos_platform_relevant(["module.py"], "all", repository=tmp_path)


@pytest.mark.parametrize("selection", ["all", ["tests/test_portable.py"]])
def test_portable_changes_skip_only_macos(
    tmp_path: Path, selection: list[str] | str
) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    lanes = os_selection(["module.py"], selection, cli=True, repository=tmp_path)
    assert lanes["macos"] == []
    assert lanes["ubuntu"] == lanes["windows"] == selection
    assert "macos-arm64" not in required_layers(lanes, optional_tools=False)
    assert {"linux-x64", "windows-x64"} <= required_layers(lanes, optional_tools=False)


@pytest.mark.parametrize(
    "path",
    [
        "fixture-native/macos/tool.c",
        "fixture-packaging/osx-arm64/recipe.yaml",
        "fixture-scripts/macos-build/tool.sh",
    ],
)
def test_macos_native_and_packaging_paths_keep_lane(tmp_path: Path, path: str) -> None:
    assert macos_platform_relevant([path], "all", repository=tmp_path)


def test_selector_reached_macos_only_test_keeps_lane(tmp_path: Path) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    test = tmp_path / "test_native.py"
    test.write_text(
        'pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="Mac only")',
        encoding="utf-8",
    )
    assert macos_platform_relevant(["module.py"], [test.name], repository=tmp_path)


def test_deleted_source_fails_open_but_docs_do_not(tmp_path: Path) -> None:
    assert macos_platform_relevant(["deleted.py"], "all", repository=tmp_path)
    assert not macos_platform_relevant(["docs/macos.md"], "all", repository=tmp_path)


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        ('-if sys.platform == "darwin":\n+if True:', True),
        ("-value = 1\n+value = 2", False),
    ],
)
def test_removed_platform_branch_is_still_routed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, diff: str, expected: bool
) -> None:
    from scripts import ci_macos_routes

    monkeypatch.setattr(
        ci_macos_routes.subprocess, "check_output", lambda *a, **kw: diff
    )
    required = ci_macos_routes.macos_diff_relevant("base", "head", repository=tmp_path)
    assert required is expected
    lanes = os_selection(
        [], "all", cli=True, repository=tmp_path, macos_required=required
    )
    assert lanes["macos"] == ("all" if expected else [])
