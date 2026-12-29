"""Apply all native patches to complete pinned upstream files, offline."""

import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/deepvariant-port-patch-inputs.tar.gz"


@pytest.mark.skipif(shutil.which("patch") is None, reason="GNU patch is required")
def test_deepvariant_common_then_windows_patch_series(tmp_path):
    with tarfile.open(FIXTURE) as archive:
        archive.extractall(tmp_path, filter="data")
    for group in ("patches", "windows/patches"):
        patches = sorted((ROOT / "native/deepvariant" / group).glob("*.patch"))
        assert patches, group
        for patch in patches:
            options = ["--fuzz=0"] if group == "windows/patches" else []
            result = subprocess.run(
                ["patch", "-p1", "--batch", "--forward", *options, "-i", str(patch)],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert result.returncode == 0, (
                f"{patch.relative_to(ROOT)} failed:\n{result.stdout}\n{result.stderr}"
            )
