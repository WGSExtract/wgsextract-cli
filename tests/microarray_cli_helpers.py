"""CLI fixtures for tests using the shared packaged-template cache."""

from collections.abc import Callable
from contextvars import Context

import pytest

from tests.fakes.in_process_cli import run_cli_in_process


@pytest.fixture
def cached_cli(
    packaged_templates: Context,
) -> Callable[[list[str]], tuple[int, str, str]]:
    def run(args: list[str]) -> tuple[int, str, str]:
        return packaged_templates.copy().run(run_cli_in_process, args)

    return run


@pytest.fixture
def merge_cli(
    cached_cli: Callable[[list[str]], tuple[int, str, str]],
) -> Callable[..., tuple[int, str, str]]:
    def merge(*args: object) -> tuple[int, str, str]:
        return cached_cli(["microarray", "merge", *(str(a) for a in args)])

    return merge
