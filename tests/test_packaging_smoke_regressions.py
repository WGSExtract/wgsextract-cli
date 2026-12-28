"""Regression cases for the standalone native-package qualification commands."""

import ctypes
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SMOKE = ROOT / "packaging/windows-arm64/tests"


def test_vep_requires_nonempty_info_annotation(tmp_path):
    path = tmp_path / "golden.vcf"
    path.write_text("1\t1\tCSQ=bogus\tA\tC\t.\tPASS\tCSQ=\n" * 990)
    result = subprocess.run(
        [sys.executable, str(ROOT / "packaging/vep-rs/check_vcf.py"), str(path)],
        capture_output=True,
    )
    assert result.returncode == 1


def test_fastqc_cannot_reuse_old_report(tmp_path, monkeypatch):
    report = tmp_path / "arm236_fastqc/fastqc_data.txt"
    report.parent.mkdir()
    report.write_text("Total Sequences\t100\nSequence length\t150\n")
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import sys\nif '--fast5' in sys.argv:\n sys.stderr.write('HDF5 JNI is not qualified'); sys.exit(1)\n"
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smoke",
            "--launcher",
            str(launcher),
            "--java",
            sys.executable,
            "--output",
            str(tmp_path),
        ],
    )
    with pytest.raises(FileNotFoundError):
        runpy.run_path(str(SMOKE / "fastqc_smoke.py"), run_name="__main__")


def test_curl_ignores_proxy_for_loopback(tmp_path, monkeypatch):
    curl = shutil.which("curl")
    assert curl is not None
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setattr(
        sys, "argv", ["smoke", "--curl", curl, "--output", str(tmp_path)]
    )
    runpy.run_path(str(SMOKE / "curl_smoke.py"), run_name="__main__")
    assert (tmp_path / "result.json").exists()


@pytest.mark.skipif(
    os.name == "nt", reason="standalone truth check; Windows CLI requires ARM64 PE"
)
def test_bwa_rejects_duplicate_mates(tmp_path, monkeypatch):
    module = runpy.run_path(str(SMOKE / "bwa_smoke.py"))

    def align(args, **kwargs):
        if args[1] == "mem":
            reads = Path(args[-2]).read_text(encoding="utf-8").splitlines()
            for index in range(0, len(reads), 4):
                name = reads[index][1:].split()[0].removesuffix("/1")
                # The fixture name encodes the left start; see generated truth.
                pos = (index // 4) * 11
                row = f"{name}\t99\tchr1\t{pos + 1}\t60\t150M\t=\t0\t0\t{reads[index + 1]}\t{reads[index + 3]}\tNM:i:0\n"
                kwargs["stdout"].write((row * 2).encode())
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", align)
    with pytest.raises(RuntimeError, match="mate|identit"):
        module["run"](tmp_path / "bwa", tmp_path / "out", None)


def test_avx512bw_requires_bw_capability(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "packaging/windows"))
    module = runpy.run_path(str(ROOT / "packaging/windows/native_paths.py"))
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(
            kernel32=SimpleNamespace(IsProcessorFeaturePresent=lambda flag: flag == 41)
        ),
        raising=False,
    )
    assert module["unsupported_cpu"](Path("bwa-mem2.avx512bw.exe")) is not None


@pytest.mark.skipif(os.name != "nt", reason="Windows process and PowerShell smoke")
def test_samblaster_deadline_with_open_stdout(tmp_path):
    launcher = tmp_path / "hang.exe"
    code = "public class Hang { public static void Main() { System.Console.In.ReadToEnd(); System.Threading.Thread.Sleep(60000); } }"
    subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"Add-Type -TypeDefinition '{code}' -OutputAssembly '{launcher}' -OutputType ConsoleApplication",
        ],
        check=True,
        capture_output=True,
    )
    result = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-File",
            str(SMOKE / "samblaster_smoke.ps1"),
            "-Executable",
            str(launcher),
            "-Output",
            str(tmp_path / "out"),
        ],
        capture_output=True,
        timeout=20,
    )
    assert result.returncode != 0
    assert b"timed out" in result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows live module audit")
def test_python_audit_waits_for_delayed_imports(tmp_path, monkeypatch):
    (tmp_path / "ssl.py").write_text("import time; time.sleep(2); import _ssl\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "audit_windows_arm64.ps1").write_text("""
param($Prefix, $ProcessIds, $Report)
$modules = @((Get-Process -Id $ProcessIds[0]).Modules | ForEach-Object { @{path=$_.FileName} })
if (-not ($modules | Where-Object { $_.path -like '*_ssl.pyd' })) { throw 'extensions not loaded' }
@{processes=@(@{modules=$modules})} | ConvertTo-Json -Depth 8 | Set-Content $Report
""")
    recipe = (SMOKE.parent / "recipes/python-source/build.ps1").read_text()
    tail = recipe[recipe.index("$native =") :]
    setup = f"$ErrorActionPreference='Stop'; $env:PREFIX='{Path(sys.executable).parent}'; $repo='{tmp_path}'; $evidence='{tmp_path}'; "
    script = tmp_path / "audit-test.ps1"
    script.write_text(setup + tail)
    result = subprocess.run(
        ["powershell", "-NoProfile", "-File", str(script)],
        capture_output=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
