"""Optional tools ``tools install`` unpacks from an official release archive,
where no Pixi build exists for the platform: PLINK 2 on Windows, and Dorado.

Each release is pinned by URL and SHA-256, downloaded only by an explicit
``tools install``, and unpacked under ``managed_binary_dir(tool)``: a release
folder as ``release`` whatever its version, so a newer pin replaces it. A
reinstall or uninstall first moves the old copy aside, so a file in use leaves
it whole; removing that copy afterwards is best-effort. A per-tool lock lets one
install or uninstall of a tool run at a time. Uninstall removes only what install unpacked: that folder may hold
the user's files.
A release under a restrictive licence (Dorado's is research-only) installs only
once the user accepts it (``tools install TOOL --accept-license``).
"""

from __future__ import annotations

import logging
import shutil
import stat
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.managed_binary_catalog import (
    DORADO_LICENSE as DORADO_LICENSE,
)
from wgsextract_cli.core.managed_binary_catalog import (
    ENVIRONMENT as ENVIRONMENT,
)
from wgsextract_cli.core.managed_binary_catalog import (
    MANAGED_BINARIES as MANAGED_BINARIES,
)
from wgsextract_cli.core.managed_binary_catalog import (
    License as License,
)
from wgsextract_cli.core.managed_binary_catalog import (
    ManagedBinary as ManagedBinary,
)
from wgsextract_cli.core.managed_binary_catalog import (
    _ensure_confined_tool_dir as _ensure_confined_tool_dir,
)
from wgsextract_cli.core.managed_binary_catalog import (
    _inside as _inside,
)
from wgsextract_cli.core.managed_binary_catalog import (
    _is_link as _is_link,
)
from wgsextract_cli.core.managed_binary_catalog import (
    describe as describe,
)
from wgsextract_cli.core.managed_binary_catalog import (
    host_platform as host_platform,
)
from wgsextract_cli.core.managed_binary_catalog import (
    is_managed as is_managed,
)
from wgsextract_cli.core.managed_binary_catalog import (
    license_fields as license_fields,
)
from wgsextract_cli.core.managed_binary_catalog import (
    license_required as license_required,
)
from wgsextract_cli.core.managed_binary_catalog import (
    managed_binary as managed_binary,
)
from wgsextract_cli.core.managed_binary_catalog import (
    managed_binary_dir as managed_binary_dir,
)
from wgsextract_cli.core.managed_binary_catalog import (
    managed_executable as managed_executable,
)
from wgsextract_cli.core.utils import (
    MissingDependencyError,
    UsageError,
    WGSExtractError,
)
from wgsextract_cli.policy import require_allowed_tool


def _wanted(name: str, spec: ManagedBinary) -> bool:
    name = name.removeprefix("./")
    if spec.unpack.endswith("/"):
        return name.startswith(spec.unpack)
    return name == spec.unpack


def _link_inside(link: Path, target: str, into: Path) -> bool:
    """Whether the symlink ``link`` -> ``target`` points inside ``into``.
    ONT's Linux releases carry development links to their build machine
    (lib/libcudnn.so -> /etc/alternatives/...), which would dangle here:
    they are left out, never followed."""
    return not PurePosixPath(target).is_absolute() and _inside(
        link.parent / target, into
    )


def _unpack_zip(archive: Path, spec: ManagedBinary, into: Path) -> None:
    """Unpack ``spec.unpack`` from a zip, keeping Unix modes and, except on
    Windows (where links need privileges), the symlinks inside the release."""
    import zipfile

    with zipfile.ZipFile(archive) as bundle:
        for info in bundle.infolist():
            if not _wanted(info.filename, spec):
                continue
            target = into / PurePosixPath(info.filename)
            if not _inside(target, into):
                raise WGSExtractError(
                    f"{archive.name} has an unsafe path: {info.filename}"
                )
            mode = info.external_attr >> 16
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if stat.S_ISLNK(mode):
                link = bundle.read(info).decode()
                if sys.platform != "win32" and _link_inside(target, link, into):
                    target.symlink_to(link)
                else:
                    logging.debug(f"Skipped the link {info.filename} -> {link}.")
                continue
            with bundle.open(info) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out, 1 << 20)
            if mode & 0o777:
                target.chmod(mode & 0o777)


def _unpack_tar(archive: Path, spec: ManagedBinary, into: Path) -> None:
    """Unpack ``spec.unpack`` from a tarball in one pass (a gzip stream can't
    seek back), with tarfile's ``data`` filter and links kept only inside."""
    import tarfile

    if not hasattr(tarfile, "data_filter"):
        raise WGSExtractError(
            "Unpacking this release needs a Python with tarfile extraction "
            "filters (3.10.12, 3.11.4, 3.12 or newer)."
        )

    def keep(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
        link = Path(dest) / member.name
        if member.issym() and not _link_inside(link, member.linkname, into):
            logging.debug(f"Skipped the link {member.name} -> {member.linkname}.")
            return None
        return tarfile.data_filter(member, dest)

    with tarfile.open(archive) as bundle:
        wanted = (member for member in bundle if _wanted(member.name, spec))
        bundle.extractall(into, members=wanted, filter=keep)


def _drop_escaping_links(folder: Path) -> None:
    """Remove links that point outside ``folder`` once every link exists (one
    made before another it passes through could not be checked when made)."""
    for path in list(folder.rglob("*")):
        if path.is_symlink() and not _inside(path, folder):
            logging.debug(f"Removed the link {path}: it points outside the release.")
            path.unlink()


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _set_aside(path: Path) -> Path | None:
    """Rename ``path`` to a ``.old-<name>-*`` name of this call's own beside it
    (on Windows this fails, untouched, while a file in it is in use); None
    when there is no ``path``."""
    if not (path.exists() or path.is_symlink()):
        return None
    aside = path.with_name(f".old-{path.name}-{uuid.uuid4().hex[:12]}")
    path.replace(aside)
    return aside


def _retire(tool: str, aside: Path) -> None:
    """Remove a release already swapped out (or a leftover). The swap is the
    commit, so a failure here only leaves it behind, with a warning naming it."""
    from wgsextract_cli.core.result_context import warn

    try:
        _remove(aside)
    except OSError as error:
        warn(
            "managed_release_left",
            f"Couldn't remove the old {tool} files at {aside} "
            f"(delete them yourself): {error}",
            path=str(aside),
        )


def _sweep(tool: str, folder: Path) -> None:
    """Remove what an interrupted install or uninstall left in ``folder``."""
    for leftover in [*folder.glob(".unpacking-*"), *folder.glob(".old-*")]:
        _retire(tool, leftover)


@contextmanager
def _tool_lock(tool: str) -> Iterator[None]:
    """One install or uninstall of ``tool`` at a time, across processes."""
    parent = managed_binary_dir(tool).parent
    if _is_link(parent):
        raise WGSExtractError(
            f"Refusing to manage tool directory inside a symbolic link: {parent}"
        )
    parent.mkdir(parents=True, exist_ok=True)
    with build_lock(str(parent / f".{tool}.lock")):
        yield


def install(tool: str, spec: ManagedBinary, *, accept_license: bool) -> dict[str, Any]:
    """Download ``spec``'s archive, check its SHA-256, and unpack only
    ``spec.unpack`` into ``managed_binary_dir(tool)``."""
    require_allowed_tool(tool)
    if spec.license and not accept_license:
        raise UsageError(
            f"{tool} is licensed under the {spec.license.name}: "
            f"{spec.license.terms} (read it at {spec.license.url}). To accept "
            f"it and install, run: wgsextract tools install {tool} --accept-license"
        )
    with _tool_lock(tool):
        return _install(tool, spec)


def _install(tool: str, spec: ManagedBinary) -> dict[str, Any]:
    import tarfile
    import tempfile
    import zipfile

    from wgsextract_cli.core.dependencies import clear_tool_caches, get_tool_path
    from wgsextract_cli.core.ref_library.downloads import download_file

    dest = managed_binary_dir(tool)
    _ensure_confined_tool_dir(dest, create=True)
    _sweep(tool, dest)
    # This call's own folder holds the archive and what it unpacks.
    staging = Path(tempfile.mkdtemp(prefix=".unpacking-", dir=dest))
    archive = staging / spec.url.rsplit("/", 1)[-1]
    target = dest / spec.installed
    aside = None
    try:
        logging.info(f"Downloading {tool} {spec.version} ({spec.size_label})...")
        ok = download_file(
            spec.url,
            str(archive),
            expected_sha256=spec.sha256,
            use_mirrors=False,
            resolve_release_digest=False,
            large=spec.large,
        )
        if not ok or not archive.is_file():
            raise WGSExtractError(f"Failed to download {tool} from {spec.url}.")
        unpacked_into = staging / "release"
        unpacked_into.mkdir()
        if archive.name.endswith(".zip"):
            _unpack_zip(archive, spec, unpacked_into)
        else:
            _unpack_tar(archive, spec, unpacked_into)
        unpacked = unpacked_into / spec.unpack.rstrip("/")
        if not (unpacked.exists() or unpacked.is_symlink()):
            raise KeyError(spec.unpack)
        if unpacked.is_dir():
            _drop_escaping_links(unpacked)
        aside = _set_aside(target)
        try:
            unpacked.replace(target)
        except OSError:
            if aside is not None:
                aside.replace(target)
                aside = None
            raise
        executable = dest / spec.executable
        if executable.is_file():
            executable.chmod(executable.stat().st_mode | 0o755)
    except (KeyError, zipfile.BadZipFile, tarfile.TarError) as error:
        raise WGSExtractError(
            f"The {tool} download from {spec.url} isn't the expected archive: {error}"
        ) from error
    except OSError as error:
        raise WGSExtractError(
            f"Couldn't unpack {tool} into {dest} (is it running?): {error}"
        ) from error
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    if aside is not None:
        _retire(tool, aside)
    clear_tool_caches()
    path = get_tool_path(tool)
    if not path:
        raise MissingDependencyError(
            f"Unpacked {tool} into {dest}, but it isn't found."
        )
    return {
        "tool": tool,
        "environment": ENVIRONMENT,
        "tools": [tool],
        "path": path,
        **license_fields(spec),
    }


def uninstall(tool: str, spec: ManagedBinary) -> dict[str, Any]:
    """Remove what ``install`` unpacked, then its folder if nothing else is in it."""
    from wgsextract_cli.core.dependencies import clear_tool_caches

    folder = managed_binary_dir(tool)
    with _tool_lock(tool):
        _ensure_confined_tool_dir(folder, create=False)
        if not is_managed(tool):
            raise WGSExtractError(
                f"No WGS Extract-managed {tool} is installed to remove."
            )
        logging.info(f"Removing {tool} from {folder}...")
        _sweep(tool, folder)
        try:
            # The rename is the commit: after it, the tool is uninstalled.
            aside = _set_aside(folder / spec.installed)
        except OSError as error:
            raise WGSExtractError(
                f"Couldn't remove {tool} from {folder} (is it running?): {error}"
            ) from error
        if aside is not None:
            _retire(tool, aside)
        try:
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError as error:
            logging.debug(f"Kept {folder}: {error}")
        clear_tool_caches()
    return {
        "tool": tool,
        "environment": ENVIRONMENT,
        "tools": [tool],
        "path": str(folder),
    }
