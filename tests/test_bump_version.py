"""scripts/bump_version.py changes every version, the app's CLI pin too, or none."""

import importlib.util
import shutil
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bump_version.py"
FILES = ["pyproject.toml", "pixi.toml", "src/wgsextract_cli/__init__.py"]
SITE = ["site_src/get.html", "site_src/install.md", "site_src/wgsextract.md"]
GUI_TAG = "gui/examples/WGSExtract/scripts/wgsextract-release-tag.txt"
GUI_FILES = [
    "gui/scripts/bump-wgsextract-cli.py",
    GUI_TAG,
    "gui/devdocs/distribution.md",
    "gui/examples/WGSExtract/manifest.json",
    "gui/app/tests/conformance.test.mjs",
    "gui/tools/packaging/tests/test_embedded_branding.py",
]


@pytest.fixture
def bump(tmp_path, monkeypatch):
    for name in FILES + SITE + GUI_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SCRIPT.parents[1] / name, tmp_path / name)
    spec = importlib.util.spec_from_file_location("bump_version", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    return module


def test_1537_bumps_release_versions_without_changing_public_sites(bump, tmp_path):
    # #1537: an installer-pin bump doesn't need or edit the release history.
    site_before = {
        path.relative_to(tmp_path): path.read_bytes()
        for rel in SITE
        for path in (
            [tmp_path / rel]
            if (tmp_path / rel).is_file()
            else sorted((tmp_path / rel).rglob("*"))
        )
        if path.is_file()
    }
    assert bump.main(["bump", "9.8.7"]) == 0
    for name in FILES:
        assert '"9.8.7"' in (tmp_path / name).read_text(encoding="utf-8")
    # Issue #510: the app ships in the same release, so it bundles this CLI.
    assert (tmp_path / GUI_TAG).read_text(encoding="utf-8") == "v9.8.7\n"
    # Public site pages keep previous working links until published.
    site_after = {
        path.relative_to(tmp_path): path.read_bytes()
        for rel in SITE
        for path in (
            [tmp_path / rel]
            if (tmp_path / rel).is_file()
            else sorted((tmp_path / rel).rglob("*"))
        )
        if path.is_file()
    }
    assert site_after == site_before


def test_a_failed_app_bump_changes_nothing(bump, tmp_path):
    before = {name: (tmp_path / name).read_text(encoding="utf-8") for name in FILES}
    (tmp_path / "gui/devdocs/distribution.md").write_text(
        "no version here\n", encoding="utf-8"
    )
    assert bump.main(["bump", "9.8.7"]) == 1
    assert {
        name: (tmp_path / name).read_text(encoding="utf-8") for name in FILES
    } == before
    assert (tmp_path / GUI_TAG).read_text(encoding="utf-8") != "v9.8.7\n"


def test_a_failed_write_changes_nothing(bump, tmp_path, monkeypatch):
    before = {name: (tmp_path / name).read_text(encoding="utf-8") for name in FILES}
    real_replace = Path.replace

    def fail_on_pixi(self, target):
        if Path(target).name == "pixi.toml":
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_on_pixi)
    assert bump.main(["bump", "9.8.7"]) == 1
    assert {
        name: (tmp_path / name).read_text(encoding="utf-8") for name in FILES
    } == before
    assert not list(tmp_path.rglob("*.bump"))


@pytest.mark.parametrize("failure", ["stage", "replace"])
def test_failed_gui_write_restores_the_entire_release_write_set(
    bump, tmp_path, monkeypatch, failure
):
    import subprocess

    minimum = "gui/examples/WGSExtract/scripts/pixi-minimum-version.txt"
    before = {
        name: (tmp_path / name).read_bytes() if (tmp_path / name).exists() else None
        for name in FILES + GUI_FILES + [minimum]
    }
    write_text = Path.write_text

    def fail_later_pin(path, *args, **kwargs):
        if failure == "stage" and path.name in {
            "conformance.test.mjs",
            "conformance.test.mjs.bump",
        }:
            raise PermissionError("read-only GUI pin")
        return write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_later_pin)
    replace = Path.replace

    def fail_replace(path, target):
        if failure == "replace" and Path(target).name == "conformance.test.mjs":
            raise PermissionError("read-only GUI pin")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_replace)

    def run_gui(argv):
        spec = importlib.util.spec_from_file_location(
            "gui_bump", tmp_path / GUI_FILES[0]
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            result = module.main(argv[1:])
        except OSError:
            result = 1
        return subprocess.CompletedProcess(argv, result)

    monkeypatch.setattr(bump.subprocess, "run", run_gui)
    assert bump.main(["bump", "9.8.7"]) == 1
    after = {
        name: (tmp_path / name).read_bytes() if (tmp_path / name).exists() else None
        for name in before
    }
    assert after == before
    assert not list(tmp_path.rglob("*.bump"))
