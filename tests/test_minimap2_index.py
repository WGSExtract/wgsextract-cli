"""Saved long-read indexes: publication, verification and mapping."""

import hashlib
import json
import os
import random
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, write_fasta
from wgsextract_cli import api
from wgsextract_cli.api import RefIndexParams
from wgsextract_cli.core.errors import UsageError

pytestmark = needs_tools("samtools", "minimap2")


@pytest.fixture
def reference(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    rng = random.Random(2976)
    return write_fasta(
        tmp_path / "genome.fa",
        {
            name: "".join(rng.choices("ACGT", k=4000))
            for name in ("chr1", "chr1_alt", "decoy")
        },
    )


def build(ref, preset="map-ont"):
    api.ref.index(RefIndexParams(ref=ref, aligner="minimap2", preset=preset, threads=2))
    return Path(f"{ref}.{preset}.mmi")


@pytest.mark.parametrize(
    ("preset", "k", "w", "flags"),
    [("map-ont", 15, 10, 0), ("map-pb", 19, 10, 1), ("map-hifi", 19, 19, 0)],
)
def test_ref_index_single_part_metadata(reference, preset, k, w, flags):
    index = build(reference, preset)
    assert json.loads(Path(f"{index}.json").read_text(encoding="utf-8")) == {
        "schema": 1,
        "engine": "2.31-r1302",
        "preset": preset,
        "k": k,
        "w": w,
        "H": bool(flags),
        "flags": flags,
        "bucket_bits": 14,
        "I": 8_000_000_000,
        "parts": 1,
        "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
        "index_sha256": hashlib.sha256(index.read_bytes()).hexdigest(),
        "size": index.stat().st_size,
    }
    assert not Path(f"{reference}.bwt").exists()
    assert reference.with_suffix(".dict").is_file()
    before = index.stat()
    assert build(reference, preset).stat().st_mtime_ns == before.st_mtime_ns


def test_ref_index_requires_explicit_long_read_preset():
    with pytest.raises(UsageError, match="requires --preset"):
        RefIndexParams(aligner="minimap2")
    with pytest.raises(UsageError, match="only applies"):
        RefIndexParams(aligner="bwa", preset="map-pb")


def test_ref_index_reuses_verification_until_identity_changes(
    reference, monkeypatch, caplog
):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    with monkeypatch.context() as patch:
        patch.setattr(mmi, "file_digest", pytest.fail)
        assert mmi.select_index(str(reference), "map-ont").path == index
    before = reference.stat()
    reference.write_bytes(reference.read_bytes().replace(b"A", b"T", 1))
    os.utime(reference, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert mmi.select_index(str(reference), "map-ont") is None
    assert "reference checksum" in caplog.text


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("truncate", "truncated"),
        ("append", "multi-part"),
        ("header", "parameters"),
        ("parts", "metadata"),
        ("payload", "index checksum"),
    ],
)
def test_ref_index_rejects_invalid_pair(reference, damage, reason, caplog):
    from wgsextract_cli.core.alignment import minimap2_index as mmi

    index = build(reference)
    manifest = Path(f"{index}.json")
    info = json.loads(manifest.read_text(encoding="utf-8"))
    data = bytearray(index.read_bytes())
    if damage == "append":
        data *= 2
    elif damage == "truncate":
        data.pop()
    elif damage == "header":
        data[8] ^= 1
    elif damage == "parts":
        info["parts"] = 2
    else:
        data[-1] ^= 1
    index.write_bytes(data)
    info["size"] = len(data)
    if damage != "payload":
        info["index_sha256"] = hashlib.sha256(data).hexdigest()
    manifest.write_text(json.dumps(info), encoding="utf-8")
    assert mmi.select_index(str(reference), "map-ont") is None
    assert reason in caplog.text


def test_ref_index_cancellation_cleans_private_output(reference, monkeypatch):
    from wgsextract_cli.core.alignment import minimap2_index as mmi
    from wgsextract_cli.core.operation_signals import Cancelled

    command = mmi.run_command

    def cancel_after_build(argv, **kwargs):
        result = command(argv, **kwargs)
        if "-d" in argv:
            raise Cancelled("Cancelled.")
        return result

    monkeypatch.setattr(mmi, "run_command", cancel_after_build)
    with pytest.raises(Cancelled):
        mmi.build_index(reference, "map-ont", 2)
    assert list(reference.parent.glob("*.mmi*")) == []


def test_ref_index_two_builders_publish_one_complete_pair(reference):
    from concurrent.futures import ThreadPoolExecutor

    from wgsextract_cli.core.alignment import minimap2_index as mmi

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(build, (reference, reference))
    assert first == second
    saved = mmi.select_index(str(reference), "map-ont")
    assert saved.index_sha256 == hashlib.sha256(first.read_bytes()).hexdigest()
    assert list(reference.parent.glob(".mmi-*")) == []


def test_ref_index_low_memory_reports_copy_option(reference, monkeypatch):
    from wgsextract_cli.core.alignment import memory

    monkeypatch.setattr(memory, "available_memory", lambda: 0)
    with pytest.raises(
        api.CommandFailed, match="about 13 GB of RAM once.*copy or download"
    ):
        build(reference)
    assert list(reference.parent.glob("*.mmi")) == []
