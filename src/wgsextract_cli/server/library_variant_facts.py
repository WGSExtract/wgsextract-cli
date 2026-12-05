"""Durable, bounded diagnostics in the server's existing Library state."""

import hashlib
import json
import os
from contextlib import suppress
from pathlib import Path
from threading import Lock

from wgsextract_cli.core.atomic_output import atomic_write
from wgsextract_cli.core.paths import file_generation
from wgsextract_cli.core.variant_integrity import (
    VariantProblem,
    diagnose_vcf_end,
    unverified_variant_end,
    variant_end_stamp,
)

_LIMIT = 256
_BYTES = 2 << 20
_VERDICT_VERSION = b"vcf-end-v2\0"


def _key(path: Path, stamp: tuple[int, ...]) -> str:
    return hashlib.sha256(
        _VERDICT_VERSION + os.fsencode(path.resolve()) + b":" + repr(stamp).encode()
    ).hexdigest()


class VariantVerdicts:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = Lock()
        self._scan = Lock()
        self._verdicts: dict[str, VariantProblem] = {}
        try:
            with path.open("rb") as stream:
                data = stream.read(_BYTES + 1)
            if len(data) <= _BYTES:
                saved = json.loads(data)
                if isinstance(saved, dict):
                    self._verdicts = {
                        key: VariantProblem(*value)
                        for key, value in list(saved.items())[-_LIMIT:]
                        if isinstance(value, list)
                        and len(value) == 2
                        and value[0] in ("variant_eof_missing", "variant_truncated")
                        and isinstance(value[1], str)
                    }
        except (OSError, ValueError, RecursionError):
            pass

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
                with suppress(OSError):
                    atomic_write(
                        self.path, (json.dumps(self._verdicts) + "\n").encode()
                    )
            return problem
        except (OSError, RuntimeError):
            return unverified_variant_end()
        finally:
            self._scan.release()
