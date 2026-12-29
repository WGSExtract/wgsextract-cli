"""Share Chromium archives by both locked Playwright versions, before npm install."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


def cache_key(root: Path, runner_os: str, runner_arch: str) -> str:
    versions = []
    for app in ("app", "next"):
        lock = json.loads((root / "gui" / app / "package-lock.json").read_bytes())
        version = lock["packages"]["node_modules/playwright-core"]["version"]
        if not isinstance(version, str) or not version:
            raise ValueError(f"Missing locked playwright-core version in {app}")
        versions.append(version)
    digest = hashlib.sha256(json.dumps(versions).encode()).hexdigest()
    return f"gui-chromium-v3-{runner_os}-{runner_arch}-{digest}"


if __name__ == "__main__":
    print(
        f"key={cache_key(Path.cwd(), os.environ['RUNNER_OS'], os.environ['RUNNER_ARCH'])}"
    )
