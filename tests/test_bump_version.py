"""scripts/bump_version.py changes every version, the app's CLI pin too, or none."""

import importlib.util
import shutil
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bump_version.py"
FILES = ["pyproject.toml", "pixi.toml", "src/wgsextract_cli/__init__.py"]
SITE = ["site_src/index.md", "site_src/install.md"]
GUI_SITE = [
    "gui/site_src/index.md",
    "gui/site_src/docs.md",
    "gui/site_src/wgsextract.md",
]
GUI_TAG = "gui/examples/WGSExtract/scripts/wgsextract-release-tag.txt"
GUI_FILES = [
    "gui/scripts/bump-wgsextract-cli.py",
    GUI_TAG,
    "gui/devdocs/distribution.md",
    "gui/examples/WGSExtract/manifest.json",
    "gui/app/tests/conformance.test.mjs",
    "gui/tools/packaging/tests/test_embedded_branding.py",
    *GUI_SITE,
]
# The app site's sources and committed build must stay untouched during pre-release bumps.
GUI_DIRS = ["gui/site_src", "gui/site"]


@pytest.fixture
def bump(tmp_path, monkeypatch):
    for name in FILES + SITE + GUI_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(SCRIPT.parents[1] / name, tmp_path / name)
    for name in GUI_DIRS:
        shutil.copytree(SCRIPT.parents[1] / name, tmp_path / name, dirs_exist_ok=True)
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
        for rel in SITE + GUI_DIRS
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
    # Public site pages and generated GUI site keep previous working links until published.
    site_after = {
        path.relative_to(tmp_path): path.read_bytes()
        for rel in SITE + GUI_DIRS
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
