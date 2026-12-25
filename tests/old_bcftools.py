"""bcftools 1.24, which the Windows ARM64 candidate provides (#3049)."""

import shutil
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.dependencies import clear_tool_caches


def use_bcftools_124(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Put a bcftools first on PATH that reports 1.24 and, like 1.24, rejects
    ``sort --threads``. Windows keeps its installed tool: 1.24 on ARM64."""
    if sys.platform == "win32":
        return
    folder.mkdir()
    wrapper = folder / "bcftools"
    wrapper.write_text(
        f"""#!{sys.executable}
import os, sys
if sys.argv[1:] == ["--version"]:
    print("bcftools 1.24\\nUsing htslib 1.24")
    sys.exit()
if sys.argv[1:2] == ["sort"] and "--threads" in sys.argv:
    sys.exit("sort: unrecognized option '--threads'")
os.execv({shutil.which("bcftools")!r}, ["bcftools", *sys.argv[1:]])
""",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder), prepend=":")
    clear_tool_caches()  # An earlier run may have looked up the real bcftools.
