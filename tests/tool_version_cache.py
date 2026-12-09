"""Module-scoped tool-version probe reuse for tests that run real CLI tools."""

from collections.abc import Iterator

import pytest

from wgsextract_cli.core.dependencies import tool_versions


@pytest.fixture(scope="module")
def _module_tool_versions() -> dict[tuple[str, ...], tuple[tuple[object, ...], str]]:
    return {}


@pytest.fixture
def reuse_tool_versions(
    _module_tool_versions: dict[tuple[str, ...], tuple[tuple[object, ...], str]],
) -> Iterator[None]:
    """Reuse fingerprinted real tool version probes across tests in one module."""
    tool_versions.update(_module_tool_versions)
    try:
        yield
    finally:
        _module_tool_versions.update(tool_versions)
