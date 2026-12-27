"""Native ARM64 entry point for Python stand-in tools; no product guard bypass."""

import os
import subprocess
import tempfile
from pathlib import Path

from tests.native_launcher_session import launcher_build_inputs
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.windows_arm64 import assert_arm64_pe

_PACKAGE = (
    Path(__file__).resolve().parents[1] / "daemon/internal/runner/testdata/python_tool"
)


def native_python_launcher() -> Path:
    cache, go = launcher_build_inputs()
    assert_arm64_pe(Path(go))
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / "python-tool.exe"
    with build_lock(str(cache / "build.lock")):
        if not target.is_file():
            with tempfile.TemporaryDirectory(dir=cache, prefix="build-") as temporary:
                output = Path(temporary) / "python-tool.exe"
                result = subprocess.run(
                    [go, "build", "-trimpath", "-p", "1", "-o", str(output), "."],
                    cwd=_PACKAGE,
                    env={
                        **os.environ,
                        "GOTOOLCHAIN": "local",
                        "GOPROXY": "off",
                        "GOCACHE": str(cache / "go-build"),
                        "GOSUMDB": "off",
                        "GOOS": "windows",
                        "GOARCH": "arm64",
                        "CGO_ENABLED": "0",
                    },
                    check=False,
                    capture_output=True,
                    timeout=60,
                )
                if result.returncode:
                    detail = result.stderr.decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"Go launcher build failed ({result.returncode}): {detail}"
                    )
                assert_arm64_pe(output)
                output.replace(target)
    return target
