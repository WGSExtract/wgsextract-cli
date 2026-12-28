from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "posix"))
import package_release  # noqa: E402


class MacOSUpdaterArchiveTests(unittest.TestCase):
    def test_arch_maps_apple_silicon_and_intel(self) -> None:
        self.assertEqual(package_release.macos_updater_arch("arm64"), "aarch64")
        self.assertEqual(package_release.macos_updater_arch("x86_64"), "x64")

    def test_archives_and_signatures_gain_arch_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir_name:
            bundle_dir = Path(tmp_dir_name) / "bundle"
            dest = Path(tmp_dir_name) / "dest"
            (bundle_dir / "macos").mkdir(parents=True)
            dest.mkdir()
            (bundle_dir / "macos" / "WGSExtract.app.tar.gz").write_text(
                "archive\n", encoding="utf-8"
            )
            (bundle_dir / "macos" / "WGSExtract.app.tar.gz.sig").write_text(
                "sig\n", encoding="utf-8"
            )

            package_release.stage_macos_updater_archives(bundle_dir, dest, "aarch64")

            self.assertEqual(
                sorted(path.name for path in dest.iterdir()),
                ["WGSExtract_aarch64.app.tar.gz", "WGSExtract_aarch64.app.tar.gz.sig"],
            )


if __name__ == "__main__":
    unittest.main()


def test_macos_stage_requires_requested_dmg(tmp_path, monkeypatch):
    import pytest

    bundle = tmp_path / "bundle"
    (bundle / "macos" / "Test.app").mkdir(parents=True)
    monkeypatch.setattr(package_release.sys, "platform", "darwin")
    monkeypatch.setattr(package_release, "run", lambda *args: None)
    monkeypatch.setattr(
        package_release, "release_path", lambda *args: tmp_path / "dest"
    )
    monkeypatch.setattr(package_release, "TAURI_BUNDLE_DIR", bundle)
    monkeypatch.setattr(package_release, "notarize_dmgs", lambda *args: None)
    monkeypatch.setattr(
        package_release, "stage_macos_updater_archives", lambda *args: None
    )
    monkeypatch.delenv("TAURI_DIST_BUNDLES", raising=False)
    monkeypatch.delenv("TAURI_BUNDLES", raising=False)
    with pytest.raises(FileNotFoundError):
        package_release.stage_tauri_release()
    monkeypatch.setenv("TAURI_DIST_BUNDLES", "app")
    package_release.stage_tauri_release()


def test_cross_prerequisites_report_missing_rustup(monkeypatch):
    import pytest
    import package_tauri_windows_cross as cross

    monkeypatch.setattr(cross, "_add_tool_dirs_to_path", lambda: None)
    monkeypatch.setattr(cross.shutil, "which", lambda name: None)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(SystemExit, match="rustup"):
        cross.check_prerequisites()
