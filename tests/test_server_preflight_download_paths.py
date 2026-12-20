"""Download route errors in the in-process preflight client (#2835)."""

from pathlib import Path

import pytest

from tests.server_preflight_client import _WorkerHarnessClient


@pytest.mark.parametrize("route", ["/data/downloads", "/ref/downloads"])
def test_unknown_download_kind_is_usage_not_route_advice(
    tmp_path: Path, route: str
) -> None:
    client = _WorkerHarnessClient([tmp_path])
    try:
        status, body = client.request("POST", route, {"kind": "typo", "id": "example"})
        assert status == 400
        assert body["error"]["code"] == "usage"
    finally:
        client.close()
