"""Reference generator argument validation."""

import sys

import pytest

from scripts import gen_reference_ncounts as generator


def test_unknown_reference_does_not_rewrite_table(tmp_path, monkeypatch):
    monkeypatch.setattr(generator, "ASSETS", tmp_path)
    monkeypatch.setattr(generator, "catalog", lambda: {"hg38.fa.gz": ("", set())})
    output = tmp_path / generator.table.TABLE_NAME
    output.write_text("unchanged")
    monkeypatch.setattr(
        sys,
        "argv",
        ["generator", "--source", str(tmp_path), "--only", "hg38_typo.fa.gz"],
    )
    with pytest.raises(SystemExit) as error:
        generator.main()
    assert error.value.code == 2
    assert output.read_text() == "unchanged"
