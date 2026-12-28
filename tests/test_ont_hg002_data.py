"""Deadlines for the remote truth fixture builder."""

import subprocess
import sys

import pytest

from scripts import ont_hg002_data


def test_3155_truth_region_has_deadline(monkeypatch):
    original = subprocess.run

    def stalled_child(command, **kwargs):
        assert 0 < kwargs.get("timeout", 0) <= 600
        assert "chr20:11-20" in command
        kwargs["timeout"] = 0.05
        return original([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)

    monkeypatch.setattr(ont_hg002_data.subprocess, "run", stalled_child)
    with pytest.raises(subprocess.TimeoutExpired):
        ont_hg002_data._truth("https://example.org/truth.vcf.gz", (10, 20))
