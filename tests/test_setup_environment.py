"""Installer environment selection, without downloads or user configuration."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.fake_tool_launchers import HOST_IS_WINDOWS_ARM64

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "Windows batch installer")
@unittest.skipIf(HOST_IS_WINDOWS_ARM64, "the installer refuses Windows ARM64")
class WindowsSetupEnvironmentTests(unittest.TestCase):
    def test_setup_in_activated_shell_uses_own_default(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "installed café tools"
            root.mkdir()
            shutil.copyfile(ROOT / "install_windows.bat", root / "install_windows.bat")
            (root / "pixi.toml").write_text("[workspace]\n", encoding="utf-8")
            scripts = root / "scripts"
            scripts.mkdir()
            (scripts / "bootstrap_windows_prereqs.ps1").write_text("exit 0\n")
            pixi_home = root / "pixi home"
            (pixi_home / "bin").mkdir(parents=True)
            stub = root / "compile.ps1"
            stub.write_text(
                "Add-Type -OutputType ConsoleApplication -OutputAssembly $args[0] -TypeDefinition @'\n"
                "using System; using System.IO;\n"
                "class Pixi { static int Main(string[] args) {\n"
                'File.AppendAllText(Environment.GetEnvironmentVariable("CALLS"), String.Join("|", args) + "\\n");\n'
                'if (args[0] != "run") return 0;\n'
                'int e = Array.IndexOf(args, "--environment");\n'
                'int m = Array.IndexOf(args, "--manifest-path");\n'
                'return e >= 0 && args[e+1] == "default" && m >= 0 && File.Exists(args[m+1]) ? 0 : 31;\n'
                "} }\n'@\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-File",
                    str(stub),
                    str(pixi_home / "bin/pixi.exe"),
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            variables = json.loads(
                (ROOT / "tests/fixtures/pixi-dev-shell.json").read_text()
            )
            activated = {
                k: v.format(app=root, pixi=pixi_home / "bin/pixi.exe")
                for k, v in variables.items()
            }
            env = {
                **os.environ,
                **activated,
                "PIXI_HOME": str(pixi_home),
                "USERPROFILE": str(root / "home"),
                "LOCALAPPDATA": str(root / "local"),
                "PIXI_CACHE_DIR": str(root / "cache"),
                "PIXI_PROJECT_ENVIRONMENT_DIR": str(root / "envs"),
                "CALLS": str(root / "calls.txt"),
            }
            result = subprocess.run(
                [
                    "cmd.exe",
                    "/d",
                    "/c",
                    str(root / "install_windows.bat"),
                    "--skip-pixi-install",
                    "--skip-pixi-bootstrap",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = (root / "calls.txt").read_text().splitlines()
            self.assertEqual(len([c for c in calls if c.startswith("run|")]), 2)
            launcher = (root / "wgsextract.cmd").read_text()
            self.assertIn("--environment default", launcher)
            # Run the actual machine compileall command without elevated setup.
            compile_line = next(
                line.strip()
                for line in (ROOT / "install_windows.bat").read_text().splitlines()
                if "pixi run" in line and "compileall" in line
            )
            batch = root / "compileall.bat"
            batch.write_text(
                "@echo off\nsetlocal EnableDelayedExpansion\n" + compile_line + "\n"
            )
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", str(batch)],
                env={
                    **env,
                    "PATH": str(pixi_home / "bin") + os.pathsep + os.environ["PATH"],
                    "SCRIPT_DIR": str(root) + "\\",
                    "WGSE_MACHINE_CLI": str(root),
                },
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(
                "compileall", (root / "calls.txt").read_text().splitlines()[-1]
            )


if __name__ == "__main__":
    unittest.main()
