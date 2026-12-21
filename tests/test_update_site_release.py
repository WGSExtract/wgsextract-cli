"""scripts/update_site_release.py updates public site links only when live release assets exist."""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CI_POLICY = True

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_site_release.py"
spec = importlib.util.spec_from_file_location("update_site_release", SCRIPT)
assert spec and spec.loader
site_release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site_release)

ROOT = Path(__file__).resolve().parents[1]


def downloads(root: Path) -> str:
    from scripts.build_site import landing_pages

    return dict(landing_pages(root / "site_src"))["get.html"]


def run_validator(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(root / "scripts/validate_site_sources.py")],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )


def _release_payload(
    version: str,
    *,
    draft: bool = False,
    prerelease: bool = False,
    omit: tuple[str, ...] = (),
    empty: tuple[str, ...] = (),
    state: str = "uploaded",
    tag_name: str | None = None,
) -> dict[str, object]:
    tag = tag_name or f"v{version}"
    assets = []
    for name in site_release.required_asset_names(version):
        if name in omit:
            continue
        assets.append(
            {
                "name": name,
                "size": 0 if name in empty else 1024,
                "state": state,
                "browser_download_url": (
                    f"https://github.com/WGSExtract/wgsextract-cli/releases/download/{tag}/{name}"
                ),
            }
        )
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "html_url": f"https://github.com/WGSExtract/wgsextract-cli/releases/tag/{tag}",
        "assets": assets,
    }


@pytest.fixture
def site_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    shutil.copytree(ROOT / "site_src", tmp_path / "site_src")
    for rel in (
        "scripts/validate_site_sources.py",
        "scripts/site_source_validation.py",
    ):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    (tmp_path / "scripts/__init__.py").touch()
    (tmp_path / "docs").mkdir()
    shutil.copy2(ROOT / "docs/installation.md", tmp_path / "docs/installation.md")
    # Keep the promotion fixture at v0.15.0 regardless of the committed release.
    # Normalize text directly so setup does not exercise the updater under test.
    for sources in (
        ("site_src/get.html", "site_src/install.md", "site_src/wgsextract.md"),
        ("docs/installation.md",),
    ):
        home = (tmp_path / sources[0]).read_text(encoding="utf-8")
        pattern = (
            re.compile(r"Published v(\d+\.\d+\.\d+) `install_windows\.bat`")
            if sources == ("docs/installation.md",)
            else re.compile(r"v(\d+\.\d+\.\d+)")
        )
        current = pattern.search(home)
        assert current is not None
        for rel in sources:
            path = tmp_path / rel
            text = path.read_text(encoding="utf-8")
            path.write_text(
                "".join(
                    line
                    if line.startswith("Historical note:")
                    else line.replace(current[1], "0.15.0")
                    for line in text.splitlines(keepends=True)
                ),
                encoding="utf-8",
            )
    monkeypatch.setattr(site_release, "ROOT", tmp_path)
    return tmp_path


def test_2787_app_release_watch_updater_runs_from_sparse_checkout(
    tmp_path: Path,
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/app_release_watch.yml").read_text(encoding="utf-8")
    )
    checkout = workflow["jobs"]["main-site-check"]["steps"][0]["with"]
    assert checkout["sparse-checkout-cone-mode"] is False
    for relative in checkout["sparse-checkout"].splitlines():
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, destination)

    result = subprocess.run(
        [
            sys.executable,
            str(tmp_path / "scripts/update_site_release.py"),
            "--print-verified-tag",
            "--help",
        ],
        cwd=tmp_path,
        env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "--print-verified-tag" in result.stdout


def test_select_verified_version_keeps_previous_when_new_is_incomplete() -> None:
    releases = [
        _release_payload("0.16.0", omit=("WGSExtract_0.16.0_x64-setup.exe",)),
        _release_payload("0.15.0"),
    ]
    assert site_release.select_verified_version(releases) == "0.15.0"


@pytest.mark.parametrize(
    "incomplete",
    [
        _release_payload("0.16.0", draft=True),
        _release_payload("0.16.0", prerelease=True),
        _release_payload("0.16.0", empty=("wgsextract-cli-source.zip",)),
        _release_payload("0.16.0", state="starter"),
        _release_payload("0.16.0", tag_name="windows-tools-16"),
    ],
)
def test_select_verified_version_ignores_non_published_or_empty_assets(
    incomplete: dict[str, object],
) -> None:
    releases = [incomplete, _release_payload("0.15.0")]
    assert site_release.select_verified_version(releases) == "0.15.0"


def test_select_verified_version_checks_live_urls() -> None:
    releases = [_release_payload("0.16.0"), _release_payload("0.15.0")]

    def fake_check(url: str) -> bool:
        return "/v0.15.0" in url

    assert (
        site_release.select_verified_version(releases, verify_url=fake_check)
        == "0.15.0"
    )
    assert (
        site_release.select_verified_version(releases, verify_url=lambda _: True)
        == "0.16.0"
    )


def test_update_site_files_updates_and_pins_back_when_needed(site_tree: Path) -> None:
    # Promote once v0.17.0 is verified.
    changed = site_release.update_site_files(site_tree, "0.17.0")
    assert len(changed) == 4
    assert run_validator(site_tree).returncode == 0
    cli_home = (site_tree / "site_src/get.html").read_text(encoding="utf-8")
    cli_install = (site_tree / "site_src/install.md").read_text(encoding="utf-8")
    gui_html = downloads(site_tree)
    assert "published: v0.17.0" in cli_home
    assert "WGS Extract CLI v0.17.0 uses Pixi" in cli_install
    assert "Since v0.6.6" in cli_install
    install_doc = (site_tree / "docs/installation.md").read_text(encoding="utf-8")
    assert "Published v0.17.0 `install_windows.bat`" in install_doc
    assert "installer shipped in v0.17.0" not in install_doc
    assert "Historical note: the v0.17.2 installer did not write" in install_doc
    assert "Releases v0.6.5 and earlier" in install_doc
    expected_url = (
        "https://github.com/WGSExtract/wgsextract-cli/releases/download/"
        "v0.17.0/WGSExtract_0.17.0_x64-setup.exe"
    )
    assert expected_url in gui_html

    # Without allow_downgrade, public pages never move backwards.
    assert site_release.update_site_files(site_tree, "0.16.1") == []

    # With allow_downgrade (--pin-to-verified), pages revert cleanly to v0.16.1.
    reverted = site_release.update_site_files(site_tree, "0.16.1", allow_downgrade=True)
    assert len(reverted) == 4
    assert run_validator(site_tree).returncode == 0
    assert "Published v0.16.1 `install_windows.bat`" in (
        site_tree / "docs/installation.md"
    ).read_text(encoding="utf-8")
    reverted_html = downloads(site_tree)
    assert "v0.16.1/WGSExtract_0.16.1_x64-setup.exe" in reverted_html
    assert "0.17.0" not in reverted_html


def test_2787_update_site_files_does_not_partially_promote_without_install_marker(
    site_tree: Path,
) -> None:
    install = site_tree / "docs/installation.md"
    install.write_text("# Installation\n", encoding="utf-8")
    paths = [
        site_tree / relative
        for relative in (
            *site_release.SITE_FILES,
            *site_release.INSTALL_DOC_FILES,
        )
    ]
    before = {path: path.read_text(encoding="utf-8") for path in paths}

    with pytest.raises(ValueError, match="exactly one current-release marker"):
        site_release.update_site_files(site_tree, "0.17.0")

    assert {path: path.read_text(encoding="utf-8") for path in paths} == before


def test_main_refuses_unpublished_version_and_leaves_tree_unchanged(
    site_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (site_tree / "site_src/get.html").read_text(encoding="utf-8")
    monkeypatch.setattr(
        site_release,
        "fetch_releases",
        lambda _repo: [_release_payload("0.16.1")],
    )
    assert site_release.main(["--version", "0.17.0"]) == 1
    assert (site_tree / "site_src/get.html").read_text(encoding="utf-8") == before
    assert not list(site_tree.rglob("*.sitebump"))


def test_main_from_github_prints_and_updates_only_complete_release(
    site_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        site_release,
        "fetch_releases",
        lambda _repo: [
            _release_payload("0.17.0", omit=("WGSExtract_0.17.0_aarch64.dmg",)),
            _release_payload("0.16.1"),
        ],
    )
    assert site_release.main(["--from-github", "--print-verified-tag"]) == 0
    assert capsys.readouterr().out.strip() == "v0.16.1"

    # Pinning leaves files on v0.16.1 when v0.17.0 is incomplete.
    assert site_release.main(["--from-github", "--pin-to-verified"]) == 0
    assert "v0.16.1/WGSExtract_0.16.1_x64-setup.exe" in downloads(site_tree)


def test_2787_promotion_does_not_attribute_old_launcher_limit_to_next_release(
    site_tree: Path,
) -> None:
    site_release.update_site_files(site_tree, "99.0.0")

    install = (site_tree / "docs/installation.md").read_text(encoding="utf-8")
    assert "Published v99.0.0 `install_windows.bat`" in install
    assert "installer shipped in v99.0.0 does not write" not in install
    assert "Otherwise, run `pixi run wgsextract`" in install
    cli_install = (site_tree / "site_src/install.md").read_text(encoding="utf-8")
    assert "No user-scope `wgsextract.cmd` launcher." not in cli_install


@pytest.mark.parametrize("version", ["0.14.0", "0.15.0"])
def test_2787_promotion_preserves_historical_links_even_at_outgoing_pin(
    site_tree: Path, version: str
) -> None:
    path = site_tree / "site_src/install.md"
    history = (
        f"Since v{version}, see [v{version} release notes]"
        f"(https://github.com/WGSExtract/wgsextract-cli/releases/tag/v{version}).\n"
    )
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n" + history)

    site_release.update_site_files(site_tree, "99.0.0")

    assert history in path.read_text(encoding="utf-8")
    assert run_validator(site_tree).returncode == 0


@pytest.mark.parametrize("restore_fails", [False, True])
def test_2787_promotion_rolls_back_and_cleans_staging_after_last_replace_fails(
    site_tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    restore_fails: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = [
        site_tree / rel
        for rel in (
            "site_src/get.html",
            "site_src/install.md",
            "site_src/wgsextract.md",
            "docs/installation.md",
        )
    ]
    before = {path: path.read_text(encoding="utf-8") for path in paths}
    replace = Path.replace
    write_text = Path.write_text
    replaced: list[Path] = []

    def fail_last_replace(source: Path, destination: Path) -> Path:
        if destination == paths[-1]:
            assert len(replaced) == len(paths) - 1
            raise OSError("installation replacement failed")
        replaced.append(destination)
        return replace(source, destination)

    def fail_first_restore(path: Path, text: str, **kwargs: object) -> int:
        if restore_fails and path == paths[0]:
            raise OSError("restoration failed")
        return write_text(path, text, **kwargs)

    monkeypatch.setattr(Path, "replace", fail_last_replace)
    monkeypatch.setattr(Path, "write_text", fail_first_restore)

    with pytest.raises(OSError, match="installation replacement failed"):
        site_release.update_site_files(site_tree, "99.0.0")

    for path in paths[1:] if restore_fails else paths:
        assert path.read_text(encoding="utf-8") == before[path]
    assert not list(site_tree.rglob("*.sitebump"))
    if restore_fails:
        assert "Could not restore" in capsys.readouterr().err


def test_2871_new_release_updates_downloads_without_relabelling_the_summary(
    site_tree: Path,
) -> None:
    from scripts.build_site import landing_pages

    site_release.update_site_files(site_tree, "99.0.0")
    pages = dict(landing_pages(site_tree / "site_src"))
    expected = {
        asset
        for asset in site_release.required_asset_names("99.0.0")
        if not asset.startswith("wgsextract-cli-source.")
    }
    assert (
        set(re.findall(r'/releases/download/v99\.0\.0/([^"]+)', pages["get.html"]))
        == expected
    )
    releases = pages["releases.html"]
    assert (
        'href="https://github.com/WGSExtract/wgsextract-cli/releases/tag/v99.0.0"'
        in releases
    )
    assert (
        releases.index("Version 99.0.0")
        < releases.index("Version 0.17.2")
        < releases.index("Before updating from 0.16.1")
    )
    assert "The current release." not in pages["history.html"]


def test_2871_releases_keep_intermediate_notes_but_not_candidates(
    site_tree: Path,
) -> None:
    from scripts.build_site import landing_pages

    notes = site_tree / "docs/release-notes"
    notes.mkdir()
    for version in ("0.8.9", "0.8.10", "0.18.0", "0.19.0", "0.20.0"):
        (notes / f"v{version}.md").touch()
    site_release.update_site_files(site_tree, "0.19.0")
    releases = dict(landing_pages(site_tree / "site_src"))["releases.html"]
    assert re.findall(r'href="docs/release-notes/v([\d.]+)\.html"', releases) == [
        "0.19.0",
        "0.18.0",
        "0.17.2",
        "0.17.1",
        "0.17.0",
        "0.8.10",
        "0.8.9",
    ]
