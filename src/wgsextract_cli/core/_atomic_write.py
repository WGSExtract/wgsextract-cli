"""Leaf atomic file writer shared by configuration modules without pulling in core.atomic_output."""

from __future__ import annotations

import os
import stat
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

from wgsextract_cli.core.paths import PathInput


class _Unset:
    pass


_UNSET = _Unset()


def _atomic_write_impl(
    path: PathInput,
    data: bytes,
    *,
    new_mode: int = 0o600,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Replace ``path`` with ``data`` atomically. An existing file keeps its
    permissions; a new one gets ``new_mode`` (private by default; 0o666 gives
    the umask's ordinary permissions). If ``before_replace`` is supplied, it
    runs after staging and fsync immediately before ``os.replace``."""
    final = Path(path)
    try:
        existing_mode: int | None = stat.S_IMODE(final.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    mode = new_mode if existing_mode is None else existing_mode
    suffix = "".join(final.suffixes)
    base = final.name[: -len(suffix)] if suffix else final.name
    staged = final.with_name(f".{base}.{uuid.uuid4().hex}.partial{suffix}")
    try:
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if existing_mode is not None:
                if hasattr(os, "fchmod"):
                    os.fchmod(stream.fileno(), existing_mode)
                else:
                    os.chmod(staged, existing_mode)
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(staged, final)
    finally:
        staged.unlink(missing_ok=True)


def atomic_write(
    path: PathInput,
    data: bytes,
    *,
    new_mode: int | _Unset = _UNSET,
    before_replace: Callable[[], None] | None | _Unset = _UNSET,
) -> None:
    """Write ``data`` to ``path`` atomically, honoring live ``core.atomic_output`` patches."""
    atomic_mod = sys.modules.get(f"{__package__}.atomic_output")
    patched = (
        getattr(atomic_mod, "atomic_write", None) if atomic_mod is not None else None
    )
    if (
        callable(patched)
        and patched is not _atomic_write_impl
        and patched is not atomic_write
    ):
        extra: dict[str, object] = {}
        if not isinstance(new_mode, _Unset):
            extra["new_mode"] = new_mode
        if not isinstance(before_replace, _Unset):
            extra["before_replace"] = before_replace
        patched(path, data, **extra)
        return
    _atomic_write_impl(
        path,
        data,
        new_mode=0o600 if isinstance(new_mode, _Unset) else new_mode,
        before_replace=(None if isinstance(before_replace, _Unset) else before_replace),
    )
