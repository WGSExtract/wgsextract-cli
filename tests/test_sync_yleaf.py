"""Yleaf release inventory isolation."""

import json
import subprocess

import pytest

from scripts import sync_yleaf


def test_3155_stale_archives_rejected(tmp_path, monkeypatch):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    subprocess.run(["git", "init", "-q", str(upstream)], check=True)
    (upstream / "LICENSE.txt").write_text("test licence")
    subprocess.run(["git", "-C", str(upstream), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(upstream),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    monkeypatch.setattr(sync_yleaf, "PACKAGE", tmp_path)
    (tmp_path / "provenance.json").write_text(
        json.dumps({"commit": "HEAD", "files": ["LICENSE.txt"]})
    )
    output = tmp_path / "release"
    output.mkdir()
    stale = output / "yleaf-old-hg19.tar.gz"
    stale.write_bytes(b"old")
    with pytest.raises(ValueError, match="stale"):
        sync_yleaf.sync(upstream, "HEAD", output)
    assert stale.read_bytes() == b"old"
    assert not (output / "manifest.json").exists()
