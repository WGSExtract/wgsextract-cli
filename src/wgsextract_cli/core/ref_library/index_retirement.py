"""Retire only the exact saved index files verified under the reference lock."""

import logging
import os
import sys
import uuid
from dataclasses import dataclass
from glob import escape
from pathlib import Path

from wgsextract_cli.core.atomic_output import (
    UNSUPPORTED_RENAME_ERRORS,
    rename_noreplace,
)
from wgsextract_cli.core.ref_library.download_manifest import (
    DigestCacheKey,
    digest_cache_key,
)


@dataclass(frozen=True)
class VerifiedFile:
    path: Path
    identity: DigestCacheKey

    def unchanged(self) -> bool:
        return (
            not self.path.is_symlink() and digest_cache_key(self.path) == self.identity
        )

    def _unlink_if_unchanged(self) -> bool:
        if not self.unchanged():
            return False
        self.path.unlink()
        return True

    def discard(self) -> bool:
        """On POSIX pin the inode and check the entry *after* isolating it.

        A rename changes ctime. Compare the full key before the move, then
        the pinned inode, size and mtime immediately before unlinking.
        """
        path = self.path
        if sys.platform == "win32":
            # The Windows change-time query checks an open descriptor. Ordinary
            # Python file handles must be closed again before deletion.
            return self._unlink_if_unchanged()
        private = path.with_name(f".{path.name}.wgse-retiring-{uuid.uuid4().hex}")
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb"
        ) as stream:
            if not self.unchanged():
                return False
            try:
                rename_noreplace(path, private)
            except OSError as error:
                if error.errno not in UNSUPPORTED_RENAME_ERRORS:
                    raise
                return self._unlink_if_unchanged()
            try:
                held = os.fstat(stream.fileno())
                moved = private.lstat()
                if (
                    os.path.samestat(held, moved)
                    and (moved.st_dev, moved.st_ino, moved.st_size, moved.st_mtime_ns)
                    == self.identity[1:5]
                ):
                    private.unlink()
                    return True
                return False
            finally:
                if os.path.lexists(private):
                    try:
                        rename_noreplace(private, path)
                    except OSError:
                        logging.warning(
                            "Could not restore %s. Kept the file at %s.", path, private
                        )


Pair = tuple[VerifiedFile, VerifiedFile]


def report_interrupted_removal(fasta: Path) -> None:
    for path in fasta.parent.glob(f".{escape(fasta.name)}.*.mmi*.wgse-retiring-*"):
        logging.warning(
            "An interrupted index removal left %s. Inspect it before restoring or moving it.",
            path,
        )


def remove_verified_indexes(pairs: list[Pair]) -> dict[Path, int]:
    removed = {}
    for pair in pairs:
        try:
            if not all(item.unchanged() for item in pair):
                logging.warning(
                    "Keeping %s: index or metadata changed after verification.",
                    pair[0].path,
                )
                continue
            for item in pair:
                if not item.discard():
                    logging.warning(
                        "Keeping %s: file changed after verification.", item.path
                    )
                    break
                removed[item.path] = item.identity[3]
        except OSError as error:
            logging.warning("Could not safely retire %s: %s", pair[0].path, error)
    return removed
