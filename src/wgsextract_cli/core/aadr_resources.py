"""Explicit installation and read-only validation of the AADR v66.p1 panels (HO, 1240K, 2M)."""

from __future__ import annotations

import gzip
import tarfile
import tempfile
from pathlib import Path
from typing import TextIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.dataless_io import OnlineOnlyError
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.online_only import reference_sha256
from wgsextract_cli.core.ref_library.assets import resolve_reference_library
from wgsextract_cli.core.ref_library.downloads import download_file
from wgsextract_cli.core.utils import WGSExtractError

AADR_VERSION = "v66.p1"
AADR_RELEASE_TAG = "aadr-v66.p1-1"
AADR_ARCHIVE_FILENAME = "wgsextract-aadr-v66.p1.tar.gz"
AADR_ARCHIVE_URL = (
    f"https://github.com/WGSExtract/wgsextract-cli/releases/download/"
    f"{AADR_RELEASE_TAG}/{AADR_ARCHIVE_FILENAME}"
)
AADR_ARCHIVE_SHA256 = "dc1b85df11c43313b5e52a6a5e63fdb177ba68246f974d21743cb61f63832389"
AADR_ARCHIVE_SIZE = 38_216_244

AADR_HO_1240K_FILENAME = "v66.p1.tsv.gz"
AADR_HO_1240K_SHA256 = (
    "7ecbbc06a876c57236c36b4779f881648dbe7754851c42fd12d625ada8269b05"
)
AADR_2M_GZ_FILENAME = "v66.p1_2M.aadr.patch.PUB.snp.gz"
AADR_2M_GZ_SHA256 = "92f0b00ef7758d665c24a642a91469800d9e07184bd99dd14b7a607c8a68a34b"
AADR_2M_LEGACY_FILENAME = "v66.p1_2M.aadr.patch.PUB.snp"
AADR_2M_LEGACY_SHA256 = (
    "39312150ce88ec757a88e52a7921ca7fd1190d9cce11cfe39c756ea5737b7a9b"
)
AADR_README_FILENAME = "README.txt"

# Compatibility aliases for callers expecting the previous constant names.
AADR_2M_URL = AADR_ARCHIVE_URL
AADR_2M_SHA256 = AADR_2M_GZ_SHA256
AADR_2M_SIZE = AADR_ARCHIVE_SIZE
AADR_2M_FILENAME = AADR_2M_GZ_FILENAME

_EXPECTED_MEMBERS = frozenset(
    {
        f"aadr/{AADR_HO_1240K_FILENAME}",
        f"aadr/{AADR_2M_GZ_FILENAME}",
        f"aadr/{AADR_README_FILENAME}",
    }
)


def aadr_dir(reflib_dir: str | None = None) -> Path:
    return Path(resolve_reference_library(reflib_dir), "aadr")


def aadr_install_lock_path(reflib_dir: str | None = None) -> Path:
    return Path(resolve_reference_library(reflib_dir), ".aadr.install.lock")


def aadr_ho_1240k_path(reflib_dir: str | None = None) -> Path:
    return aadr_dir(reflib_dir) / AADR_HO_1240K_FILENAME


def aadr_2m_path(reflib_dir: str | None = None) -> Path:
    return aadr_dir(reflib_dir) / AADR_2M_GZ_FILENAME


def aadr_legacy_2m_path(reflib_dir: str | None = None) -> Path:
    return aadr_dir(reflib_dir) / AADR_2M_LEGACY_FILENAME


def aadr_archive_path(reflib_dir: str | None = None) -> Path:
    return aadr_dir(reflib_dir) / AADR_ARCHIVE_FILENAME


def aadr_readme_path(reflib_dir: str | None = None) -> Path:
    return aadr_dir(reflib_dir) / AADR_README_FILENAME


def aadr_panel_paths(reflib_dir: str | None = None) -> tuple[Path, Path]:
    return (aadr_ho_1240k_path(reflib_dir), aadr_2m_path(reflib_dir))


def resolve_aadr_resource_root(lib: object, panel: str) -> str | None:
    """Resolve the library root holding ``panel``, supporting external FASTA
    libraries and legacy uncompressed 2M files."""
    resolver = getattr(lib, "resource_root", None)
    if callable(resolver):
        if panel == "2m":
            resolved = resolver(
                "aadr/" + AADR_2M_GZ_FILENAME,
                "aadr/" + AADR_2M_LEGACY_FILENAME,
            )
            return str(resolved) if resolved is not None else None
        resolved = resolver("aadr/" + AADR_HO_1240K_FILENAME)
        return str(resolved) if resolved is not None else None
    root = getattr(lib, "root", None)
    return str(root) if root is not None else None


def aadr_installed(reflib_dir: str | None = None) -> bool:
    ho_1240k, two_m = aadr_panel_paths(reflib_dir)
    return ho_1240k.is_file() and (
        two_m.is_file() or aadr_legacy_2m_path(reflib_dir).is_file()
    )


def _require_verified(path: Path, expected_sha256: str, label: str) -> Path:
    hint = f"Run 'wgsextract ref aadr --install --ref {path.parent.parent}'."
    if not read_scope.may_follow(path):
        raise WGSExtractError(f"{label} is outside the allowed folders: {path}.")
    if not path.is_file():
        raise WGSExtractError(f"{label} is not installed: {path}. {hint}")
    try:
        digest = reference_sha256(path)
    except OSError as error:
        raise WGSExtractError(f"Cannot read {label}: {path}.") from error
    if digest != expected_sha256:
        raise WGSExtractError(f"{label} SHA256 mismatch: {path}. {hint}")
    return path


def require_aadr_ho_1240k(reflib_dir: str | None = None) -> Path:
    """Never download, repair or delete a missing/corrupt installed resource."""
    return _require_verified(
        aadr_ho_1240k_path(reflib_dir),
        AADR_HO_1240K_SHA256,
        "AADR v66.p1 HO/1240K SNP metadata",
    )


def require_aadr_2m(reflib_dir: str | None = None) -> Path:
    """Verify the installed AADR 2M SNP file (compressed, or legacy uncompressed)."""
    path = aadr_2m_path(reflib_dir)
    if path.is_file():
        return _require_verified(path, AADR_2M_GZ_SHA256, "AADR v66.p1 2M SNP metadata")
    legacy = aadr_legacy_2m_path(reflib_dir)
    if legacy.is_file():
        return _require_verified(
            legacy, AADR_2M_LEGACY_SHA256, "AADR v66.p1 2M SNP metadata"
        )
    return _require_verified(path, AADR_2M_GZ_SHA256, "AADR v66.p1 2M SNP metadata")


def require_aadr_panels(reflib_dir: str | None = None) -> tuple[Path, Path]:
    """Verify that the complete AADR package (HO/1240K and 2M) is installed."""
    return (require_aadr_ho_1240k(reflib_dir), require_aadr_2m(reflib_dir))


def open_aadr_2m(path: Path) -> TextIO:
    """Open either compressed (.gz) or legacy uncompressed AADR 2M metadata."""
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="ascii")
    return path.open(encoding="ascii")


def _extract_bundle(archive_path: Path, dest_dir: Path) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".aadr-extract-", dir=dest_dir) as tmp:
        staging = Path(tmp)
        extracted: dict[str, Path] = {}
        try:
            with tarfile.open(archive_path, "r:gz") as tar:
                for member in tar.getmembers():
                    if not member.isfile():
                        continue
                    normalized = member.name.lstrip("./")
                    if normalized not in _EXPECTED_MEMBERS:
                        continue
                    src = tar.extractfile(member)
                    if src is None:
                        continue
                    filename = Path(normalized).name
                    staged = staging / filename
                    with src, staged.open("wb") as out:
                        while chunk := src.read(1024 * 1024):
                            out.write(chunk)
                    extracted[filename] = staged
        except (OSError, tarfile.TarError) as error:
            raise WGSExtractError(
                f"Could not extract AADR bundle {archive_path}: {error}"
            ) from error
        required = {AADR_HO_1240K_FILENAME, AADR_2M_GZ_FILENAME}
        missing = sorted(required - set(extracted))
        if missing:
            raise WGSExtractError(
                f"AADR bundle {archive_path} is missing expected files: {', '.join(missing)}."
            )
        for filename, staged in extracted.items():
            staged.replace(dest_dir / filename)


def install_aadr_panels(reflib_dir: str | None = None) -> tuple[Path, Path]:
    """Install the unified CC0 AADR v66.p1 package (HO, 1240K, 2M)."""
    library_root = Path(resolve_reference_library(reflib_dir))
    library_root.mkdir(parents=True, exist_ok=True)
    target_dir = aadr_dir(reflib_dir)
    with exclusive_lock(aadr_install_lock_path(reflib_dir)):
        target_dir.mkdir(parents=True, exist_ok=True)
        ho_1240k, two_m = aadr_panel_paths(reflib_dir)
        if ho_1240k.is_file() and two_m.is_file():
            try:
                return (
                    require_aadr_ho_1240k(reflib_dir),
                    _require_verified(
                        two_m, AADR_2M_GZ_SHA256, "AADR v66.p1 2M SNP metadata"
                    ),
                )
            except OnlineOnlyError:
                raise
            except WGSExtractError:
                pass
        archive = aadr_archive_path(reflib_dir)
        try:
            if not download_file(
                AADR_ARCHIVE_URL,
                str(archive),
                expected_sha256=AADR_ARCHIVE_SHA256,
                resolve_release_digest=False,
            ):
                raise WGSExtractError(
                    "Could not fetch the pinned AADR v66.p1 SNP panel package."
                )
            _extract_bundle(archive, target_dir)
        finally:
            archive.unlink(missing_ok=True)
        # Remove superseded uncompressed 2M file if present.
        aadr_legacy_2m_path(reflib_dir).unlink(missing_ok=True)
        return require_aadr_panels(reflib_dir)


def install_aadr_2m(reflib_dir: str | None = None) -> Path:
    """Backward-compatible helper returning the installed 2M panel path."""
    _, two_m = install_aadr_panels(reflib_dir)
    return two_m
