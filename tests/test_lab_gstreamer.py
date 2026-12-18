"""Real Linux desktop guest provisioning of GStreamer's shared registry."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.installlab import apt_cache
from scripts.installlab.docker_machine import DockerMachine

pytestmark = [
    pytest.mark.remote,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX Docker host"),
]
ROOT = Path(__file__).resolve().parents[1]


def test_linux_app_guest_provisions_gstreamer_registry_before_baseline(
    tmp_path: Path,
) -> None:
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Docker is not installed")
    daemon = subprocess.run(
        [docker, "info", "--format", "{{.OSType}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if daemon.returncode or daemon.stdout.strip() != "linux":
        pytest.skip("Docker's Linux engine is not available")

    results = tmp_path / "results"
    results.mkdir()
    machine = DockerMachine(
        f"wgse-lab-gst-{tmp_path.name}", results, ROOT / "scripts/installlab/guest"
    )
    machine.use_apt_cache = False
    machine.apt_profile = "linux-app"
    machine.prerequisites = apt_cache.LINUX_APP_PACKAGES
    with machine:
        # Provisioning, not the app or a rewritten inventory, creates this file.
        assert (
            machine.exec(
                {},
                'test -s "$HOME/.cache/gstreamer-1.0/registry.x86_64.bin" && '
                'test -O "$HOME/.cache/gstreamer-1.0/registry.x86_64.bin" && '
                'printf "%s" "$HOME" > /results/home.txt && '
                "sh /guest/inventory.sh /results/inventory-baseline.txt",
            )
            == 0
        )
        baseline = (results / "inventory-baseline.txt").read_text(encoding="utf-8")
        home = (results / "home.txt").read_text(encoding="utf-8")
        registry = f"file\t{home}/.cache/gstreamer-1.0/registry.x86_64.bin"
        assert registry in baseline.splitlines()
        assert (results / "gstreamer-plugins.txt").stat().st_size > 0
        # A second real initialization reuses the shared registry. All paths
        # remain visible to the ordinary inventory, including an extra file.
        assert (
            machine.exec(
                {},
                "gst-inspect-1.0 > /results/gstreamer-plugins-again.txt && "
                'touch "$HOME/.cache/gstreamer-1.0/unexpected-leftover" && '
                "sh /guest/inventory.sh /results/inventory-after.txt",
            )
            == 0
        )
        after = (results / "inventory-after.txt").read_text(encoding="utf-8")
        assert registry in after.splitlines()
        added = set(after.splitlines()) - set(baseline.splitlines())
        assert added == {f"file\t{home}/.cache/gstreamer-1.0/unexpected-leftover"}
