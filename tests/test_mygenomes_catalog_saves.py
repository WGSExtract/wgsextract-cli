"""Saving a My Genomes catalog (#2275): a malformed record is never dropped,
two simultaneous saves never lose an edit, and the staged copy is never
readable more widely than the catalog it replaces. A command that saves one
entry twice never overwrites what the app saved in between (#2335)."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_mygenomes import _cli, _data, _raw
from wgsextract_cli.core import file_lock, genome_library
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes import catalog
from wgsextract_cli.core.mygenomes.catalog import (
    SINGLETS_FOLDER,
    Entry,
    create_entry,
    load_entry,
)
from wgsextract_cli.core.mygenomes.outputs import record_result
from wgsextract_cli.core.mygenomes.plan import add_files, apply_plan, catalog_file
from wgsextract_cli.core.mygenomes.scan import PLAN_SCHEMA
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "library"
    monkeypatch.setitem(settings, "mygenomes_library", str(root))
    return root


def _with_malformed_lab_record(library: Path) -> tuple[Entry, Path]:
    """Jane, whose catalog holds a lab record with no role: one the parser
    drops, which a save would then silently lose."""
    jane = create_entry("Jane", "genome", library)
    lab_bam = _data(jane.folder / "jane_VarQC.bam", 200)
    config = jane.config_path.read_text(encoding="utf-8")
    jane.config_path.write_text(
        config + f'\n[[files]]\npath = "{lab_bam.name}"\norigin = "lab"\n',
        encoding="utf-8",
    )
    return load_entry(jane.folder, "Jane"), lab_bam


def _code_and_text(*argv: str) -> tuple[int, str]:
    code, result = _cli(*argv)
    return code, str(result)


def test_2275_saving_a_malformed_catalog_is_refused(library: Path) -> None:
    jane, lab_bam = _with_malformed_lab_record(library)
    before = jane.config_path.read_bytes()

    jane.note = "would drop the lab record"
    with pytest.raises(WGSExtractError, match="unreadable"):
        jane.save()
    extra = _data(library / "elsewhere" / "jane_extra.vcf", 50)
    for argv in (
        ("add", str(extra), "--entry", "Jane"),
        ("set", "Jane", "--lab", str(lab_bam)),
        ("remove", "Jane", "--file", str(lab_bam)),
    ):
        code, text = _code_and_text(
            "--json", "mygenomes", *argv, "--mygenomes-library", str(library)
        )
        assert code != 0, (argv, text)
        assert "unreadable" in text, (argv, text)

    assert jane.config_path.read_bytes() == before


def test_2275_a_job_keeps_a_malformed_lab_record_and_removal_still_refuses(
    library: Path, caplog: pytest.LogCaptureFixture
) -> None:
    jane, lab_bam = _with_malformed_lab_record(library)
    before = jane.config_path.read_bytes()
    output = _data(library.parent / "outputs" / "jane_VarQC_subset.bam", 100)
    finished = SimpleNamespace(
        command="extract",
        status="ok",
        inputs=[SimpleNamespace(path=str(lab_bam))],
        outputs=[SimpleNamespace(path=str(output))],
        metrics={},
    )

    with caplog.at_level(logging.WARNING):
        record_result(finished)

    assert "Could not update the My Genomes library" in caplog.text
    assert jane.config_path.read_bytes() == before
    code, text = _code_and_text(
        "--json", "mygenomes", "remove", "Jane", "--delete-outputs",
        "--mygenomes-library", str(library),
    )  # fmt: skip
    assert code != 0
    assert "unreadable" in text
    assert lab_bam.exists()


def test_2275_two_simultaneous_cli_saves_never_lose_an_edit(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = create_entry("Jane", "genome", library)
    first = load_entry(created.folder, created.id)
    second = load_entry(created.folder, created.id)
    first.note = "first"
    second.note = "second"

    renaming = threading.Event()
    second_contended = threading.Event()
    release = threading.Event()
    lock_name = f".{GENOME_CONFIG_NAME}.lock"
    real_replace = os.replace
    real_open = os.open
    calls = 0

    def first_held_replace(source: Any, target: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # The first save has passed its stamp check.
            renaming.set()
            assert release.wait(30)
        real_replace(source, target)

    def notice_second_contending(
        path: Any, flags: int, mode: int = 0o777, **kwargs: Any
    ) -> int:
        try:
            return real_open(path, flags, mode, **kwargs)
        except FileExistsError:
            if Path(path).name == lock_name and renaming.is_set():
                second_contended.set()
            raise

    monkeypatch.setattr(genome_library.os, "replace", first_held_replace)
    monkeypatch.setattr(os, "open", notice_second_contending)
    errors: dict[str, BaseException] = {}

    def run(name: str, entry: Entry) -> None:
        try:
            entry.save()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors[name] = error

    one = threading.Thread(target=run, args=("first", first))
    two = threading.Thread(target=run, args=("second", second))
    try:
        one.start()
        assert renaming.wait(30)
        two.start()
        assert second_contended.wait(30)
        still_waiting = two.is_alive()
        release.set()
        one.join(30)
        two.join(30)
    finally:
        release.set()
        if one.is_alive():
            one.join(30)
        if two.is_alive():
            two.join(30)

    assert still_waiting
    assert "first" not in errors
    assert isinstance(errors.get("second"), genome_library.GenomeConfigChanged)
    assert load_entry(created.folder, created.id).note == "first"
    assert [p.name for p in created.folder.iterdir()] == [GENOME_CONFIG_NAME]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_2275_a_private_catalog_is_never_staged_readable_by_others(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = create_entry("Jane", "genome", library)
    created.config_path.chmod(0o600)
    staged_modes: list[int] = []
    real_fsync = os.fsync

    def recording_fsync(descriptor: int) -> None:
        staged_modes.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        real_fsync(descriptor)

    monkeypatch.setattr(genome_library.os, "fsync", recording_fsync)
    created.note = "private"
    created.save()

    assert staged_modes and all(mode & 0o077 == 0 for mode in staged_modes)
    assert stat.S_IMODE(created.config_path.stat().st_mode) == 0o600
    assert load_entry(created.folder, created.id).note == "private"


def _leave_catalog_lock(entry: Entry, *, age: float) -> Path:
    """A catalog lock left ``age`` seconds ago by a save on another computer."""
    lock = entry.folder / f".{GENOME_CONFIG_NAME}.lock"
    lock.write_text(
        json.dumps({"pid": 4242, "host": "another-computer", "token": "left"}),
        encoding="utf-8",
    )
    then = time.time() - age
    os.utime(lock, (then, then))
    return lock


def test_2275_a_catalog_lock_another_computer_holds_is_kept_however_old(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jane = create_entry("Jane", "genome", library)
    before = jane.config_path.read_bytes()
    lock = _leave_catalog_lock(jane, age=7200)
    monkeypatch.setattr(genome_library, "GENOME_CONFIG_LOCK_TIMEOUT_SECONDS", 0.2)

    jane.note = "would overwrite a save still running there"
    with pytest.raises(WGSExtractError) as raised:
        jane.save()

    assert (
        "If no other WGS Extract run on another-computer is saving this "
        f"person's {GENOME_CONFIG_NAME}, delete {lock}"
    ) in str(raised.value)
    assert jane.config_path.read_bytes() == before
    assert lock.exists()


def test_2275_a_catalog_save_that_lost_its_lock_never_publishes(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jane = create_entry("Jane", "genome", library)
    before = jane.config_path.read_bytes()
    lock = jane.folder / f".{GENOME_CONFIG_NAME}.lock"
    real_stamp = genome_library.genome_config_stamp

    def lock_taken_over(config_path: Path) -> genome_library.GenomeConfigStamp | None:
        if lock.exists():
            # Deleted by hand while this save held it, then taken by another.
            lock.unlink()
            _leave_catalog_lock(jane, age=0)
        return real_stamp(config_path)

    monkeypatch.setattr(genome_library, "genome_config_stamp", lock_taken_over)
    jane.note = "displaced"
    with pytest.raises(WGSExtractError, match="Lost the lock"):
        jane.save()

    assert jane.config_path.read_bytes() == before
    assert sorted(p.name for p in jane.folder.glob(".*.tmp")) == []
    assert json.loads(lock.read_text(encoding="utf-8"))["host"] == "another-computer"


def test_2275_a_catalog_saved_but_whose_lock_stays_counts_as_saved(
    library: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    jane = create_entry("Jane", "genome", library)
    real_unlink = file_lock._LockFile.unlink
    refused: list[str] = []

    def refuse_first_unlock(lock: Any) -> None:
        if not refused:
            refused.append(str(lock))
            raise OSError(errno.EIO, "I/O error", str(lock))
        real_unlink(lock)

    monkeypatch.setattr(file_lock._LockFile, "unlink", refuse_first_unlock)
    jane.note = "saved"
    with caplog.at_level(logging.WARNING):
        jane.save()

    assert refused == [str(jane.folder.resolve() / f".{GENOME_CONFIG_NAME}.lock")]
    assert f"Saved {jane.config_path}, but couldn't remove its lock" in caplog.text
    assert load_entry(jane.folder, jane.id).note == "saved"
    assert jane.config_stamp == genome_library.genome_config_stamp(jane.config_path)
    # The stamp moved on, and the lock left behind is reclaimed.
    jane.note = "saved again"
    jane.save()
    assert load_entry(jane.folder, jane.id).note == "saved again"


def test_2275_genome_discovery_warns_when_the_catalog_lock_is_held(
    library: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = library / "Jane"
    bam = _data(folder / "jane.bam", 100)
    config_path = folder / GENOME_CONFIG_NAME
    lock = folder / f".{GENOME_CONFIG_NAME}.lock"
    lock.write_text(
        json.dumps({"pid": 4242, "host": "another-computer", "token": "held"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(genome_library, "GENOME_CONFIG_LOCK_TIMEOUT_SECONDS", 0.2)
    args = Namespace(genome="Jane", outdir=None, input=None)

    with caplog.at_level(logging.WARNING):
        genome_library.apply_genome_selection(args, set())

    assert args.input == str(bam)
    assert f"Couldn't save {config_path}" in caplog.text
    assert f"delete {lock}" in caplog.text
    assert not config_path.exists()


def test_2275_genome_discovery_keeps_a_catalog_saved_while_it_scanned(
    library: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    folder = library / "Jane"
    bam = _data(folder / "jane.bam", 100)
    lab_vcf = _data(folder / "jane_VarQC.vcf", 50)
    real_read = genome_library.read_genome_config
    app_saved: list[Path] = []

    def app_saves_meanwhile(config_path: Path) -> dict[str, Any]:
        raw = real_read(config_path)
        if not app_saved:
            # The app records a lab file once this run has read the catalog.
            app_saved.append(config_path)
            app_entry = load_entry(folder, "Jane")
            add_files(app_entry, [catalog_file(lab_vcf, library, origin="lab")])
            app_entry.save()
        return raw

    monkeypatch.setattr(genome_library, "read_genome_config", app_saves_meanwhile)
    args = Namespace(genome="Jane", outdir=None, input=None)

    with caplog.at_level(logging.WARNING):
        genome_library.apply_genome_selection(args, set())

    assert args.input == str(bam)
    assert "another run changed it meanwhile" in caplog.text
    saved = load_entry(folder, "Jane").find(lab_vcf)
    assert saved is not None and saved.origin == "lab"


def test_2275_a_read_only_catalog_that_cant_be_replaced_leaves_no_staged_copy(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jane = create_entry("Jane", "genome", library)
    before = jane.config_path.read_bytes()
    jane.config_path.chmod(stat.S_IREAD)
    real_unlink = Path.unlink

    def refused_replace(source: Any, target: Any) -> None:
        raise PermissionError(13, "Access is denied", str(target))

    def windows_unlink(self: Path, missing_ok: bool = False) -> None:
        # Windows won't delete a read-only file.
        if self.exists() and not self.stat().st_mode & stat.S_IWRITE:
            raise PermissionError(13, "Access is denied", str(self))
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(genome_library.os, "replace", refused_replace)
    monkeypatch.setattr(Path, "unlink", windows_unlink)
    jane.note = "unsaved"
    try:
        with pytest.raises(PermissionError):
            jane.save()
        assert [p.name for p in jane.folder.iterdir()] == [GENOME_CONFIG_NAME]
        assert jane.config_path.read_bytes() == before
    finally:
        jane.config_path.chmod(stat.S_IREAD | stat.S_IWRITE)


def _app_saves_once_a_catalog_save_unlocks(
    monkeypatch: pytest.MonkeyPatch, library: Path
) -> list[Path]:
    """The app records a lab file in a catalog just after the next CLI save
    of it releases its lock. Returns the lab files the app recorded."""
    real_write = catalog.write_genome_config
    recorded: list[Path] = []

    def app_saves_after_unlock(
        config_path: Path, config: dict[str, Any], **options: Any
    ) -> genome_library.GenomeConfigStamp | None:
        written = real_write(config_path, config, **options)
        if not recorded:
            folder = config_path.parent
            lab_vcf = _data(folder / "app_VarQC.vcf", 50)
            recorded.append(lab_vcf)
            app_entry = load_entry(folder, folder.name)
            add_files(app_entry, [catalog_file(lab_vcf, library, origin="lab")])
            app_entry.save()
        return written

    monkeypatch.setattr(catalog, "write_genome_config", app_saves_after_unlock)
    return recorded


def test_2335_set_saves_an_entry_once_so_it_is_never_half_applied(
    library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jane = create_entry("Jane", "genome", library)
    bam = _data(jane.folder / "jane.bam", 100)
    add_files(jane, [catalog_file(bam, library, origin="lab")])
    jane.save()
    recorded = _app_saves_once_a_catalog_save_unlocks(monkeypatch, library)

    # The origin and the name are saved together, before the app saves.
    code, text = _code_and_text(
        "--json", "mygenomes", "set", "Jane", "--generated", str(bam),
        "--name", "Jane Doe", "--mygenomes-library", str(library),
    )  # fmt: skip

    assert code == 0, text
    [lab_vcf] = recorded
    saved = load_entry(jane.folder, jane.id)
    lab_record = saved.find(lab_vcf)
    assert lab_record is not None and lab_record.origin == "lab"
    bam_record = saved.find(bam)
    assert bam_record is not None and bam_record.origin == "generated"
    assert saved.name == "Jane Doe"


def _tester(folder: Path) -> Entry:
    return load_entry(folder, f"{SINGLETS_FOLDER}/{folder.name}")


def test_2335_set_on_singlets_names_the_testers_already_saved(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    micro = tmp_path / "micro"
    ann = _raw(micro / "23andMe_Ann_Smith.txt")
    bob = _raw(micro / "AncestryDNA_Bob_Jones.txt", "AncestryDNA")
    code, text = _code_and_text(
        "--json", "mygenomes", "add", str(micro), "--mygenomes-library", str(library)
    )
    assert code == 0, text
    real_write = catalog.write_genome_config
    app_saved: list[Path] = []

    def app_saves_the_other_tester(
        config_path: Path, config: dict[str, Any], **options: Any
    ) -> genome_library.GenomeConfigStamp | None:
        written = real_write(config_path, config, **options)
        if not app_saved:
            # The app saves the other tester once this run saved the first.
            other = next(
                f for f in (library / SINGLETS_FOLDER).iterdir()
                if f != config_path.parent
            )  # fmt: skip
            app_saved.append(other)
            app_entry = _tester(other)
            app_entry.note = "saved by the app"
            app_entry.save()
        return written

    monkeypatch.setattr(catalog, "write_genome_config", app_saves_the_other_tester)
    argv = (
        "--json", "mygenomes", "set", SINGLETS_FOLDER, "--generated", str(ann),
        str(bob), "--mygenomes-library", str(library),
    )  # fmt: skip

    code, text = _code_and_text(*argv)

    assert code != 0
    [other] = app_saved
    first = next(f for f in (library / SINGLETS_FOLDER).iterdir() if f != other)
    assert (
        f"The changes to {SINGLETS_FOLDER}/{first.name} were already saved; "
        "running the same command again is safe."
    ) in text
    code, text = _code_and_text(*argv)
    assert code == 0, text
    testers = [_tester(folder) for folder in (library / SINGLETS_FOLDER).iterdir()]
    records = [r for t in testers for r in t.files if r.path in (ann, bob)]
    assert sorted(r.origin for r in records) == ["generated", "generated"]
    assert _tester(other).note == "saved by the app"


def test_2335_add_never_overwrites_an_app_save_after_creating_the_entry(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab = tmp_path / "lab"
    bam = _data(lab / "70123456789012.bam", 500)
    recorded = _app_saves_once_a_catalog_save_unlocks(monkeypatch, library)

    # Creates the entry, then saves the files the scan found into it.
    code, text = _code_and_text(
        "--json", "mygenomes", "add", str(lab), "--mygenomes-library", str(library)
    )

    assert code != 0
    assert "changed on disk while saving" in text
    [lab_vcf] = recorded
    folder = lab_vcf.parent
    assert f"Already saved: made {folder.name}, with no files yet." in text
    saved = load_entry(folder, folder.name)
    lab_record = saved.find(lab_vcf)
    assert lab_record is not None and lab_record.origin == "lab"
    assert saved.find(bam) is None


def test_2335_import_names_what_it_saved_before_a_refused_save(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ann_bam = _data(tmp_path / "lab" / "ann.bam", 100)
    bob_bam = _data(tmp_path / "lab" / "bob.bam", 100)
    plan = {
        "schema": PLAN_SCHEMA,
        "entries": [
            {"name": "Ann", "files": [{"path": str(ann_bam), "role": ""}]},
            {"name": "Bob", "files": [{"path": str(bob_bam), "role": ""}]},
        ],
    }
    real_write = catalog.write_genome_config

    def app_saves_bob_once_made(
        config_path: Path, config: dict[str, Any], **options: Any
    ) -> genome_library.GenomeConfigStamp | None:
        made = not config_path.exists()
        written = real_write(config_path, config, **options)
        if made and config_path.parent.name == "Bob":
            app_entry = load_entry(config_path.parent, "Bob")
            app_entry.note = "saved by the app"
            app_entry.save()
        return written

    monkeypatch.setattr(catalog, "write_genome_config", app_saves_bob_once_made)

    with pytest.raises(genome_library.GenomeConfigChanged) as refused:
        apply_plan(plan, library)

    assert str(refused.value).endswith(
        "Already saved: made Ann (1 file added); made Bob, with no files yet."
    )
    assert load_entry(library / "Ann", "Ann").find(ann_bam) is not None
    bob = load_entry(library / "Bob", "Bob")
    assert bob.note == "saved by the app" and bob.find(bob_bam) is None


def test_a_later_changed_plan_file_refuses_the_whole_import(
    library: Path, tmp_path: Path
) -> None:
    """A file that changed since the scan refuses the import before anything
    is saved, so a retry can't duplicate an earlier entry."""
    from wgsextract_cli.core.mygenomes.plan import PlanFileChanged

    ann_bam = _data(tmp_path / "lab" / "ann.bam", 100)
    bob_bam = _data(tmp_path / "lab" / "bob.bam", 100)
    plan = {
        "schema": PLAN_SCHEMA,
        "entries": [
            {"name": "Ann", "files": [{"path": str(ann_bam), "role": ""}]},
            {
                "name": "Bob",
                "files": [{"path": str(bob_bam), "role": "", "fingerprint": "stale"}],
            },
        ],
    }

    with pytest.raises(PlanFileChanged):
        apply_plan(plan, library)

    assert not (library / "Ann").exists()
    assert not (library / "Bob").exists()


def test_a_file_replaced_after_the_plan_was_read_is_not_saved(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry's files are checked again just before it is saved, so a
    file replaced while later entries were being read is refused."""
    from wgsextract_cli.core.mygenomes import plan as plan_module

    ann_bam = _data(tmp_path / "lab" / "ann.bam", 100)
    bob_bam = _data(tmp_path / "lab" / "bob.bam", 100)
    plan = {
        "schema": PLAN_SCHEMA,
        "entries": [
            {"name": "Ann", "files": [{"path": str(ann_bam), "role": ""}]},
            {"name": "Bob", "files": [{"path": str(bob_bam), "role": ""}]},
        ],
    }
    real_catalog_file = plan_module.catalog_file

    def replace_ann_while_bob_is_read(path: Path, *args: Any, **options: Any) -> Any:
        found = real_catalog_file(path, *args, **options)
        if path.name == "bob.bam":
            ann_bam.unlink()
            _data(ann_bam, 200)
        return found

    monkeypatch.setattr(plan_module, "catalog_file", replace_ann_while_bob_is_read)

    with pytest.raises(plan_module.PlanFileChanged):
        apply_plan(plan, library)

    assert not (library / "Ann").exists()
    assert not (library / "Bob").exists()


def test_an_online_only_file_found_at_save_reports_what_was_already_saved(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An online-only refusal after an earlier entry saved keeps its class
    and names what was saved, so a retry doesn't make that entry again."""
    from wgsextract_cli.core.dataless_io import OnlineOnlyError
    from wgsextract_cli.core.mygenomes import plan as plan_module

    ann_bam = _data(tmp_path / "lab" / "ann.bam", 100)
    bob_bam = _data(tmp_path / "lab" / "bob.bam", 100)
    plan = {
        "schema": PLAN_SCHEMA,
        "entries": [
            {"name": "Ann", "files": [{"path": str(ann_bam), "role": ""}]},
            {"name": "Bob", "files": [{"path": str(bob_bam), "role": ""}]},
        ],
    }
    real_add_files = plan_module.add_files
    real_is_cloud_offline = plan_module.is_cloud_offline
    ann_saved: list[bool] = []

    def note_ann_saved(target: Any, files: Any) -> Any:
        added = real_add_files(target, files)
        ann_saved.append(True)
        return added

    def bob_evicted_once_ann_is_saved(info: Any, *args: Any, **options: Any) -> bool:
        if ann_saved and info.st_ino == bob_bam.stat().st_ino:
            return True
        return real_is_cloud_offline(info, *args, **options)

    monkeypatch.setattr(plan_module, "add_files", note_ann_saved)
    monkeypatch.setattr(plan_module, "is_cloud_offline", bob_evicted_once_ann_is_saved)

    with pytest.raises(OnlineOnlyError) as refused:
        apply_plan(plan, library)

    assert "Already saved: made Ann (1 file added)" in str(refused.value)
    assert load_entry(library / "Ann", "Ann").find(ann_bam) is not None
    assert not (library / "Bob").exists()
