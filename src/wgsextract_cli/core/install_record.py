"""The source tree this CLI runs from, and whether it is a machine-wide install.

Read on every start (for the machine's default config.toml), so this module
imports little: no dataclasses, and logging only to warn (#1506).
``wgsextract_cli.core.runtime`` re-exports these names.
"""

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

PROJECT_NAME = "wgsextract-cli"

# Written by a machine-wide (all users) install into the install folder it
# runs from (C:\Program Files\WGSExtract\CLI). Never tracked: the install
# writes it.
INSTALL_RECORD_NAME = "install.toml"


@lru_cache(maxsize=1)
def source_checkout_root() -> Path | None:
    """Return the wgsextract-cli source tree this package runs from, if any.

    Only the nearest enclosing pyproject.toml is considered, and only when it
    declares this project, so an installed copy that happens to live inside
    some other repository never adopts that repository's directories.
    """
    for parent in Path(__file__).resolve().parents:
        pyproject = parent / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            with pyproject.open("rb") as f:
                name = tomllib.load(f).get("project", {}).get("name")
        except (OSError, tomllib.TOMLDecodeError):
            return None
        return parent if name == PROJECT_NAME else None
    return None


class MachineInstall(NamedTuple):
    """A CLI installed for every user of the computer: its program folder is
    read-only to users, its shared data (reference library, jartools, the
    machine's default config.toml) is in ``data_root``, and each user's own
    state stays in their per-user data directory."""

    record: Path
    data_root: Path

    @property
    def config_path(self) -> Path:
        return self.data_root / "config.toml"


def _default_machine_data_root() -> Path | None:
    if sys.platform != "win32":
        return None
    program_data = os.environ.get("ProgramData") or os.environ.get("ALLUSERSPROFILE")
    if not program_data or not Path(program_data).is_absolute():
        program_data = str(
            Path(os.environ.get("SystemDrive", "C:") + "\\", "ProgramData")
        )
    return Path(program_data, "WGSExtract")


def _warn(message: str) -> None:
    import logging

    logging.warning(message)


@lru_cache(maxsize=1)
def machine_install() -> MachineInstall | None:
    """The machine-wide install this CLI runs from, read from its install
    record; None for a per-user install or a source checkout."""
    root = source_checkout_root()
    if root is None:
        return None
    record = root / INSTALL_RECORD_NAME
    try:
        with record.open("rb") as f:
            values = tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as e:
        _warn(f"Ignoring unreadable install record {record}: {e}")
        return None
    if values.get("scope") != "machine":
        return None
    configured = values.get("data_root")
    if isinstance(configured, str) and Path(configured).is_absolute():
        data_root: Path | None = Path(configured)
    else:
        if configured is not None:
            _warn(f"Ignoring data_root in {record}: it must be an absolute path.")
        data_root = _default_machine_data_root()
    if data_root is None:
        _warn(f"Ignoring {record}: it names no data_root.")
        return None
    return MachineInstall(record=record, data_root=data_root)
