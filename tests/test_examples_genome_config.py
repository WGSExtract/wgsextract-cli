"""`examples download` keeps what My Genomes recorded in an example's
genome-config.toml (#2335): a re-run adds the example's inputs without
dropping an [entry] or [[files]] record, and refuses to overwrite a catalog
saved while it ran."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli import api
from wgsextract_cli.commands.library import examples
from wgsextract_cli.core import genome_library
from wgsextract_cli.core.genome_library import GENOME_CONFIG_NAME
from wgsextract_cli.core.mygenomes.catalog import load_entry
from wgsextract_cli.core.mygenomes.plan import add_files, catalog_file

_EXAMPLE = "phase3-chrmt-vcf"
_VCF = "ALL.chrMT.phase3_callmom-v0_4.20130502.genotypes.vcf.gz"


def _fake_download(_url: str, destination: str, **_: Any) -> bool:
    Path(destination).write_text("data", encoding="utf-8")
    return True


def _download(root: Path) -> None:
    api.library.examples(
        api.LibraryExamplesParams(
            download=True,
            example_ids=(_EXAMPLE,),
            method="https",
            mygenomes_library=root,
        )
    )


@pytest.fixture
def example_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(examples, "download_file", _fake_download)
    _download(tmp_path)
    return tmp_path / examples.COLLECTION_DIR / _EXAMPLE


def test_2335_a_rerun_keeps_the_entry_and_files_my_genomes_recorded(
    tmp_path: Path, example_dir: Path
) -> None:
    entry = load_entry(example_dir, _EXAMPLE)
    entry.name = "Mito example"
    entry.note = "kept"
    lab_vcf = example_dir / _VCF
    notes = example_dir / "notes.txt"
    notes.write_text("mine", encoding="utf-8")
    add_files(entry, [catalog_file(lab_vcf, tmp_path, origin="lab")])
    add_files(entry, [catalog_file(notes, tmp_path, role="other", user=True)])
    entry.set_primary("alignment", example_dir / "realigned.bam")
    entry.save()

    _download(tmp_path)

    kept = load_entry(example_dir, _EXAMPLE)
    assert (kept.name, kept.note) == ("Mito example", "kept")
    lab_record = kept.find(lab_vcf)
    assert lab_record is not None and lab_record.origin == "lab"
    notes_record = kept.find(notes)
    assert notes_record is not None and notes_record.user
    assert kept.raw["vcf"] == _VCF
    assert kept.raw["alignment"] == "realigned.bam"


def test_2335_a_rerun_never_overwrites_a_catalog_saved_while_it_ran(
    tmp_path: Path, example_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lab_vcf = example_dir / _VCF
    real_read = genome_library.read_genome_config

    def app_saves_meanwhile(config_path: Path) -> dict[str, Any]:
        raw = real_read(config_path)
        app_entry = load_entry(example_dir, _EXAMPLE)
        add_files(app_entry, [catalog_file(lab_vcf, tmp_path, origin="lab")])
        app_entry.save()
        return raw

    monkeypatch.setattr(examples, "read_genome_config", app_saves_meanwhile)
    with pytest.raises(api.CommandFailed, match="changed on disk while saving"):
        _download(tmp_path)

    saved = load_entry(example_dir, _EXAMPLE).find(lab_vcf)
    assert saved is not None and saved.origin == "lab"
    assert sorted(p.name for p in example_dir.glob(".*.tmp")) == []
    assert (example_dir / GENOME_CONFIG_NAME).is_file()
