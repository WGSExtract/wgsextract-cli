"""When a server catalog save counts as committed (#2275): the lock is taken
in the folder the save opened, an error after the catalog is replaced never
undoes what depends on it, a library.json change counts only once written,
and an import keeps library.json's origin marks."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.test_server_library_deletion_safety_edges import (
    _lab_entry,
)
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import load_entry
from wgsextract_cli.server.library_catalog_io import save_catalog
from wgsextract_cli.server.library_catalog_sync import prepare_mygenomes_origins
from wgsextract_cli.server.operations import PathGuard

_CATALOG_LOCK = f".{GENOME_CONFIG_NAME}.lock"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory descriptors")
def test_2275_a_catalog_save_locks_the_folder_it_opened_not_its_old_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mg_root = tmp_path / "mygenomes"
    mg_root.mkdir()
    monkeypatch.setitem(settings, "mygenomes_library", str(mg_root))
    alice, alice_bam = _lab_entry("Alice", "alice.bam", mg_root)
    prepared = prepare_mygenomes_origins(
        alice.folder, PathGuard([mg_root]), [(alice_bam, "generated")]
    )
    assert prepared is not None
    moved = mg_root / "Alice-moved"
    outside = tmp_path / "outside" / "deep"
    real_fsync = os.fsync
    real_replace = os.replace
    locked_where: list[bool] = []

    def stage_then_relink(descriptor: int) -> None:
        real_fsync(descriptor)
        if not moved.exists():
            # Once staged, the person folder moves and its old path leads out.
            alice.folder.rename(moved)
            alice.folder.symlink_to(outside, target_is_directory=True)

    def recording_replace(source: Any, target: Any, **kwargs: Any) -> None:
        if Path(target).name == GENOME_CONFIG_NAME:
            locked_where.append((moved / _CATALOG_LOCK).is_file())
        real_replace(source, target, **kwargs)

    monkeypatch.setattr(os, "fsync", stage_then_relink)
    monkeypatch.setattr(os, "replace", recording_replace)
    save_catalog(prepared)

    assert locked_where == [True]
    assert not (tmp_path / "outside").exists()
    record = load_entry(moved, alice.id).find(moved / alice_bam.name)
    assert record is not None and record.origin == "generated"
    assert sorted(p.name for p in moved.iterdir()) == [
        "alice.bam",
        GENOME_CONFIG_NAME,
    ]
