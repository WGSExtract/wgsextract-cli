"""Pin, validate and link the host's shared certification reference inputs."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.reference_store_paths import (
    is_store_library,
    registered_worktrees,
    store_path,
)


@dataclass(frozen=True)
class ReferenceStore:
    store: Path
    version: Path
    trees: list[Path]

    @property
    def library(self) -> Path:
        return self.version / "library"

    @property
    def receipt(self) -> Path:
        return self.version / "verified.json"

    @classmethod
    def for_checkout(cls, checkout: Path) -> ReferenceStore:
        from wgsextract_cli.core.constants import BOOTSTRAP_SHA256
        from wgsextract_cli.core.microarray.targets import HG19_TO_HG38_CHAIN

        _, hs38_sha256 = hs38_pin()
        pins = f"1:{BOOTSTRAP_SHA256}:{HG19_TO_HG38_CHAIN.sha256}:{hs38_sha256}"
        trees = registered_worktrees(checkout)
        store = store_path(trees)
        return cls(store, store / hashlib.sha256(pins.encode()).hexdigest(), trees)

    def check_location(self) -> None:
        if (
            self.version.resolve() != self.version
            or self.library.resolve() != self.library
        ):
            raise ValueError(
                f"Reference store must not point outside itself: {self.version}"
            )

    def _read_receipt(self) -> dict[str, list[int]] | None:
        self.check_location()
        try:
            if self.receipt.is_symlink():
                return None
            files = json.loads(self.receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(files, dict) or not files:
            return None
        parsed: dict[str, list[int]] = {}
        for name, stamp in files.items():
            if (
                not isinstance(name, str)
                or not isinstance(stamp, list)
                or len(stamp) != 5
                or not all(
                    isinstance(value, int) and not isinstance(value, bool)
                    for value in stamp
                )
            ):
                return None
            parsed[name] = stamp
        return parsed

    def verified(self) -> bool:
        files = self._read_receipt()
        if files is None:
            return False
        try:
            return all(
                fingerprint(self.version / name, self.version) == expected
                for name, expected in files.items()
            )
        except (OSError, ValueError):
            return False

    def _device_only_mismatch_receipt(self) -> dict[str, list[int]] | None:
        expected_files = self._read_receipt()
        if expected_files is None:
            return None
        try:
            current_files = {
                name: fingerprint(self.version / name, self.version)
                for name in expected_files
            }
        except (OSError, ValueError):
            return None
        if not _is_device_only_mismatch(expected_files, current_files):
            return None
        return expected_files

    def _reverify_device_change_locked(self) -> bool:
        from scripts.ci_certify_inputs import check_reference_bytes
        from wgsextract_cli.core.errors import WGSExtractError

        expected_files = self._device_only_mismatch_receipt()
        if expected_files is None:
            return False
        try:
            verified_files = check_reference_bytes(
                self.library, self.version, shared=True
            )
            relative = {
                path.relative_to(self.version).as_posix(): stamp
                for path, stamp in verified_files.items()
            }
            if not _is_device_only_mismatch(expected_files, relative):
                return False
            self.record_verified(verified_files)
        except (OSError, ValueError, WGSExtractError):
            return False
        return True

    def ensure_verified_locked(self) -> bool:
        """Verify the receipt while holding the version's setup lock.

        Re-verifies content bytes against pinned digests if only ``st_dev``
        changed consistently (for example after a btrfs reboot).
        """
        if self.verified():
            return True
        return self._reverify_device_change_locked()

    def ensure_verified(
        self,
        *,
        lock_timeout: float = 120,
        before_lock: Callable[[], None] | None = None,
    ) -> bool:
        """Verify the receipt, locking on a miss to handle recovery and races."""
        from wgsextract_cli.core.errors import WGSExtractError
        from wgsextract_cli.core.file_lock import exclusive_lock

        if self.verified():
            return True
        if not self.version.is_dir():
            return False
        if before_lock is not None:
            before_lock()
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(
                    exclusive_lock(self.version / "setup", timeout=lock_timeout)
                )
            except (TimeoutError, WGSExtractError) as error:
                raise WGSExtractError(
                    f"Could not acquire shared certification reference lock for "
                    f"{self.version} (if another job is updating or re-verifying "
                    f"the store, retry once it finishes): {error}"
                ) from error
            return self.ensure_verified_locked()

    def record_verified(self, files: dict[Path, list[int]]) -> None:
        from wgsextract_cli.core.atomic_output import atomic_write

        self.check_location()
        for path, expected in files.items():
            if fingerprint(path, self.version) != expected:
                raise ValueError(f"Reference input changed during verification: {path}")
        relative = {
            path.relative_to(self.version).as_posix(): stamp
            for path, stamp in files.items()
        }
        atomic_write(self.receipt, json.dumps(relative).encode())

    def check_destination(self, destination: Path) -> None:
        if destination.resolve() == self.library:
            return
        if not any(destination == tree / "reference" for tree in self.trees):
            raise ValueError(
                f"Refusing to change configured reference library {destination}; "
                f"use the worktree's reference/ or set reference_library to {self.library}"
            )
        if destination.is_symlink():
            if not is_store_library(destination.resolve(), self.store):
                raise ValueError(
                    f"Refusing to replace an unrelated symlink: {destination}"
                )
        elif destination.exists():
            raise ValueError(
                f"Existing reference library left unchanged: {destination}; "
                "move it aside before linking the shared library"
            )

    def link_checkout(self, destination: Path) -> None:
        self.check_destination(destination)
        if destination.resolve() == self.library:
            return
        if destination.is_symlink():
            replace_with_link(destination, self.library, directory=True)
        else:
            destination.symlink_to(self.library, target_is_directory=True)

    def link_existing_hs38(self, destination: Path) -> bool:
        from wgsextract_cli.core.file_lock import exclusive_lock

        self.check_location()
        if not self.version.is_dir():
            raise ValueError("Prepare the pinned shared store before migrating hs38")
        with exclusive_lock(self.version / "setup", timeout=120):
            return self._link_existing_hs38(destination)

    def _link_existing_hs38(self, destination: Path) -> bool:
        from scripts.ci_certify_inputs import digest

        name, expected = hs38_pin()
        source = self.library / "genomes" / name
        if not self.ensure_verified_locked() or not source.is_file():
            raise ValueError("Prepare the pinned shared store before migrating hs38")
        source_stamp = fingerprint(source, self.version)
        destination = Path(os.path.abspath(destination))
        checkout = next(
            (
                tree
                for tree in sorted(self.trees[1:], key=lambda p: -len(p.parts))
                if destination.is_relative_to(tree)
            ),
            None,
        )
        if (
            checkout is None
            or destination.name != name
            or destination.parent.resolve() != destination.parent
            or subprocess.run(
                ["git", "-C", str(checkout), "check-ignore", "--", str(destination)],
                check=False,
                stdout=subprocess.DEVNULL,
                timeout=15,
            ).returncode
            != 0
        ):
            raise ValueError(
                f"Not an ignored hs38 FASTA in a registered linked worktree: {destination}"
            )
        if destination.is_symlink() and destination.resolve() == source:
            return False
        before = fingerprint(destination, checkout)
        if before[:2] == source_stamp[:2]:
            return False
        if (
            digest(destination) != expected
            or fingerprint(destination, checkout) != before
        ):
            raise ValueError(
                f"Not a stable byte-identical copy of pinned hs38: {destination}"
            )
        replace_with_link(
            destination,
            source,
            check=lambda: (
                fingerprint(destination, checkout) == before
                and fingerprint(source, self.version) == source_stamp
                and self.verified()
            ),
        )
        return True


def hs38_pin() -> tuple[str, str]:
    from wgsextract_cli.core.ref_library.catalog import get_available_genomes

    for genome in get_available_genomes():
        if genome["code"] == "hs38" and re.fullmatch(
            r"[a-f0-9]{64}", genome.get("sha256", "")
        ):
            return str(genome["final"]), str(genome["sha256"])
    raise ValueError("Cannot prove installed hs38 reference against a pinned catalog")


def fingerprint(path: Path, root: Path) -> list[int]:
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError(
            f"Unexpected symlink or path outside verified reference inputs: {path}"
        )
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Not a regular reference input: {path}")
    # ctime also catches in-place edits whose size and mtime were restored.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _is_device_only_mismatch(
    expected_files: dict[str, list[int]],
    current_files: dict[str, list[int]],
) -> bool:
    if set(expected_files) != set(current_files):
        return False
    device_changed = False
    device_map: dict[int, int] = {}
    for name, expected in expected_files.items():
        current = current_files[name]
        if len(expected) != 5 or len(current) != 5 or current[1:] != expected[1:]:
            return False
        if device_map.setdefault(expected[0], current[0]) != current[0]:
            return False
        if current[0] != expected[0]:
            device_changed = True
    return device_changed and len(set(device_map.values())) == len(device_map)


def replace_with_link(
    destination: Path,
    source: Path,
    *,
    directory: bool = False,
    check: Callable[[], bool] | None = None,
) -> None:
    staged = destination.with_name(f".reference-link-{uuid.uuid4().hex}")
    staged.symlink_to(source, target_is_directory=directory)
    try:
        if check is not None and not check():
            raise ValueError(f"Reference changed before replacement: {destination}")
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)
