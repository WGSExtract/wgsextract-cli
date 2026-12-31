"""Issue #1138: setup must reject incompatible existing Pixi without updating it."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

GUI = Path(__file__).resolve().parents[2]
ROOT = GUI.parent
SCRIPTS = GUI / "examples/WGSExtract/scripts"


class PixiPreflightTests(unittest.TestCase):
    def test_1138_bundle_requirement_is_generated_from_workspace(self) -> None:
        requirement = tomllib.loads((ROOT / "pixi.toml").read_text())["workspace"][
            "requires-pixi"
        ]
        self.assertEqual(
            ">=" + (SCRIPTS / "pixi-minimum-version.txt").read_text().strip(),
            requirement,
        )

    @unittest.skipIf(os.name == "nt", "POSIX setup script")
    def test_1138_posix_preflight_old_current_newer_missing_and_broken(self) -> None:
        for version in ("0.69.0", "0.82.0", "0.100.0", None, "invalid", "0.82.0-rc.1"):
            for location in ("home", "path", "explicit"):
                with (
                    self.subTest(version=version, location=location),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    home = Path(directory)
                    binary = home / ".pixi/bin/pixi"
                    binary.parent.mkdir(parents=True)
                    if version is not None:
                        binary.write_text(f"#!/bin/sh\nprintf 'pixi {version}\\n'\n")
                        binary.chmod(0o755)
                    env = {
                        **os.environ,
                        "HOME": str(home),
                        "PATH": os.defpath,
                        "PIXI": "",
                    }
                    if location == "path":
                        env["PATH"] = str(binary.parent) + os.pathsep + os.defpath
                    elif location == "explicit" and version is not None:
                        env["PIXI"] = str(binary)
                    result = subprocess.run(
                        ["sh", str(SCRIPTS / "posix/check-preinstalled-pixi.sh")],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(
                        result.returncode == 0,
                        version in (None, "0.82.0", "0.100.0"),
                        result.stderr,
                    )
                    if version is None:
                        self.assertIn("setup will install", result.stdout)
                        self.assertFalse(binary.exists())
                    else:
                        self.assertIn(f"pixi {version}", binary.read_text())
                        if result.returncode:
                            self.assertIn(">=0.82.0", result.stderr)
                            self.assertIn("self-update", result.stderr)
                            self.assertIn(str(binary), result.stderr)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_1138_windows_preflight_and_installer_reject_old_pixi(self) -> None:
        for version in ("0.69.0", "0.82.0", "0.100.0", "invalid", "0.82.0-rc.1"):
            for script in (
                SCRIPTS / "windows/check-preinstalled-pixi.ps1",
                ROOT / "scripts/bootstrap_windows_prereqs.ps1",
            ):
                with (
                    self.subTest(version=version, script=script.name),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    home = Path(directory)
                    env = _fake_pixi_env(home, version)
                    # As launched: the GUI runs the check with -File;
                    # install_windows.bat adds -PlainErrors to the bootstrap.
                    plain = (
                        ["-PlainErrors"] if script.name.startswith("bootstrap") else []
                    )
                    result = _pwsh(["-File", str(script), *plain], env)
                    self.assertEqual(
                        result.returncode == 0,
                        version in ("0.82.0", "0.100.0"),
                        result.stderr,
                    )
                    self.assertIn(f"pixi {version}", (home / "pixi").read_text())
                    if result.returncode:
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn(">=0.82.0", result.stderr)
                        self.assertIn("self-update", result.stderr)
                        # Just the message, not PowerShell's error record.
                        lines = result.stderr.strip().splitlines()
                        self.assertEqual(len(lines), 1, result.stderr)
                        self.assertTrue(lines[0].startswith("ERROR: "), result.stderr)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_1138_windows_installer_failure_stops_calling_scripts(self) -> None:
        bootstrap = str(ROOT / "scripts/bootstrap_windows_prereqs.ps1").replace(
            "'", "''"
        )
        for version in ("0.69.0", "0.82.0"):
            for caller in ("script", "command"):
                with (
                    self.subTest(version=version, caller=caller),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    home = Path(directory)
                    env = _fake_pixi_env(home, version)
                    body = f"& '{bootstrap}'\nWrite-Output 'CALLER CONTINUED'\n"
                    if caller == "script":
                        # As dev_setup.ps1 calls it.
                        wrapper = home / "caller.ps1"
                        wrapper.write_text("$ErrorActionPreference = 'Stop'\n" + body)
                        result = _pwsh(["-File", str(wrapper)], env)
                    else:
                        result = _pwsh(["-Command", body.replace("\n", "; ")], env)
                    if version == "0.69.0":
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertNotIn("CALLER CONTINUED", result.stdout)
                        self.assertIn("self-update", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn("CALLER CONTINUED", result.stdout)

    @unittest.skipIf(os.name == "nt", "POSIX setup script")
    def test_posix_preflight_allows_managed_old_pixi_to_update(self) -> None:
        for mode in ("embedded-on-path", "created-user-home"):
            with (
                self.subTest(mode=mode),
                tempfile.TemporaryDirectory() as directory,
            ):
                base = Path(directory)
                home = base / "home"
                install_dir = base / "runtime/wgsextract-cli"
                install_dir.mkdir(parents=True)
                if mode == "embedded-on-path":
                    binary = install_dir / ".pixi/bin/pixi"
                else:
                    binary = home / ".pixi/bin/pixi"
                    (install_dir / "install-layout.txt").write_text(
                        f"created_user_pixi_home\t{home / '.pixi'}\n",
                        encoding="utf-8",
                    )
                binary.parent.mkdir(parents=True, exist_ok=True)
                binary.write_text("#!/bin/sh\nprintf 'pixi 0.69.0\\n'\n")
                binary.chmod(0o755)
                env = {
                    **os.environ,
                    "HOME": str(home),
                    "PATH": str(binary.parent) + os.pathsep + os.defpath
                    if mode == "embedded-on-path"
                    else os.defpath,
                    "PIXI": "",
                    "WGSEXTRACT_INSTALL_DIR": str(install_dir),
                }
                result = subprocess.run(
                    ["sh", str(SCRIPTS / "posix/check-preinstalled-pixi.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Setup will update it", result.stdout)

                # Explicit PIXI override is never treated as managed.
                explicit = subprocess.run(
                    ["sh", str(SCRIPTS / "posix/check-preinstalled-pixi.sh")],
                    env={**env, "PIXI": str(binary)},
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(explicit.returncode, 1)
                self.assertIn("self-update", explicit.stderr)

        # Symlinked $install_dir/.pixi or unrecorded WGSEXTRACT_PIXI_HOME/BIN_DIR
        # must never treat an external Pixi as managed.
        for attack in ("symlink-embedded", "external-env-home", "external-env-bin"):
            with (
                self.subTest(attack=attack),
                tempfile.TemporaryDirectory() as directory,
            ):
                base = Path(directory)
                home = base / "home"
                external_home = base / "external-pixi"
                binary = external_home / "bin/pixi"
                binary.parent.mkdir(parents=True)
                binary.write_text("#!/bin/sh\nprintf 'pixi 0.69.0\\n'\n")
                binary.chmod(0o755)
                install_dir = base / "runtime/wgsextract-cli"
                install_dir.mkdir(parents=True)
                env = {
                    **os.environ,
                    "HOME": str(home),
                    "PATH": str(binary.parent) + os.pathsep + os.defpath,
                    "PIXI": "",
                    "WGSEXTRACT_INSTALL_DIR": str(install_dir),
                }
                if attack == "symlink-embedded":
                    (install_dir / ".pixi").symlink_to(
                        external_home, target_is_directory=True
                    )
                elif attack == "external-env-home":
                    env["WGSEXTRACT_PIXI_HOME"] = str(external_home)
                else:
                    env["WGSEXTRACT_PIXI_BIN_DIR"] = str(binary.parent)
                result = subprocess.run(
                    ["sh", str(SCRIPTS / "posix/check-preinstalled-pixi.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("self-update", result.stderr)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_windows_preflight_allows_owned_old_pixi_and_rejects_external(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            home = base / "home"
            install_dir = base / "runtime" / "wgsextract-cli"
            install_dir.mkdir(parents=True)
            install_id = "0123456789abcdef0123456789abcdef"
            (install_dir / ".wgsextract-install-id").write_text(
                install_id, encoding="ascii"
            )
            pixi_home = home / ".pixi"
            bin_dir = pixi_home / "bin"
            bin_dir.mkdir(parents=True)
            binary = _write_fake_pixi(bin_dir, "0.69.0")
            (pixi_home / ".wgsextract-owner").write_text(
                f"{install_id}\n{pixi_home.resolve()}", encoding="utf-8", newline="\n"
            )
            env = {
                **os.environ,
                "HOME": str(home),
                "USERPROFILE": str(home),
                "LOCALAPPDATA": str(base / "local"),
                "PIXI_HOME": str(pixi_home),
                "PIXI": "",
                "WGSEXTRACT_INSTALL_DIR": str(install_dir),
                "WGSEXTRACT_MSYS2_ROOT": str(base / "msys64"),
                "PATH": str(bin_dir) + os.pathsep + os.defpath,
            }
            owned = _pwsh(
                ["-File", str(SCRIPTS / "windows/check-preinstalled-pixi.ps1")], env
            )
            self.assertEqual(owned.returncode, 0, owned.stderr)
            self.assertIn("Setup will update it", owned.stdout)

            # Explicit PIXI override is still rejected even if pointing at owned Pixi.
            explicit = _pwsh(
                ["-File", str(SCRIPTS / "windows/check-preinstalled-pixi.ps1")],
                {**env, "PIXI": str(binary)},
            )
            self.assertEqual(explicit.returncode, 1)
            self.assertIn("self-update", explicit.stderr)

            # Removing the ownership marker turns it back into an external Pixi.
            (pixi_home / ".wgsextract-owner").unlink()
            external = _pwsh(
                ["-File", str(SCRIPTS / "windows/check-preinstalled-pixi.ps1")], env
            )
            self.assertEqual(external.returncode, 1)
            self.assertIn("self-update", external.stderr)

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_windows_bootstrap_updates_owned_old_pixi(self) -> None:
        for ownership in ("desktop-owner", "layout-record", "machine-scope"):
            with (
                self.subTest(ownership=ownership),
                tempfile.TemporaryDirectory() as directory,
            ):
                base = Path(directory).resolve()
                runtime = base / "runtime" / "wgsextract-cli"
                app = runtime / "app"
                scripts_dir = app / "scripts"
                scripts_dir.mkdir(parents=True)
                shutil.copy2(
                    ROOT / "scripts/bootstrap_windows_prereqs.ps1",
                    scripts_dir / "bootstrap_windows_prereqs.ps1",
                )
                (app / "pixi.toml").write_text(
                    '[workspace]\nrequires-pixi = ">=0.82.0"\n', encoding="utf-8"
                )
                home = base / "home"
                pixi_home = (
                    base / "ProgramFiles" / "WGSExtract" / "pixi"
                    if ownership == "machine-scope"
                    else home / ".pixi"
                )
                bin_dir = pixi_home / "bin"
                bin_dir.mkdir(parents=True)
                old_pixi = _write_fake_pixi(
                    bin_dir, "0.69.0", force_exe=(ownership == "machine-scope")
                )
                new_payload = _write_fake_pixi(
                    base / "downloads",
                    "0.84.1",
                    force_exe=(ownership == "machine-scope"),
                )
                new_sha = hashlib.sha256(new_payload.read_bytes()).hexdigest()

                if ownership == "desktop-owner":
                    install_id = "fedcba9876543210fedcba9876543210"
                    (runtime / ".wgsextract-install-id").write_text(
                        install_id, encoding="ascii"
                    )
                    (pixi_home / ".wgsextract-owner").write_text(
                        f"{install_id}\n{pixi_home.resolve()}",
                        encoding="utf-8",
                        newline="\n",
                    )
                elif ownership == "layout-record":
                    (app / "tmp").mkdir(parents=True)
                    (app / "tmp/.wgse-windows-install.json").write_text(
                        json.dumps({"root": str(app), "ownedPixi": str(old_pixi)}),
                        encoding="utf-8",
                    )

                env = {
                    **os.environ,
                    "HOME": str(home),
                    "USERPROFILE": str(home),
                    "LOCALAPPDATA": str(base / "local"),
                    "PIXI_HOME": str(pixi_home),
                    "PIXI": "",
                    "WGSEXTRACT_INSTALL_DIR": str(runtime),
                    "PATH": str(bin_dir) + os.pathsep + os.defpath,
                }
                args = [
                    "-File",
                    str(scripts_dir / "bootstrap_windows_prereqs.ps1"),
                    "-PlainErrors",
                    "-PixiInstallUrl",
                    str(new_payload),
                    "-PixiInstallSha256",
                    new_sha,
                ]
                if ownership == "machine-scope":
                    args.append("-MachineScope")
                result = _pwsh(args, env)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertIn("Pixi updated:", result.stdout)
                self.assertEqual(old_pixi.read_bytes(), new_payload.read_bytes())

    @unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
    def test_windows_rollback_syncs_updated_owned_pixi_hash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            runtime = base / "runtime" / "wgsextract-cli"
            app = runtime / "app"
            work_dir = runtime / "tmp" / "install.00000000000000000000000000000001"
            pixi_home = base / "home" / ".pixi"
            pixi_bin = pixi_home / "bin"
            for folder in (app, work_dir, pixi_bin):
                folder.mkdir(parents=True)
            install_id = "0123456789abcdef0123456789abcdef"
            (runtime / ".wgsextract-install-id").write_text(
                install_id, encoding="ascii"
            )
            (pixi_home / ".wgsextract-owner").write_text(
                f"{install_id}\n{pixi_home.resolve()}",
                encoding="utf-8",
                newline="\n",
            )
            pixi_exe = pixi_bin / "pixi.exe"
            pixi_exe.write_bytes(b"old-pixi-binary")
            old_hash = hashlib.sha256(pixi_exe.read_bytes()).hexdigest().upper()
            manifest_path = runtime / "install-manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "format": 1,
                        "installId": install_id,
                        "items": [
                            {
                                "type": "directory",
                                "path": str(pixi_home),
                                "ownedBy": "install_windows.bat",
                                "binaryHash": old_hash,
                            },
                            {
                                "type": "userPathEntry",
                                "path": str(pixi_bin),
                                "ownedBy": "install_windows.bat",
                                "binaryHash": old_hash,
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            journal = runtime / ".setup-transaction.json"
            journal.write_text(
                json.dumps(
                    {
                        "WorkDir": str(work_dir),
                        "HadApp": True,
                        "Environments": [],
                        "OwnedPixiHome": str(pixi_home),
                        "OwnedPixiPath": str(pixi_exe),
                        "OwnedPixiHashBefore": old_hash,
                    }
                ),
                encoding="utf-8",
            )
            # Simulate Pixi getting updated before a later setup step failed.
            pixi_exe.write_bytes(b"new-pixi-binary")
            new_hash = hashlib.sha256(pixi_exe.read_bytes()).hexdigest().upper()

            tx_script = str(SCRIPTS / "windows/setup-transaction.ps1").replace(
                "'", "''"
            )
            journal_arg = str(journal).replace("'", "''")
            app_arg = str(app).replace("'", "''")
            result = _pwsh(
                [
                    "-Command",
                    f". '{tx_script}'; Complete-AppSetupTransaction '{journal_arg}' '{app_arg}'",
                ],
                dict(os.environ),
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            updated = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["binaryHash"] for item in updated["items"]],
                [new_hash, new_hash],
            )
            self.assertFalse(journal.exists())


def _write_fake_pixi(directory: Path, version: str, *, force_exe: bool = False) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        if force_exe:
            csc = (
                Path(os.environ.get("WINDIR", r"C:\Windows"))
                / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            )
            if not csc.is_file():
                raise unittest.SkipTest("csc.exe unavailable to build fake pixi.exe")
            source = directory / f"_fake_pixi_{version}.cs"
            source.write_text(
                f'using System; class P {{ static void Main() {{ Console.WriteLine("pixi {version}"); }} }}\n',
                encoding="utf-8",
            )
            pixi = directory / "pixi.exe"
            subprocess.run(
                [str(csc), "/nologo", f"/out:{pixi}", str(source)],
                check=True,
                capture_output=True,
                text=True,
            )
            source.unlink()
            return pixi
        pixi = directory / "pixi.cmd"
        pixi.write_text(f"@echo off\r\necho pixi {version}\r\n", encoding="utf-8")
        return pixi
    pixi = directory / ("pixi.exe" if force_exe else "pixi")
    pixi.write_text(f"#!/bin/sh\nprintf 'pixi {version}\\n'\n", encoding="utf-8")
    pixi.chmod(0o755)
    return pixi


def _fake_pixi_env(home: Path, version: str) -> dict[str, str]:
    """An environment whose only Pixi is a fake on PATH reporting `version`."""
    binary = home / "pixi"
    binary.write_text(f"#!/bin/sh\nprintf 'pixi {version}\\n'\n")
    binary.chmod(0o755)
    return {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home),
        "PIXI_HOME": "",
        "PIXI": "",
        "WGSEXTRACT_MSYS2_ROOT": str(home / "msys64"),
        "PATH": str(home) + os.pathsep + os.defpath,
    }


def _pwsh(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(shutil.which("pwsh")), "-NoProfile", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


if __name__ == "__main__":
    unittest.main()
