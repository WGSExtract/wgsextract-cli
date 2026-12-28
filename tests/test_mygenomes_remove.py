"""`library remove` deletes an entry folder only when everything in it is
listed for that entry: never another entry nested in it, a file removed from
the entry, an unlisted lab record, or anything behind a malformed catalog
(#2304)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_mygenomes import _cli, _data, _mg
from wgsextract_cli.commands.health.common import write_outside_calls
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import create_entry, load_entry
from wgsextract_cli.core.mygenomes.plan import (
    add_files,
    catalog_file,
    entry_generated_outputs,
    remove_entry,
)
from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def library(tmp_path: Path) -> Path:
    return tmp_path / "library"


def _refused_removal(library: Path, entry_id: str) -> str:
    """Run ``library remove --remove-outputs``; return its refusal."""
    code, result = _cli(
        "--json", "library", "remove", entry_id, "--remove-outputs",
        "--mygenomes-library", str(library),
    )  # fmt: skip
    assert code != 0, result
    return json.dumps(result)


@pytest.mark.parametrize("marker", [GENOME_CONFIG_NAME, WORKSPACE_FILE])
def test_remove_keeps_an_entry_nested_in_the_folder(library: Path, marker: str) -> None:
    family = create_entry("Family", "genome", library)
    nested = family.folder / "Alice"
    lab_bam = _data(nested / "alice.bam", 200)
    (nested / marker).write_text("", encoding="utf-8")

    refusal = _refused_removal(library, "Family")

    assert "another entry" in refusal
    assert lab_bam.exists()
    assert (nested / marker).exists()


def test_remove_keeps_a_file_removed_from_the_entry(library: Path) -> None:
    folder = library / "Jane"
    lab_bam = _data(folder / "jane.bam", 200)
    _mg(library, "remove", "Jane", "--file", str(lab_bam))
    assert lab_bam.exists()

    refusal = _refused_removal(library, "Jane")

    assert "removed from this entry" in refusal
    assert lab_bam.exists()


@pytest.mark.parametrize(
    "relative",
    [
        ".archive/lab.pdf",
        "manifests/lab.pdf",
        ".report",
        "manifests/.report.source",
        "manifests/report.outside-call-source",
        "manifests/..outside-call-source",
        ".s.hla.pharmcat.tsv.outside-call-source",
        ".DS_Store.backup",
    ],
)
@pytest.mark.parametrize("remove_outputs", [False, True])
def test_remove_keeps_unlisted_files_outside_the_display_walk(
    library: Path, relative: str, remove_outputs: bool
) -> None:
    jane = create_entry("Jane", "genome", library)
    report = _data(jane.folder / relative)
    with pytest.raises(WGSExtractError, match=report.name):
        remove_entry(jane, remove_outputs=remove_outputs)
    assert report.exists()
    assert jane.config_path.exists()


def test_remove_recognises_outside_call_receipt(library: Path) -> None:
    jane = create_entry("Jane", "genome", library)
    output = jane.folder / "s.hla.pharmcat.tsv"
    write_outside_calls(str(output), [("HLA-A", "*01:01/*02:01")])
    with pytest.raises(WGSExtractError, match="--remove-outputs"):
        remove_entry(jane, remove_outputs=False)
    assert remove_entry(jane, remove_outputs=True) == [str(output)]
    assert not jane.folder.exists()


@pytest.mark.parametrize("name", [".DS_Store", "Thumbs.db", "desktop.ini"])
def test_remove_ignores_os_metadata(library: Path, name: str) -> None:
    jane = create_entry("Jane", "genome", library)
    _data(jane.folder / name)
    _data(jane.folder / "subfolder" / name)
    assert remove_entry(jane, remove_outputs=False) == []
    assert not jane.folder.exists()


def test_remove_recognises_run_records_and_output_indexes(library: Path) -> None:
    jane = create_entry("Jane", "genome", library)
    output = _data(jane.folder / "sample_sorted.bam")
    _data(jane.folder / "sample_sorted.bam.bai")
    _data(jane.folder / "manifests" / "sample_sorted.bam.manifest.json")
    assert remove_entry(jane, remove_outputs=True) == [str(output)]
    assert not jane.folder.exists()


def test_remove_keeps_an_unlisted_lab_record(library: Path) -> None:
    jane = create_entry("Jane", "genome", library)
    lab_bam = _data(jane.folder / "jane.bam", 200)
    record = catalog_file(lab_bam, library, origin="lab")
    record.hidden = True
    add_files(jane, [record])
    jane.save()

    refusal = _refused_removal(library, "Jane")

    assert "lab files" in refusal
    assert lab_bam.exists()


def test_a_malformed_files_record_makes_the_catalog_unreadable_for_removal(
    library: Path,
) -> None:
    jane = create_entry("Jane", "genome", library)
    lab_bam = _data(jane.folder / "jane_VarQC.bam", 200)
    config = jane.config_path.read_text(encoding="utf-8")
    # A record with no role is dropped when the catalog is read, which
    # would leave this lab file looking like a generated output.
    jane.config_path.write_text(
        config + f'\n[[files]]\npath = "{lab_bam.name}"\norigin = "lab"\n',
        encoding="utf-8",
    )
    loaded = load_entry(jane.folder, "Jane")

    assert [row["id"] for row in _mg(library, "list")["entries"]] == ["Jane"]
    with pytest.raises(WGSExtractError, match="unreadable"):
        entry_generated_outputs(loaded)
    with pytest.raises(WGSExtractError, match="unreadable"):
        remove_entry(loaded, remove_outputs=True)
    assert "unreadable" in _refused_removal(library, "Jane")
    assert lab_bam.exists()
