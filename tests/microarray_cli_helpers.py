"""CLI fixtures for tests using the shared packaged-template cache."""

import logging
from collections.abc import Callable
from contextvars import Context

import pytest

from wgsextract_cli.main import main


@pytest.fixture
def cached_cli(
    packaged_templates: Context,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[list[str]], tuple[int, str, str]]:
    def run(args: list[str]) -> tuple[int, str, str]:
        root = logging.getLogger()
        level = root.level
        with monkeypatch.context() as scoped:
            # The CLI replaces root handlers; don't let it close pytest's.
            scoped.setattr(root, "handlers", [])
            try:
                packaged_templates.copy().run(main, args)
                code = 0
            except SystemExit as exc:
                if not isinstance(exc.code, int):
                    raise
                code = exc.code
            finally:
                root.setLevel(level)
        out, err = capsys.readouterr()
        return code, out, err

    return run


@pytest.fixture
def merge_cli(
    cached_cli: Callable[[list[str]], tuple[int, str, str]],
) -> Callable[..., tuple[int, str, str]]:
    def merge(*args: object) -> tuple[int, str, str]:
        return cached_cli(["microarray", "merge", *(str(a) for a in args)])

    return merge
