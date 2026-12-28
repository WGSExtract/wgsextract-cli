"""Exercise guest collection failures without installing packages."""

import os
import subprocess
from pathlib import Path

import pytest

from scripts.installlab import lab

GUEST = Path(__file__).resolve().parents[1] / "scripts/installlab/guest"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX guest scripts")


def test_3155_inventory_reports_unallocatable_diagnostics(tmp_path):
    text = (GUEST / "inventory.sh").read_text()
    functions = text[text.index("walk() {") : text.index("\n{\n    list_tree")]
    result = subprocess.run(
        [
            "sh",
            "-c",
            'set -u\nexclude=""\nmktemp() { /usr/bin/mktemp "$HOME/missing/diag.XXXXXX"; }\n'
            + functions
            + '\nlist_tree "$HOME" 1',
        ],
        env={**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path / "missing")},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert "error\tinventory" in result.stdout


@pytest.mark.parametrize("failed", ["install", "window", "remove"])
def test_3155_control_records_failed_standin_steps(tmp_path, failed):
    text = (GUEST / "gui-linux.sh").read_text()
    start = text.index('if [ "$MODE" = "control" ]; then')
    control = text[start : text.index("\nfi", start) + 3]
    (tmp_path / "evidence").mkdir()
    harness = """
R="$1"; EVIDENCE="$R/evidence"; HERE="$R"; MODE=control
snapshot() { printf 'dir\\t%s\\n' "$R" > "$R/inventory-$1.txt"; }
report_apt_outage() { :; }
mark() { :; }
user_apt() { [ "$1" != "$FAILED" ]; }
xvfb-run() { echo 'page loaded: True'; [ "$FAILED" != window ]; }
"""
    step = text[text.index("step() {") :].split("\n}\n", 1)[0] + "\n}\n"
    result = subprocess.run(
        [
            "bash",
            "-c",
            harness + step + "\nsnapshot baseline\n" + control,
            "sh",
            str(tmp_path),
        ],
        env={**os.environ, "FAILED": failed},
        capture_output=True,
        timeout=10,
    )
    assert (tmp_path / "control-window.log").exists(), result.stderr
    (tmp_path / "lab-run.json").write_text('{"product":"gui"}')
    assert not lab.report_control(tmp_path, "linux")


def test_3155_inventory_reports_diagnostics_redirect_failure(tmp_path):
    import shutil

    shell = shutil.which("dash")
    if shell is None:
        pytest.skip("redirection of a special builtin needs dash")
    text = (GUEST / "inventory.sh").read_text()
    functions = text[text.index("walk() {") : text.index("\n{\n    list_tree")]
    # A directory cannot be opened for diagnostic output, even as root.
    result = subprocess.run(
        [
            shell,
            "-c",
            'set -u\nexclude=""\nmktemp() { printf "%s\\n" "$HOME"; }\n'
            + functions
            + '\nlist_tree "$HOME" 1',
        ],
        env={**os.environ, "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert "error\tinventory" in result.stdout
