"""scripts/bump_version.py changes every version, the app's CLI pin too, or none."""

import importlib.util
import os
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
    before = {name: (tmp_path / name).read_bytes() for name in FILES}
    (tmp_path / "gui/devdocs/distribution.md").write_text(
        "no version here\n", encoding="utf-8"
    )
    assert bump.main(["bump", "9.8.7"]) == 1
    assert {name: (tmp_path / name).read_bytes() for name in FILES} == before
    assert (tmp_path / GUI_TAG).read_text(encoding="utf-8") != "v9.8.7\n"


def test_a_failed_write_changes_nothing(bump, tmp_path, monkeypatch):
    before = {name: (tmp_path / name).read_bytes() for name in FILES}
    real_replace = Path.replace

    def fail_on_pixi(self, target):
        if Path(target).name == "pixi.toml":
            raise OSError("disk full")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_on_pixi)
    assert bump.main(["bump", "9.8.7"]) == 1
    assert {name: (tmp_path / name).read_bytes() for name in FILES} == before
    assert not list(tmp_path.rglob("*.bump"))


@pytest.mark.parametrize("failure", ["stage", "write", "replace"])
def test_failed_gui_write_restores_the_entire_release_write_set(
    bump, tmp_path, monkeypatch, failure
):
    import subprocess
    from contextlib import contextmanager

    def release_files():
        return {
            path.relative_to(tmp_path)
            for path in tmp_path.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        }

    files_before = release_files()
    minimum = "gui/examples/WGSExtract/scripts/pixi-minimum-version.txt"
    before = {
        name: (tmp_path / name).read_bytes() if (tmp_path / name).exists() else None
        for name in FILES + GUI_FILES + [minimum]
    }
    path_open = Path.open

    def fail_later_pin(path, *args, **kwargs):
        if (
            failure == "stage"
            and path.name == "conformance.test.mjs"
            and args == ("r+b",)
        ):
            raise PermissionError("read-only GUI pin")
        return path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_later_pin)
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
        named_temporary_file = module.tempfile.NamedTemporaryFile

        def fail_write(_text):
            raise OSError("GUI staging disk full")

        @contextmanager
        def fail_later_staging_write(*args, **kwargs):
            with named_temporary_file(*args, **kwargs) as handle:
                if Path(kwargs["dir"]) == tmp_path / "gui/app/tests":
                    monkeypatch.setattr(handle, "write", fail_write)
                yield handle

        with monkeypatch.context() as gui_patch:
            if failure == "write":
                gui_patch.setattr(
                    module.tempfile, "NamedTemporaryFile", fail_later_staging_write
                )
            try:
                result = module.main(argv[1:])
            except OSError as error:
                if failure == "write":
                    assert str(error) == "GUI staging disk full"
                result = 1
        return subprocess.CompletedProcess(argv, result)

    monkeypatch.setattr(bump.subprocess, "run", run_gui)
    assert bump.main(["bump", "9.8.7"]) == 1
    after = {
        name: (tmp_path / name).read_bytes() if (tmp_path / name).exists() else None
        for name in before
    }
    assert after == before
    assert release_files() == files_before


@pytest.mark.skipif(os.name == "nt", reason="POSIX read-only file permissions")
def test_3161_gui_bump_write_failure_preserves_pins(bump, tmp_path):
    spec = importlib.util.spec_from_file_location("gui_bump", tmp_path / GUI_FILES[0])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    minimum = module.TAG_FILE.parent / "pixi-minimum-version.txt"
    minimum.write_text("0.82.0\n")
    paths = [module.ROOT / name for name in module.PINNED] + [module.TAG_FILE, minimum]
    before = {path: path.read_bytes() for path in paths}
    readonly = module.ROOT / "examples/WGSExtract/manifest.json"
    readonly.chmod(0o444)
    try:
        with pytest.raises(OSError):
            module.main(["bump", "v9.8.7"])
        assert {path: path.read_bytes() for path in paths} == before
    finally:
        readonly.chmod(0o644)


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy locale encoding")
def test_3161_gui_bump_preserves_utf8_with_utf8_mode_disabled(bump, tmp_path):
    import subprocess
    import sys

    tag = (tmp_path / GUI_TAG).read_text(encoding="utf-8").strip()
    pinned = [tmp_path / name for name in GUI_FILES[2:]]
    before = {path: path.read_bytes() for path in pinned}
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", str(tmp_path / GUI_FILES[0]), "v9.8.7"],
        env={**os.environ, "PYTHONUTF8": "0"},
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert {path: path.read_bytes() for path in pinned} == {
        path: content.replace(tag[1:].encode(), b"9.8.7")
        for path, content in before.items()
    }
