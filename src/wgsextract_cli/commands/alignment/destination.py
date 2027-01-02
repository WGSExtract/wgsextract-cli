"""Ownership of published ``reads align`` results, independent of attempt logs."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Never

from wgsextract_cli.core.alignment._index_sidecars import alignment_sidecars
from wgsextract_cli.core.atomic_output import atomic_write, publication_lock
from wgsextract_cli.core.file_lock import LockTimeoutError
from wgsextract_cli.core.paths import PathInput, absolute_path, append_suffix
from wgsextract_cli.core.result_files import manifest_dir_for
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.step_identity import NotARegularFile, file_drift, file_identity
from wgsextract_cli.core.utils import WGSExtractError

_SCHEMA = "wgsextract.alignment-inputs/1"


class AlignmentDestination:
    """Check ownership before work; record it only after successful publication."""

    def __init__(self, output: Path, inputs: Mapping[str, PathInput | None]) -> None:
        self.output = output
        self.provenance = (
            manifest_dir_for(output.parent)
            / append_suffix(output, ".alignment-inputs.json").name
        )
        self.inputs = inputs
        self.identities: list[dict[str, Any]] = []
        self.replacing = False
        self.ownership_verified = False

    def _inputs(self) -> list[dict[str, Any]]:
        return [
            {
                "role": role,
                "path": str(absolute_path(path)),
                **file_identity(absolute_path(path)),
            }
            for role, path in self.inputs.items()
            if path is not None
        ]

    def check(self, legacy: Mapping[str, Any] | None = None) -> None:
        self.replacing = occupied = any(
            p.exists() or p.is_symlink()
            for p in (self.output, *alignment_sidecars(self.output))
        )
        try:
            self.identities = self._inputs()
        except (OSError, NotARegularFile):
            if occupied:
                self._refuse("the inputs cannot be verified")
            return  # A first alignment from a stream cannot establish ownership.
        if not occupied:
            return
        record: Mapping[str, Any] | None = None
        if self.provenance.exists():
            try:
                loaded = json.loads(self.provenance.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict) or loaded.get("schema") != _SCHEMA:
                    raise ValueError("unknown provenance format")
                record = loaded
            except (OSError, ValueError):
                self._refuse("its saved alignment provenance is unreadable")
        elif legacy:
            # A staged failed attempt may retain the last completed journal entry.
            complete = (
                legacy
                if legacy.get("status") == "complete"
                else legacy.get("last_complete")
            )
            if isinstance(complete, dict) and complete.get("status") == "complete":
                record = complete
        if record is None:
            self._refuse("it has no trustworthy completed alignment provenance")
        assert record is not None
        old_inputs = record.get("inputs")
        if not isinstance(old_inputs, list) or len(old_inputs) != len(self.identities):
            self._refuse("the recorded inputs cannot be verified")
        by_role = {
            item["role"]: item
            for item in old_inputs
            if isinstance(item, dict) and isinstance(item.get("role"), str)
        }
        if len(by_role) != len(self.identities):
            self._refuse("the recorded input roles cannot be verified")
        for identity in self.identities:
            old = by_role.get(identity["role"])
            if not old or file_drift(old, identity):
                self._refuse(
                    f"input {identity['role']} is different, changed or unverifiable"
                )
        outputs = record.get("outputs")
        old_output = (
            next(
                (
                    item
                    for item in outputs
                    if isinstance(item, dict)
                    and isinstance(item.get("path"), str)
                    and absolute_path(self.output.parent / item["path"]) == self.output
                ),
                None,
            )
            if isinstance(outputs, list)
            else None
        )
        try:
            matches = (
                old_output is not None
                and file_drift(old_output, file_identity(self.output)) is None
            )
        except (OSError, NotARegularFile):
            matches = False
        if not matches:
            self._refuse(
                "the published alignment no longer matches its recorded identity"
            )

    def warn_replacement(self) -> None:
        if self.output.exists():
            warn(
                "alignment_replacement",
                f"This same-input rerun will replace the preserved alignment {self.output} "
                "only after mapping succeeds. If an earlier attempt failed, its preserved "
                "result and indexes remain in place until then. Staging needs space for both copies.",
                path=str(self.output),
            )

    def before_replace(self) -> None:
        """Reject drift before a rerun publishes over the preserved alignment."""
        if self.replacing:
            self._verified_inputs(refuse=True)

    def _verified_inputs(self, *, refuse: bool = False) -> list[dict[str, Any]] | None:
        if not self.identities:
            if refuse:
                self._refuse("the inputs cannot be verified")
            return None
        try:
            now = self._inputs()
        except (OSError, NotARegularFile):
            if refuse:
                self._refuse("the inputs cannot be verified")
            return None
        for old, new in zip(self.identities, now, strict=True):
            if old["fingerprint"] is None:
                # An approved cloud placeholder can become local during mapping.
                unchanged = (
                    old["size"] == new["size"]
                    and old["mtime_ns"] == new["mtime_ns"]
                    and new["fingerprint"] is not None
                )
            else:
                unchanged = file_drift(old, new) is None
            if not unchanged:
                if refuse:
                    self._refuse(
                        f"input {old['role']} is different, changed or unverifiable"
                    )
                return None  # Never attribute an output to changed inputs.
        return now

    def finalize(self) -> None:
        """Record ownership before publication discards the previous generation."""
        if not self.output.is_file() or (now := self._verified_inputs()) is None:
            return
        document = {
            "schema": _SCHEMA,
            "inputs": now,
            "outputs": [{"path": self.output.name, **file_identity(self.output)}],
        }
        self.provenance.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.provenance, json.dumps(document, indent=2).encode("utf-8"))
        self.ownership_verified = True

    def warn_unverified_publication(self) -> None:
        warn(
            "alignment_ownership_unverified",
            f"Alignment {self.output} was written, but its input identities could not "
            "be verified. It cannot be reused or replaced in this output folder. "
            "Choose another output folder for the next run.",
            path=str(self.output),
        )

    def _refuse(self, reason: str) -> Never:
        raise WGSExtractError(
            f"Cannot replace {self.output}: {reason}. Existing files were preserved; "
            "choose another output folder."
        )


@contextmanager
def alignment_destination(
    output: PathInput, inputs: Mapping[str, PathInput | None], *, dry_run: bool = False
) -> Iterator[AlignmentDestination]:
    destination = AlignmentDestination(absolute_path(output), inputs)
    # Separate from backend publication locks: hold ownership across planning,
    # mapping and provenance publication, including pet callers without a journal.
    lock_key = append_suffix(destination.output, ".alignment-inputs.json")
    with ExitStack() as locks:
        try:
            locks.enter_context(
                nullcontext() if dry_run else publication_lock(lock_key)
            )
        except LockTimeoutError as error:
            raise WGSExtractError(
                f"Another wgsextract run is writing {destination.output}. "
                "Wait for it to finish, then rerun."
            ) from error
        yield destination
