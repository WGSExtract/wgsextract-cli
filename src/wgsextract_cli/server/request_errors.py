"""HTTP request error type and path component guard shared across server modules."""

from __future__ import annotations

from pathlib import Path

from .transport import Error


class RequestError(Exception):
    """A request the server refuses: ``status`` is its HTTP status and
    ``code`` a stable machine-readable reason."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code

    def to_dict(self) -> Error:
        return {"error": {"code": self.code, "message": str(self)}}


def reject_parent_components(path: str | Path, *, field: str | None = None) -> None:
    if ".." in Path(path).parts:
        message = (
            f"{field!r} must not contain a '..' component."
            if field is not None
            else "Paths must not contain a '..' parent component."
        )
        raise RequestError(400, "usage", message)
