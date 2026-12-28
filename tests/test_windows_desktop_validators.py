"""Desktop validation helpers, without installing or removing an application."""

import json
import os
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "gui/scripts"
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell validators")


def function_source(file, name):
    text = (SCRIPTS / file).read_text(encoding="utf-8")
    start = text.index(f"function {name} {{")
    end = text.find("\nfunction ", start + 1)
    # All selected helpers are followed by another function, or end the file.
    return text[start : end if end >= 0 else len(text)]


def powershell(tmp_path, source):
    script = tmp_path / "probe.ps1"
    script.write_text('$ErrorActionPreference = "Stop"\n' + source, encoding="utf-8")
    return subprocess.run(
        [shutil.which("pwsh"), "-NoProfile", "-File", str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )


def test_3161_clean_install_forwards_broker(tmp_path):
    (tmp_path / "validate-windows-tauri-lifecycle.ps1").touch()
    source = function_source("validate-windows-clean-install.ps1", "Invoke-Lifecycle")
    source += f"""
$script:LogDirectory = '{tmp_path.as_posix()}'
$script:PwshPath = 'Capture-Lifecycle'
$InstallScope = 'CurrentUser'
$WorkspaceDirectory = 'workspace'
$LifecycleTimeoutSeconds = 10
$AdminTaskName = 'private-broker'
$AdminQueueDirectory = 'private-queue'
$InstallerPath = ''
$KeepInstalled = $false
function Write-Stage {{}}
function Assert-LifecycleSummary {{}}
function Capture-Lifecycle {{ $args | ConvertTo-Json -Compress; $global:LASTEXITCODE = 0 }}
Invoke-Lifecycle -CycleIndex 1
"""
    result = powershell(tmp_path, source)
    assert result.returncode == 0, result.stderr
    args = json.loads(result.stdout)
    assert args[args.index("-AdminTaskName") + 1] == "private-broker"
    assert args[args.index("-AdminQueueDirectory") + 1] == "private-queue"


@pytest.mark.parametrize("cycles", [0, -1])
def test_3161_clean_install_rejects_empty_cycles(tmp_path, cycles):
    text = (SCRIPTS / "validate-windows-clean-install.ps1").read_text()
    parameters = text[
        text.index("[CmdletBinding()]") : text.index("$ErrorActionPreference")
    ]
    result = powershell(
        tmp_path, f"function Probe {{\n{parameters}\n'ran'\n}}\nProbe -Cycles {cycles}"
    )
    assert result.returncode != 0
    assert "ran" not in result.stdout
    assert "Cycles" in result.stderr


def test_3161_update_process_selection_excludes_ancestors_and_shells(tmp_path):
    source = function_source("validate-windows-tauri-update.ps1", "Get-TargetProcesses")
    source += """
function Get-CimInstance {
    @(
        [pscustomobject]@{ProcessId=$PID;ParentProcessId=42;Name='pwsh.exe';CommandLine='WGSExtract harness'},
        [pscustomobject]@{ProcessId=42;ParentProcessId=1;Name='pwsh.exe';CommandLine='WGSExtract parent'},
        [pscustomobject]@{ProcessId=77;ParentProcessId=1;Name='pwsh.exe';CommandLine='WGSExtract unrelated'},
        [pscustomobject]@{ProcessId=88;ParentProcessId=1;Name='wgsextract-gui.exe';CommandLine='WGSExtract app'}
    )
}
@(Get-TargetProcesses -AppName WGSExtract).ProcessId | ConvertTo-Json -Compress
"""
    result = powershell(tmp_path, source)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == 88


@pytest.mark.parametrize("machine", ["8664", None, "014C"])
def test_3161_arm64_requires_x86_uninstaller_row(tmp_path, machine):
    # Execute the real qualification function with an audit report fixture.
    scripts = tmp_path / "gui/scripts"
    scripts.mkdir(parents=True)
    audit = tmp_path / "scripts/audit_windows_arm64.ps1"
    audit.parent.mkdir()
    directory = tmp_path / "app"
    directory.mkdir()
    uninstaller = str(directory / "uninstall.exe")
    report = {
        "files": [] if machine is None else [{"path": uninstaller, "machine": machine}],
        "failures": [uninstaller],
    }
    fixture = tmp_path / "audit.json"
    fixture.write_text(json.dumps(report))
    audit.write_text(
        f"param($Prefix,$ProcessIds,$Report)\nCopy-Item '{fixture}' $Report\n"
    )
    source = function_source("windows-arm64-lifecycle.ps1", "Assert-NativeArm64App")
    source += f"""
function Get-CimInstance {{ @([pscustomobject]@{{Name='wgsextractd.exe';ProcessId=2}}, [pscustomobject]@{{Name='msedgewebview2.exe';ProcessId=3}}) }}
Assert-NativeArm64App -Directory '{directory}' -AppProcessId 1 -Report '{tmp_path / "report.json"}'
"""
    result = powershell(scripts, source)
    assert (result.returncode == 0) == (machine == "014C"), (
        result.stdout + result.stderr
    )


def test_3161_uninstall_stream_deadline_checks_continuous_lines(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(40):
                    self.wfile.write(b'{"type":"output","text":"progress"}\n')
                    self.wfile.flush()
                    time.sleep(0.1)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        source = function_source(
            "validate-windows-tauri-lifecycle.ps1", "Invoke-UninstallValidation"
        )
        source += f"""
$SetupTimeoutSeconds = 1
$UninstallLog = '{tmp_path / "uninstall.log"}'
$UninstallSummary = '{tmp_path / "summary.json"}'
function Write-Utf8File {{ param($LiteralPath,$Value) [IO.File]::WriteAllText($LiteralPath,$Value) }}
Invoke-UninstallValidation -Port {server.server_port} -Token test
"""
        try:
            result = powershell(tmp_path, source)
        finally:
            server.shutdown()
            thread.join()
    assert result.returncode != 0
    assert "uninstall timeout" in result.stderr


def test_3161_update_process_selection_includes_legacy_install_sidecars(tmp_path):
    source = function_source("validate-windows-tauri-update.ps1", "Get-TargetProcesses")
    source += r"""
function Get-ItemProperty {
    [pscustomobject]@{InstallLocation='C:\Apps\WGSExtract'}
}
function Get-CimInstance {
    @(
        [pscustomobject]@{ProcessId=$PID;ParentProcessId=42;Name='pwsh.exe';ExecutablePath='C:\Apps\WGSExtract\pwsh.exe'},
        [pscustomobject]@{ProcessId=42;ParentProcessId=1;Name='node.exe';ExecutablePath='C:\Apps\WGSExtract\node\node.exe'},
        [pscustomobject]@{ProcessId=77;ParentProcessId=1;Name='node.exe';ExecutablePath='C:\Apps\WGSExtract-other\node.exe'},
        [pscustomobject]@{ProcessId=88;ParentProcessId=1;Name='node.exe';ExecutablePath='c:\apps\wgsextract\node\node.exe'},
        [pscustomobject]@{ProcessId=99;ParentProcessId=1;Name='uninstall.exe';ExecutablePath='C:\Apps\WGSExtract\uninstall.exe'}
    )
}
@(Get-TargetProcesses -AppName WGSExtract).ProcessId | ConvertTo-Json -Compress
"""
    result = powershell(tmp_path, source)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == 88
