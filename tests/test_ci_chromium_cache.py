"""Chromium archive identity does not require installed node_modules."""

import json
from pathlib import Path

import pytest

from scripts.ci_chromium_cache import cache_key

CI_POLICY = True


def write_lock(root: Path, app: str, version: object, other: str = "1") -> None:
    path = root / "gui" / app / "package-lock.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "packages": {
                    "node_modules/playwright-core": {"version": version},
                    "node_modules/unrelated": {"version": other},
                }
            }
        )
    )


@pytest.mark.parametrize("app", ["app", "next"])
def test_locked_browser_versions_invalidate_without_unrelated_lock_churn(
    tmp_path: Path, app: str
) -> None:
    for project in ("app", "next"):
        write_lock(tmp_path, project, "1.50.0")
    before = cache_key(tmp_path, "Linux", "X64")
    write_lock(tmp_path, app, "1.50.0", other="2")
    assert cache_key(tmp_path, "Linux", "X64") == before
    if app == "app":
        assert cache_key(tmp_path, "macOS", "X64") != before
        assert cache_key(tmp_path, "Linux", "ARM64") != before
    write_lock(tmp_path, app, "1.51.0")
    assert cache_key(tmp_path, "Linux", "X64") != before
    write_lock(tmp_path, app, None)
    with pytest.raises(ValueError, match="Missing locked"):
        cache_key(tmp_path, "Linux", "X64")
