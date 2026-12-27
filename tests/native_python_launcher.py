"""Native ARM64 entry point for Python stand-in tools; no product guard bypass."""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.windows_arm64 import assert_arm64_pe

_cache: Path | None = None
_go: str | None = None


def configure_native_python_launcher(cache: Path) -> None:
    global _cache, _go
    _cache = cache
    _go = shutil.which("go")


def native_python_launcher() -> Path:
    if _cache is None:
        raise RuntimeError(
            "Native Python tool launcher needs the pytest session cache."
        )
    if _go is None:
        raise RuntimeError(
            "Native Windows ARM64 stand-in tools require the locked native Go compiler."
        )
    assert_arm64_pe(Path(_go))
    _cache.mkdir(parents=True, exist_ok=True)
    target = _cache / "python-tool.exe"
    with build_lock(str(_cache / "build.lock")):
        if not target.is_file():
            with tempfile.TemporaryDirectory(dir=_cache, prefix="build-") as temporary:
                output = Path(temporary) / "python-tool.exe"
                result = subprocess.run(
                    [
                        _go,
                        "build",
                        "-trimpath",
                        "-p",
                        "1",
                        "-o",
                        str(output),
                        "./internal/runner/testdata/python_tool",
                    ],
                    cwd=Path(__file__).resolve().parents[1] / "daemon",
                    env={
                        **os.environ,
                        "GOTOOLCHAIN": "local",
                        "GOPROXY": "off",
                        "GOCACHE": str(_cache / "go-build"),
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
