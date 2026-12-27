"""Run any CLI command in-process and read its result manifest."""

from __future__ import annotations

import json
from typing import Any

import pytest

from wgsextract_cli.main import main


def wgsextract_result(capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    """The ``--json`` result manifest of ``wgsextract ARGV``."""
    try:
        main([*argv, "--json"])
    except SystemExit:
        pass
    result: dict[str, Any] = json.loads(capsys.readouterr().out)
    return result
