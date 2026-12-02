"""Local integrity records for downloads without a publisher checksum."""

import hashlib
import json
import re
from pathlib import Path

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import atomic_write, publication_lock
from wgsextract_cli.core.download_progress import CancelEvent, DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError

_METHOD = "trust-on-first-use"


def manifest_path(dest: Path) -> Path:
    return dest.with_name(f"{dest.name}.download.json")


def recorded_sha256(dest: Path, *, url: str | None = None) -> str | None:
    path = manifest_path(dest)
    if not read_scope.may_follow(path):
        raise WGSExtractError(
            f"Download manifest {path} is outside the allowed folders."
        )
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise WGSExtractError(f"Cannot read download manifest {path}: {exc}") from exc
    if not isinstance(record, dict) or record.get("verification") != _METHOD:
        raise WGSExtractError(f"Invalid download manifest: {path}")
    sha256, source = record.get("sha256"), record.get("url_sha256")
    size, etag = record.get("size"), record.get("etag")
    if not (
        isinstance(sha256, str)
        and re.fullmatch(r"[a-f0-9]{64}", sha256)
        and isinstance(source, str)
        and re.fullmatch(r"[a-f0-9]{64}", source)
        and type(size) is int
        and size >= 0
        and (etag is None or isinstance(etag, str))
    ):
        raise WGSExtractError(f"Invalid download manifest: {path}")
    if url is not None and hashlib.sha256(url.encode()).hexdigest() != source:
        raise WGSExtractError(
            f"{path} records a different download URL. Use a new destination "
            "for a different source."
        )
    return sha256


def file_digest(path: Path, cancel: CancelEvent | None = None) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(4 << 20):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(f"Checksum cancelled for {path.name}.")
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def warn_unpinned(dest: Path, sha256: str) -> None:
    warn(
        "download_trust_on_first_use",
        f"{dest.name}: no independent checksum verified; using SHA-256 "
        f"{sha256} from trust-on-first-use manifest {manifest_path(dest)}.",
        sha256=sha256,
        manifest=str(manifest_path(dest)),
    )


def record_first_use(
    dest: Path,
    staged: Path,
    url: str,
    etag: str,
    cancel: CancelEvent | None,
    *,
    refresh: bool = False,
    warn_on_record: bool = True,
) -> None:
    sha256, size = file_digest(staged, cancel)
    record = {
        "verification": _METHOD,
        "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
        "sha256": sha256,
        "size": size,
        "etag": etag or None,
    }
    path = manifest_path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    with publication_lock(path):
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(f"Checksum cancelled for {dest.name}.")
        previous = recorded_sha256(dest, url=url)
        if previous is None or (refresh and previous != sha256):
            atomic_write(
                path, (json.dumps(record, indent=2) + "\n").encode(), new_mode=0o644
            )
        elif previous != sha256:
            raise WGSExtractError(
                f"{dest.name} differs from the first-use SHA-256 in {path}."
            )
    if warn_on_record:
        warn_unpinned(dest, sha256)


def verify_if_recorded(dest: Path, *, url: str | None = None) -> bool:
    """Verify a managed download offline; leave user-supplied files alone."""
    expected = recorded_sha256(dest, url=url)
    if expected is None:
        return False
    actual, _ = file_digest(dest, current().cancel)
    if actual != expected:
        raise WGSExtractError(
            f"{dest} does not match the SHA-256 in {manifest_path(dest)}. "
            "Restore the original file or download it again from the same source."
        )
    warn_unpinned(dest, expected)
    return True
