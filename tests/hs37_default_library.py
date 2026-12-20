"""A small "hs37" CRAM whose genome is installed in the default reference
library, as `ref get hs37` leaves it with no config.toml (#2859)."""

import random
import shutil
import subprocess
from pathlib import Path

import pytest

from wgsextract_cli.core import runtime
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.assets import sequence_signature

# hs37's naming (numeric, MT) at a size a test can encode and decode.
HS37_CONTIGS = {"1": 3000, "2": 2000, "MT": 1000}
HS37D5_DECOY = {"hs37d5": 500}


def random_sequence(length: int, seed: int) -> str:
    return "".join(random.Random(seed).choice("ACGT") for _ in range(length))


def indexed_fasta(path: Path, contigs: dict[str, int]) -> Path:
    """A bgzipped, indexed FASTA like an installed library genome's."""
    plain = path.with_suffix("")
    plain.write_text(
        "".join(
            f">{name}\n{random_sequence(length, seed)}\n"
            for seed, (name, length) in enumerate(contigs.items())
        ),
        encoding="utf-8",
    )
    with path.open("wb") as out:
        subprocess.run(
            [get_tool_path("bgzip"), "-c", str(plain)], stdout=out, check=True
        )
    plain.unlink()
    subprocess.run([get_tool_path("samtools"), "faidx", str(path)], check=True)
    return path


@pytest.fixture
def hs37_cram(tmp_path, monkeypatch):
    """A CRAM aligned to a small "hs37", with hs37 and hs37d5 installed in
    the default library (no config.toml): what `ref get hs37` and
    `ref get hs37d5` leave behind."""
    data_root = tmp_path / "app"
    genomes = data_root / "genomes"
    genomes.mkdir(parents=True)
    monkeypatch.setattr(runtime, "shared_data_root", lambda: data_root)
    for key in ("reference_library", "reference_genome_library", "reference_fasta"):
        monkeypatch.delitem(settings, key, raising=False)
    # Written against a throwaway copy, so the CRAM's UR: names no FASTA
    # that exists: only resolution can find its reference.
    writer = tmp_path / "writer"
    writer.mkdir()
    hs37 = indexed_fasta(writer / "hs37.fa.gz", HS37_CONTIGS)
    indexed_fasta(genomes / "hs37d5.fa.gz", {**HS37_CONTIGS, **HS37D5_DECOY})
    # The catalog's hs37 and hs37d5, by these contigs' signatures.
    monkeypatch.setitem(
        REFERENCE_MODELS,
        sequence_signature(HS37_CONTIGS),
        ["hs37", "rCRS", "hs37.fa.gz"],
    )
    monkeypatch.setitem(
        REFERENCE_MODELS,
        sequence_signature({**HS37_CONTIGS, **HS37D5_DECOY}),
        ["hs37d5", "rCRS", "hs37d5.fa.gz"],
    )

    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    reads = [
        f"r{i}\t0\t1\t{1 + 20 * i}\t60\t50M\t*\t0\t0\t"
        f"{random_sequence(3000, 0)[20 * i : 20 * i + 50]}\t{'I' * 50}"
        for i in range(40)
    ]
    sam = sample_dir / "in.sam"
    sam.write_text(
        "\n".join(
            ["@HD\tVN:1.6\tSO:coordinate"]
            + [f"@SQ\tSN:{name}\tLN:{length}" for name, length in HS37_CONTIGS.items()]
            + reads
        )
        + "\n",
        encoding="utf-8",
    )
    cram = sample_dir / "sample.cram"
    samtools = get_tool_path("samtools")
    subprocess.run(
        [samtools, "view", "-C", "-T", str(hs37), "-o", str(cram), str(sam)],
        check=True,
    )
    subprocess.run([samtools, "index", str(cram)], check=True)
    sam.unlink()
    # The library's copy, and a user's own outside it, as in
    # `--ref ./data/hs37.fa`.
    own = tmp_path / "data"
    own.mkdir()
    for folder in (genomes, own):
        for suffix in ("", ".fai", ".gzi"):
            shutil.copy2(f"{hs37}{suffix}", folder / f"hs37.fa.gz{suffix}")
    shutil.rmtree(writer)
    return cram
