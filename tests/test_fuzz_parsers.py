"""Fuzz harness argument validation."""

import pytest

from scripts import fuzz_parsers


@pytest.mark.parametrize("limit", ["0", "-1"])
def test_nonpositive_failure_limit_rejected_before_targets(monkeypatch, limit):
    monkeypatch.setattr(
        fuzz_parsers, "run_target", lambda *a, **k: pytest.fail("target started")
    )
    assert fuzz_parsers.main(["--max-failures", limit]) == 2
