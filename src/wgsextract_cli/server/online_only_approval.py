"""Bind an online-only approval to the exact list its refusal disclosed (#2375).

Admission refuses a job that would read online-only files with 409
``file_online_only``, naming them and a digest of the list. A job whose
reference FASTA admission couldn't confirm is refused with 409
``reference_unconfirmed`` and a digest the same way (#2411); when it also has
online-only files, one ``file_online_only`` refusal names both. The client
approves by sending ``allow_online_only=1`` with that digest as
``online_only_digest``. Admission recomputes the list for the approving
request and refuses again, with the new list, unless the digests match: a
file that became online-only, a different FASTA, a newly unconfirmed
reference or a changed path in between is never approved without being shown.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Sequence
from pathlib import Path

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.ref_library.bounded import unconfirmed_message
from wgsextract_cli.policy import online_only_policy

from .request_errors import RequestError, reject_parent_components
from .transport import Error

_ONLINE_ONLY_POLICY = online_only_policy()

QUERY = "online_only_digest"
# Marks the folder or manifest that left a job's reference data unconfirmed,
# so approving the files never approves an unconfirmed reference unseen.
UNCONFIRMED_REFERENCE = "reference-unconfirmed:"


def reference_unconfirmed_message(path: Path, *, annotation: bool = False) -> str:
    """Why admission can't name the online-only reference files a job may
    use: ``path``, a folder it can't list or a manifest it can't read."""
    if annotation:
        return (
            f"Could not inspect {path.name} to select an annotation table. "
            "Set ann_vcf explicitly or make the annotation data available on this device."
        )
    return (
        f"{unconfirmed_message(path)}, so the reference data this job uses, "
        "and whether it is online-only, can't be confirmed. Choose the "
        "reference explicitly, or allow online-only files."
    )


def approval_path_key(path: Path) -> str:
    """Use the worker's key, but never issue an approval for a parent path."""
    key = execution_context.online_only_key(path)
    reject_parent_components(key)
    return key


def approval_keys(
    files: Iterable[Path], unconfirmed_references: Iterable[Path] = ()
) -> frozenset[str]:
    """What approving ``files`` and ``unconfirmed_references`` approves:
    each file's key and each reference's marker key."""
    return frozenset(
        {approval_path_key(path) for path in files}
        | {
            UNCONFIRMED_REFERENCE + approval_path_key(path)
            for path in unconfirmed_references
        }
    )


def reference_names(unconfirmed_references: Iterable[Path]) -> list[str]:
    """The names a refusal or estimate shows for ``unconfirmed_references``:
    one per marker key ``approval_keys`` binds."""
    return list(
        {approval_path_key(path): path.name for path in unconfirmed_references}.values()
    )


def online_only_digest(
    files: Iterable[Path], unconfirmed_references: Iterable[Path] = ()
) -> str:
    """SHA-256 of the sorted, distinct ``approval_keys``."""
    keys = sorted(approval_keys(files, unconfirmed_references))
    # JSON with ASCII escapes encodes every str, lone surrogates included,
    # differently and without raising, and keeps the list boundaries.
    return hashlib.sha256(json.dumps(keys).encode("ascii")).hexdigest()


class OnlineOnlyRefused(RequestError):
    """409 ``file_online_only`` naming the files, or ``reference_unconfirmed``
    when only references are unconfirmed, with the digest that approves
    exactly them."""

    def __init__(
        self,
        files: Sequence[Path],
        unconfirmed_references: Sequence[Path] = (),
        *,
        changed: bool,
        unconfirmed_annotations: Collection[Path] = (),
    ) -> None:
        names = ", ".join(path.name for path in files)
        references = tuple(dict.fromkeys(unconfirmed_references))
        message = " ".join(
            [
                *([f"Make {names} available on this device first."] if files else []),
                *(
                    reference_unconfirmed_message(
                        path, annotation=path in unconfirmed_annotations
                    )
                    for path in references
                ),
            ]
        )
        if changed:
            message = (
                "The online-only files or the unconfirmed reference changed "
                f"since they were approved; review them again. {message}"
            )
        super().__init__(
            _ONLINE_ONLY_POLICY.refusal_http_status,
            _ONLINE_ONLY_POLICY.refusal_code
            if files
            else _ONLINE_ONLY_POLICY.reference_unconfirmed_code,
            message,
        )
        self.files = [path.name for path in files]
        # The folders or manifests that left reference data unconfirmed, so a client
        # shows what approving the digest also approves.
        self.references = reference_names(references)
        self.digest = online_only_digest(files, unconfirmed_references)

    def to_dict(self) -> Error:
        return {
            **super().to_dict(),
            "online_only": {
                "files": self.files,
                "references": self.references,
                "digest": self.digest,
            },
        }


def require_online_only_approval(
    files: Sequence[Path],
    unconfirmed_references: Sequence[Path] = (),
    *,
    allow_online_only: bool,
    digest: str | None,
    unconfirmed_annotations: Collection[Path] = (),
) -> frozenset[str]:
    """Refuse ``files`` and ``unconfirmed_references`` unless the request
    approved exactly this list; return the ``approval_keys`` it approved."""
    if not files and not unconfirmed_references:
        return frozenset()
    if allow_online_only and digest == online_only_digest(
        files, unconfirmed_references
    ):
        return approval_keys(files, unconfirmed_references)
    raise OnlineOnlyRefused(
        files,
        unconfirmed_references,
        changed=allow_online_only and digest is not None,
        unconfirmed_annotations=unconfirmed_annotations,
    )
