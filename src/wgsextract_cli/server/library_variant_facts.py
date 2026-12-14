"""Durable, bounded diagnostics in the server's existing Library state."""

import hashlib
import json
import os
import stat
from contextlib import suppress
from pathlib import Path
from threading import Lock

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.paths import (
    file_generation,
    is_cloud_offline,
    is_reparse_link,
    same_stat_file,
)
from wgsextract_cli.core.pinned_folder import pin_folder
from wgsextract_cli.core.variant_integrity import (
    VariantProblem,
    diagnose_vcf_end,
    unverified_variant_end,
    variant_end_stamp,
)

_LIMIT = 256
_BYTES = 2 << 20
_VERDICT_VERSION = b"vcf-end-v2\0"
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _key(path: Path, stamp: tuple[int, ...]) -> str:
    return hashlib.sha256(
        _VERDICT_VERSION + os.fsencode(path.resolve()) + b":" + repr(stamp).encode()
    ).hexdigest()


def _load_verdicts_confined(path: Path) -> tuple[dict[str, VariantProblem], bool]:
    """Read the verdict cache without following links or recalling online-only state.

    Returns ``(verdicts, writable)`` where ``writable`` is False when the cache
    path or its parent is a link, non-regular file, or online-only placeholder.
    """
    verdicts: dict[str, VariantProblem] = {}
    with without_dataless_materialization():
        try:
            with pin_folder(path.parent, resolve=False) as folder:
                try:
                    info = folder.lstat(path.name)
                except FileNotFoundError:
                    return verdicts, True
                if (
                    is_reparse_link(info)
                    or not stat.S_ISREG(info.st_mode)
                    or is_cloud_offline(info)
                ):
                    return verdicts, False
                if info.st_size <= 0 or info.st_size > _BYTES:
                    return verdicts, True
                fd = folder.open(path.name, os.O_RDONLY | _NONBLOCK)
                try:
                    opened = os.fstat(fd)
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or not same_stat_file(info, opened)
                        or is_cloud_offline(opened)
                    ):
                        os.close(fd)
                        return verdicts, False
                    with os.fdopen(fd, "rb") as stream:
                        data = stream.read(_BYTES + 1)
                except BaseException:
                    with suppress(OSError):
                        os.close(fd)
                    raise
        except OSError:
            return verdicts, False
    if len(data) <= _BYTES:
        try:
            saved = json.loads(data)
            if isinstance(saved, dict):
                verdicts = {
                    key: VariantProblem(*value)
                    for key, value in list(saved.items())[-_LIMIT:]
                    if isinstance(value, list)
                    and len(value) == 2
                    and value[0] in ("variant_eof_missing", "variant_truncated")
                    and isinstance(value[1], str)
                }
        except (ValueError, RecursionError):
            pass
    return verdicts, True


class VariantVerdicts:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()
        self._scan = Lock()
        self._verdicts, self._writable = _load_verdicts_confined(path)

    def get(self, path: Path, stamp: tuple[int, ...]) -> VariantProblem | None:
        try:
            key = _key(path, stamp)
        except (OSError, RuntimeError):
            return None
        with self._lock:
            return self._verdicts.get(key)

    def check(self, path: Path, *, vcf: bool = True) -> VariantProblem | None:
        if (stamp := variant_end_stamp(path)) is None:
            return None
        if not vcf:
            return unverified_variant_end(vcf=False)
        if cached := self.get(path, stamp):
            return cached
        if not self._scan.acquire(blocking=False):
            return unverified_variant_end()
        try:
            problem = diagnose_vcf_end(path, stamp)
            if file_generation(path) != stamp:
                return unverified_variant_end()
            key = _key(path, stamp)
            with self._lock:
                self._verdicts[key] = problem
                if len(self._verdicts) > _LIMIT:
                    del self._verdicts[next(iter(self._verdicts))]
                if self._writable:
                    with suppress(OSError), without_dataless_materialization():
                        with pin_folder(self.path.parent, resolve=False) as folder:
                            try:
                                cur = folder.lstat(self.path.name)
                            except FileNotFoundError:
                                cur = None
                            if cur is None or (
                                not is_reparse_link(cur)
                                and stat.S_ISREG(cur.st_mode)
                                and not is_cloud_offline(cur)
                            ):
                                atomic_write(
                                    self.path,
                                    (json.dumps(self._verdicts) + "\n").encode(),
                                )
            return problem
        except (OSError, RuntimeError):
            return unverified_variant_end()
        finally:
            self._scan.release()
