from pathlib import Path

import platformdirs
import pytest

from tests.home_isolation import isolate_home


def test_2252_each_test_home_gets_its_own_platform_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each test home holds its own platform data directory, so parallel pytest
    workers never collide on server activity or state. On Windows platformdirs
    ignored the isolated LOCALAPPDATA (#2252)."""
    first = Path(platformdirs.user_data_dir("wgsextract"))
    assert first.is_relative_to(Path.home())
    isolate_home(monkeypatch, tmp_path / "another-worker")
    second = Path(platformdirs.user_data_dir("wgsextract"))
    assert second.is_relative_to(Path.home())
    assert second != first
