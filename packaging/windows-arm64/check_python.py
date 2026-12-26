"""Verify the qualification interpreter before it installs any packages."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from wgsextract_cli.core.windows_arm64 import (  # noqa: E402
    IMAGE_FILE_MACHINE_ARM64,
    native_windows_python_machine,
)

if __name__ == "__main__":
    machine = native_windows_python_machine()
    if machine != IMAGE_FILE_MACHINE_ARM64:
        sys.exit(f"Expected native ARM64 Python, found {machine:04X}: {sys.executable}")
    print(f"Native Windows ARM64 Python ({machine:04X}): {sys.executable}")
