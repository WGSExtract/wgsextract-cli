"""Setup event conversion failures survive app cleanup."""

import os
import re
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("platform", "function"), [("linux", "app_setup"), ("macos", "tauri_setup")]
)
def test_event_conversion_failure_survives_cleanup(tmp_path, platform, function):
    source = (
        Path(__file__).resolve().parents[1]
        / f"scripts/installlab/guest/gui-{platform}.sh"
    ).read_text()
    body = re.search(rf"^{function}\(\) \{{.*?^\}}", source, re.M | re.S).group()
    events = tmp_path / "setup-events.ndjson"
    events.write_text('malformed\n{"type":"complete","result":{"status":"ok"}}\n')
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
    assert result.returncode != 0
