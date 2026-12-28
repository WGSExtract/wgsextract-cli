"""Setup event conversion failures survive app cleanup."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX guest script")
@pytest.mark.parametrize("malformed", [True, False])
@pytest.mark.parametrize(
    ("platform", "function"), [("linux", "app_setup"), ("macos", "tauri_setup")]
)
def test_event_conversion_failure_survives_cleanup(
    tmp_path, platform, function, malformed
):
    source = (
        Path(__file__).resolve().parents[1]
        / f"scripts/installlab/guest/gui-{platform}.sh"
    ).read_text()
    body = re.search(rf"^{function}\(\) \{{.*?^\}}", source, re.M | re.S).group()
    events = tmp_path / "setup-events.ndjson"
    events.write_text(
        ("malformed\n" if malformed else "")
        + '{"type":"complete","result":{"status":"ok"}}\n'
    )
    script = (
        "app_launched() { :; }; await_setup() { :; }; close_app() { echo cleaned; }; screencapture() { :; };\n"
        + body
        + f"\n{function}"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ,
            "R": str(tmp_path),
            "APP_DATA": str(tmp_path / "app"),
            "APP_BIN": "/bin/true",
            "APP": str(tmp_path),
            "events": str(events),
        },
        capture_output=True,
        text=True,
    )
    assert "cleaned" in result.stdout
    assert (result.returncode != 0) is malformed
