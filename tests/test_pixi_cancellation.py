"""A completed Pixi query does not override its caller's cancellation."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.fakes.pixi import FakePixi, gate_pixi_query
from tests.fakes.pixi import fake_pixi as fake_pixi
from wgsextract_cli import api
from wgsextract_cli.core import execution_context, pixi_tools
from wgsextract_cli.core.pixi_lock import coalesced_package_query


@pytest.mark.parametrize("query_error", [False, True], ids=["answer", "error"])
def test_1938_completed_pixi_list_does_not_override_cancellation(
    query_error: bool,
) -> None:
    owner = api.CancelToken()
    key = ("test-1938", "t1k")

    def finish() -> frozenset[str]:
        owner.cancel()
        if query_error:
            raise ValueError("unusable query answer")
        return frozenset({"t1k"})

    with execution_context.bound(cancel=owner), pytest.raises(api.Cancelled):
        coalesced_package_query(key, finish)
    assert coalesced_package_query(key, lambda: frozenset({"gatk"})) == {"gatk"}


def test_1938_unusable_pixi_info_does_not_override_cancellation(
    fake_pixi: FakePixi, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = fake_pixi.env("t1k", locked=("t1k",))
    fake_pixi.set(info_stdout="invalid JSON")
    owner = api.CancelToken()
    reached, release = gate_pixi_query(monkeypatch, owner, "info", output_ready=True)

    def query(cancel: api.CancelToken) -> Path | None:
        with execution_context.bound(cancel=cancel):
            return pixi_tools.pixi_env_prefix("t1k")

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(query, owner)
        try:
            assert reached.wait(timeout=10)
            owner.cancel()
        finally:
            release.set()
        with pytest.raises(api.Cancelled):
            result.result(timeout=10)

        fake_pixi.set(info_stdout=None)
        retry = api.CancelToken()
        try:
            assert executor.submit(query, retry).result(timeout=10) == prefix
        finally:
            retry.cancel()
