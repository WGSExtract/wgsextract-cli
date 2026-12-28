"""The mandatory tool probe must check the tool, not its output truncator."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("samtools", "bcftools", "tabix", "bwa", "minimap2", "fastp", "fastqc")


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="probe requires POSIX bash (not the Windows WSL launcher)",
)
@pytest.mark.parametrize("broken", [None, *TOOLS])
def test_verify_tools_checks_mandatory_exit_status(tmp_path, broken):
    for tool in TOOLS:
        status = 127 if tool == broken else (1 if tool == "bwa" else 0)
        path = tmp_path / tool
        path.write_text(f"#!/bin/sh\necho '{tool} probe'\nexit {status}\n")
        path.chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/verify_tools.sh")],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (broken is None), result.stdout
    if broken:
        assert "All mandatory tools verified successfully" not in result.stdout
