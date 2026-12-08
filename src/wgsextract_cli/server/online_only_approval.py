"""Bind an online-only approval to the exact files its refusal disclosed (#2375).

Admission refuses a job that would read Windows online-only files with 409
``file_online_only``, naming them and a digest of the list. The client
approves by sending ``allow_online_only=1`` with that digest as
``online_only_digest``. Admission recomputes the list for the approving
request and refuses again, with the new list, unless the digests match: a
file that became online-only, a different FASTA or a changed path in between
is never approved without being shown.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from pathlib import Path

from wgsextract_cli.core import execution_context

from .operations import RequestError
from .transport import Error

QUERY = "online_only_digest"


def online_only_digest(paths: Iterable[Path]) -> str:
    """SHA-256 of the sorted, distinct ``online_only_key``s of ``paths``."""
    keys = sorted({execution_context.online_only_key(path) for path in paths})
    # Paths can't contain NUL; surrogateescape keeps undecodable POSIX names.
    return hashlib.sha256(
        "\0".join(keys).encode("utf-8", "surrogateescape")
    ).hexdigest()


class OnlineOnlyRefused(RequestError):
    """409 ``file_online_only`` naming the files and the digest that approves
    exactly them."""

    def __init__(self, paths: Sequence[Path], *, changed: bool) -> None:
        names = ", ".join(path.name for path in paths)
        message = f"Make {names} available on this device first."
        if changed:
            message = (
                "The online-only files changed since they were approved; "
                f"review them again. {message}"
            )
        super().__init__(409, "file_online_only", message)
        self.files = [path.name for path in paths]
        self.digest = online_only_digest(paths)

    def to_dict(self) -> Error:
        return {
            **super().to_dict(),
            "online_only": {"files": self.files, "digest": self.digest},
        }


def require_online_only_approval(
    paths: Sequence[Path], *, allow_online_only: bool, digest: str | None
) -> None:
    """Refuse ``paths`` unless the request approved exactly this list."""
    if paths and not (allow_online_only and digest == online_only_digest(paths)):
        raise OnlineOnlyRefused(paths, changed=allow_online_only and digest is not None)
