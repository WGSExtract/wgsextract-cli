"""Keep native DeepVariant package metadata and standalone builds consistent."""

import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "native/deepvariant/windows/build.py"


def test_3088_deepvariant_version_sources_agree():
    cmake = ROOT / "native/deepvariant/CMakeLists.txt"
    source = cmake.read_text(encoding="utf-8")
    project = re.search(r"project\(wgse_deepvariant VERSION (\S+)", source)
    package = re.search(r"set\(WGSE_DEEPVARIANT_VERSION ([^)]+)\)", source)
    assert project and package
    versions = {"cmake_project": project[1], "cmake_package": package[1]}
    for name, path in (
        ("linux", "packaging/wgse-deepvariant/recipe.yaml"),
        ("windows", "packaging/windows/recipes/wgse-deepvariant/recipe.yaml"),
    ):
        recipe = (ROOT / path).read_text(encoding="utf-8")
        match = re.search(r'^  version: "([^"]+)"$', recipe, re.MULTILINE)
        assert match
        versions[name] = match[1]
    build = runpy.run_path(str(BUILD))
    versions["standalone_windows"] = build["native_version"](cmake)
    assert len(set(versions.values())) == 1, versions


def test_3088_windows_build_passes_the_cmake_version(tmp_path, monkeypatch):
    build = runpy.run_path(str(BUILD))
    main = build["main"]
    directory = tmp_path / "native" / "windows"
    directory.mkdir(parents=True)
    (directory.parent / "CMakeLists.txt").write_text(
        "set(WGSE_DEEPVARIANT_VERSION 9.8.7)\n", encoding="utf-8"
    )
    monkeypatch.setitem(main.__globals__, "HERE", directory)
    monkeypatch.setitem(main.__globals__, "extract", lambda *args: None)
    monkeypatch.setitem(main.__globals__, "stage_imports", lambda *args: None)
    commands = []
    monkeypatch.setattr(
        build["subprocess"], "run", lambda args, **kwargs: commands.append(args)
    )
    arguments = [str(BUILD)]
    for option in ("port", "ssw", "patch", "prefix", "ort", "out"):
        arguments.extend([f"--{option}", str(tmp_path / option)])
    monkeypatch.setattr(sys, "argv", arguments)
    main()
    configure = next(args for args in commands if "-G" in args)
    assert "-DDV_VERSION=9.8.7" in configure
