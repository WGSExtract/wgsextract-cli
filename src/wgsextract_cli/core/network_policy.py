"""Outbound transfer policy and first-use consent, scoped to an operation."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType

from wgsextract_cli.core._network_mode import (
    DEFAULT_NETWORK_MODE as DEFAULT_NETWORK_MODE,
)
from wgsextract_cli.core._network_mode import resolve_network_mode
from wgsextract_cli.core.docs_links import doc_url
from wgsextract_cli.core.errors import PUBLIC_DATA_MISSING, CodedError
from wgsextract_cli.core.execution_context import bound, current
from wgsextract_cli.core.utils import UsageError
from wgsextract_cli.policy import load_default_policy

_NETWORK_MODES_POLICY = load_default_policy().network_links.network_modes

ORDERED_NETWORK_MODES: tuple[str, ...] = _NETWORK_MODES_POLICY.ordered_modes
NETWORK_MODE_RANK: Mapping[str, int] = MappingProxyType(
    {mode: rank for rank, mode in enumerate(ORDERED_NETWORK_MODES)}
)


class DownloadRequired(UsageError, CodedError):
    """Public data is missing and this operation has no download consent."""

    def __init__(self, message: str) -> None:
        super().__init__(PUBLIC_DATA_MISSING, message)


class NetworkRestricted(UsageError):
    """An outbound operation was refused by the selected network mode."""


def network_mode_rank(mode: str) -> int:
    """Return the restrictiveness rank of ``mode`` (0 = off, fail-closed on unknown)."""
    return NETWORK_MODE_RANK.get(mode, 0)


def more_restrictive_network_mode(first: str, second: str) -> str:
    """Return the stricter of two network modes according to central policy order."""
    return first if network_mode_rank(first) <= network_mode_rank(second) else second


def network_mode() -> str:
    from wgsextract_cli.core.config import settings

    return resolve_network_mode(settings, default=DEFAULT_NETWORK_MODE)


@contextmanager
def network_options(mode: str | None, allow_large: bool) -> Iterator[None]:
    context = current()
    with bound(
        network_mode=mode or context.network_mode,
        allow_large_download=allow_large or context.allow_large_download,
    ):
        yield


def require_network(operation: str, *, large: bool = True) -> None:
    """Check before opening a connection or launching a network-capable tool.

    Transfers are bulk by default; callers must identify small requests.
    This check never grants an operation's separate download or disclosure opt-in.
    """
    mode = network_mode()
    if (
        isinstance(mode, str)
        and mode == "low"
        and large
        and not current().allow_large_download
    ):
        raise NetworkRestricted(
            f"{operation}: --network low (network_mode in config.toml) "
            "requires --allow-large-download for this transfer."
        )
    if not isinstance(mode, str) or mode not in {"full", "low"}:
        raise NetworkRestricted(
            f"{operation}: network access is disabled by --network off "
            '(network_mode = "off" in config.toml).'
        )


def require_download(resource: str, download_command: str | None = None) -> None:
    """Refuse an implicit fetch before any server is contacted.

    Unscoped resource installers remain explicit Python download operations;
    CLI/API dispatch always binds a permission, inherited by worker threads.
    """
    context = current()
    if context.allow_downloads is not False:
        return
    command = context.result.command if context.result else "this command"
    hint = (
        f" Or download it first with '{download_command}'." if download_command else ""
    )
    raise DownloadRequired(
        f"Missing public reference data: {resource}. Rerun '{'wgsextract ' + command} "
        f"--download' to confirm the download (see {doc_url('privacy.md')}).{hint}"
    )
