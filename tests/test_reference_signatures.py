"""Reference signature streaming with literal paths."""

import tempfile
import zipfile

from scripts import reference_signatures


def test_3155_archive_in_apostrophe_directory(tmp_path, monkeypatch):
    folder = tmp_path / "it's data"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("genome.fa", ">chr1\nACGT\n>chr2\nAA\n")
    assert reference_signatures.streamed_lengths(archive.as_uri()) == {
        "chr1": 4,
        "chr2": 2,
    }
