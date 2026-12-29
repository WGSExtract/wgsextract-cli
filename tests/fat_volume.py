"""A real mounted volume without hard links, as on exFAT external drives."""

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


def _disk_image(hdiutil: str, *command: str) -> None:
    done = subprocess.run(
        [hdiutil, *command, "-quiet"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if done.returncode:
        pytest.skip(f"hdiutil {command[0]} failed: {done.stderr.strip()}")


@pytest.fixture(scope="session")
def exfat_mount(
    tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest
) -> Iterator[Path]:
    """Mount a private writable copy of the run's blank exFAT image per worker."""
    hdiutil = shutil.which("hdiutil")
    if sys.platform != "darwin" or hdiutil is None:
        pytest.skip("mounting an exFAT image without root needs macOS hdiutil")

    import fcntl

    work = tmp_path_factory.mktemp("exfat")
    image, mount = work / "exfat.dmg", work / "mount"
    basetemp = tmp_path_factory.getbasetemp()
    run_root = basetemp.parent if hasattr(request.config, "workerinput") else basetemp
    template = run_root / ".exfat-template.dmg"
    # Formatting uses Disk Arbitration too. Run it once, without competing
    # format requests from xdist workers or sharing a writable mounted image.
    with template.with_suffix(".lock").open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not template.exists():
            _disk_image(
                hdiutil,
                "create",
                "-size",
                "8m",
                "-fs",
                "ExFAT",
                "-volname",
                "WGSE",
                "-nospotlight",
                str(image),
            )
            image.replace(template)
    shutil.copyfile(template, image)
    _disk_image(hdiutil, "attach", "-nobrowse", "-mountpoint", str(mount), str(image))
    try:
        yield mount
    finally:
        diagnostics: list[str] = []
        for attempt in range(1, 3):
            done = subprocess.run(
                [hdiutil, "detach", "-force", str(mount)],
                capture_output=True,
                timeout=120,
            )
            if done.returncode == 0:
                break
            diagnostics.append(
                f"attempt {attempt} (exit {done.returncode}): "
                f"stdout: {done.stdout.decode('utf-8', 'replace').strip()}; "
                f"stderr: {done.stderr.decode('utf-8', 'replace').strip()}"
            )
        else:
            raise RuntimeError(
                f"hdiutil detach failed for {mount}: " + "\n".join(diagnostics)
            )


@pytest.fixture
def exfat_volume(exfat_mount: Path) -> Iterator[Path]:
    """Give each test an empty directory on the worker's mounted volume."""
    with tempfile.TemporaryDirectory(dir=exfat_mount) as folder:
        yield Path(folder)
