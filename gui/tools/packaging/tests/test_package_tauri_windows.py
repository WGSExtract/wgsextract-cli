"""Installer staging exercises the real PowerShell entry point without building."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows packaging")
class WindowsInstallerStagingTests(unittest.TestCase):
    def test_windows_stage_requires_setup_executable(self):
        for artifact in (
            "Test-setup.exe.sig",
            "unrelated.exe",
            "directory",
            "Test-setup.exe",
        ):
            with (
                self.subTest(artifact=artifact),
                tempfile.TemporaryDirectory() as temporary,
            ):
                self.check_artifact(Path(temporary), artifact)

    def check_artifact(self, tmp_path, artifact):
        root = tmp_path / "gui"
        script = root / "tools" / "packaging" / "windows" / "package_tauri.ps1"
        script.parent.mkdir(parents=True)
        shutil.copyfile(
            Path(__file__).resolve().parents[1] / "windows" / script.name, script
        )
        release = root / "app" / "web" / "packagers" / "tauri" / "target" / "release"
        nsis = release / "bundle" / "nsis"
        nsis.mkdir(parents=True)
        if artifact == "directory":
            (nsis / "Test-setup.exe").mkdir()
        else:
            (nsis / artifact).write_bytes(b"installer")
        (release / "branding.json").write_text(
            json.dumps(
                {
                    "appName": "Test",
                    "appVersion": "1.0",
                    "appIdentifier": "org.test.app",
                }
            )
        )
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "npm.cmd").write_text("@exit /b 0\n")
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            env={**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"]},
            capture_output=True,
            text=True,
            timeout=30,
        )
        manifest = root / "out" / "release" / "tauri" / "tauri-package.json"
        if artifact == "Test-setup.exe":
            assert result.returncode == 0, result.stderr
            assert artifact in json.loads(manifest.read_text())["artifacts"]
        else:
            assert result.returncode != 0
            assert not manifest.exists()
