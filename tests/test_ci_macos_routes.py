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


@pytest.mark.parametrize(
    "path",
    [
        "src/wgsextract_cli/core/temp_directory.py",
        "src/wgsextract_cli/commands/vcf/caller_ploidy.py",
        "src/wgsextract_cli/commands/call/clair3_runtime.py",
        "tests/test_temp_directory.py",
        "tests/test_caller_ploidy_review.py",
        "tests/test_publication_pins.py",
    ],
)
@pytest.mark.parametrize("broad", [False, True])
def test_real_exfat_and_mps_dependents_require_macos(path: str, broad: bool) -> None:
    from scripts.ci_select_tests import select_tests
    from scripts.ci_test_dependencies import ROOT

    selection = "all" if broad else select_tests([path])
    assert (
        os_selection([path], selection, cli=True, repository=ROOT)["macos"] == selection
    )


@pytest.mark.parametrize(
    "source",
    [
        "device = 'mps'",
        "def verify_mps(): pass",
        "# Apple Silicon",
        "def test_mount(exfat_mount): pass",
    ],
)
def test_apple_gpu_and_exfat_source_tokens(tmp_path: Path, source: str) -> None:
    (tmp_path / "module.py").write_text(source, encoding="utf-8")
    assert macos_platform_relevant(["module.py"], [], repository=tmp_path)


@pytest.mark.parametrize("suffix", [".mm", ".metal", ".swift"])
def test_native_apple_extensions_always_require_macos(
    tmp_path: Path, suffix: str
) -> None:
    path = tmp_path / ("device" + suffix)
    path.write_text("// no platform tokens\n", encoding="utf-8")
    assert macos_platform_relevant([path.name], [], repository=tmp_path)


@pytest.mark.parametrize(
    "name", ["device.cc", "device.cmake", "device.patch", "CMakeLists.txt"]
)
def test_native_build_files_scan_platform_code(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    path.write_text("# Apple Silicon\n", encoding="utf-8")
    assert macos_platform_relevant([name], [], repository=tmp_path)
    path.write_text("# portable\n", encoding="utf-8")
    assert not macos_platform_relevant([name], [], repository=tmp_path)


@pytest.mark.parametrize("fixture", ["exfat_volume", "exfat_mount"])
def test_exfat_dependent_requires_macos_without_a_platform_guard(
    tmp_path: Path, fixture: str
) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_files.py").write_text(
        f"def test_link({fixture}): pass\n", encoding="utf-8"
    )
    assert macos_platform_relevant(
        ["module.py"], ["test_files.py"], repository=tmp_path
    )


@pytest.mark.parametrize(
    "source",
    [
        "if(APPLE)",
        "if(WIN32)",
        "set(CMAKE_OSX_ARCHITECTURES arm64)",
        'target_link_libraries(device "-framework Metal")',
    ],
)
def test_cmake_platform_syntax_requires_macos(tmp_path: Path, source: str) -> None:
    (tmp_path / "CMakeLists.txt").write_text(source, encoding="utf-8")
    assert macos_platform_relevant(["CMakeLists.txt"], [], repository=tmp_path)


@pytest.mark.parametrize(
    "source",
    ["font-family: -apple-system", "ibis-framework", "apple-touch-icon", "win32"],
)
def test_cmake_tokens_do_not_match_portable_text(tmp_path: Path, source: str) -> None:
    from scripts.ci_macos_routes import PLATFORM_CODE

    (tmp_path / "module.py").write_text(repr(source), encoding="utf-8")
    assert not PLATFORM_CODE.search(source)
    assert not macos_platform_relevant(["module.py"], [], repository=tmp_path)


@pytest.mark.parametrize(
    "source",
    [
        'NAMES = ("verify_mps", "mps", "Apple Silicon")',
        'def test_native():\n    assert "verify_mps" in NAMES\n',
    ],
)
def test_selected_test_string_tables_do_not_require_macos(
    tmp_path: Path, source: str
) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_names.py").write_text(source, encoding="utf-8")
    assert not macos_platform_relevant(
        ["module.py"], ["test_names.py"], repository=tmp_path
    )


def test_selected_test_mps_availability_guard_requires_macos(tmp_path: Path) -> None:
    (tmp_path / "module.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "test_gpu.py").write_text(
        '@pytest.mark.skipif(not torch.backends.mps.is_available(), reason="needs GPU")\ndef test_gpu(): pass\n',
        encoding="utf-8",
    )
    assert macos_platform_relevant(["module.py"], ["test_gpu.py"], repository=tmp_path)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            'def helper():\n    if sys.platform == "darwin":\n        return "cache"\n',
            False,
        ),
        ('NAMES = ("exfat_volume", "sys.platform == darwin")', False),
        (
            'APPLE_SILICON = sys.platform == "darwin"\n@pytest.mark.skipif(not APPLE_SILICON, reason="Mac only")\ndef test_native(): pass\n',
            True,
        ),
        (
            'def test_native():\n    if sys.platform != "darwin":\n        pytest.skip("Mac only")\n',
            True,
        ),
        (
            'def test_volume(request):\n    request.getfixturevalue("exfat_volume")\n',
            True,
        ),
    ],
)
def test_selected_native_guards_and_fixture_use(source: str, expected: bool) -> None:
    from scripts.ci_macos_routes import macos_only_test

    assert macos_only_test(source) is expected
