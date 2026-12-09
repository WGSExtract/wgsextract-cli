from pathlib import Path

import pytest

from tests.home_isolation import isolate_home
from wgsextract_cli.server.job_admission import job_admission


def test_2252_a_removal_in_one_test_home_never_refuses_jobs_in_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each test home holds its own server-activity folder, so a removal job
    in one pytest worker can't refuse another worker's jobs as in_use. On
    Windows platformdirs ignored the isolated LOCALAPPDATA (#2252)."""
    with job_admission(exclusive=True):
        activity = sorted(Path.home().rglob("server-activity/remove-*"))
        assert len(activity) == 1, activity
        isolate_home(monkeypatch, tmp_path / "another-worker")
        with job_admission(exclusive=False):
            assert sorted(Path.home().rglob("server-activity/job-*"))
