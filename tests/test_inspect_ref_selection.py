"""`inspect --input sample.cram` with the CRAM's reference genome in the library
(#2859: an hs37 CRAM said "the hs37 reference is not installed" after
`ref get hs37`; `--ref hs37d5` was ignored; `--ref bla-bla-bla` was accepted
once a metrics cache existed)."""

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools
from wgsextract_cli.core import runtime
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.constants import REFERENCE_MODELS
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.main import main

pytestmark = needs_tools("samtools", "bgzip")

# hs37's naming (numeric, MT) at a size a test can encode and decode.
_CONTIGS = {"1": 3000, "2": 2000, "MT": 1000}
_DECOY = {"hs37d5": 500}


def _sequence(length: int, seed: int) -> str:
    return "".join(random.Random(seed).choice("ACGT") for _ in range(length))


def _fasta(path: Path, contigs: dict[str, int]) -> Path:
    """A bgzipped, indexed FASTA like an installed library genome's."""
    plain = path.with_suffix("")
    plain.write_text(
        "".join(
            f">{name}\n{_sequence(length, seed)}\n"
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
    hs37 = _fasta(writer / "hs37.fa.gz", _CONTIGS)
    _fasta(genomes / "hs37d5.fa.gz", {**_CONTIGS, **_DECOY})
    # The catalog's hs37 and hs37d5, by these contigs' signatures.
    monkeypatch.setitem(
        REFERENCE_MODELS,
        sequence_signature(_CONTIGS),
        ["hs37", "rCRS", "hs37.fa.gz"],
    )
    monkeypatch.setitem(
        REFERENCE_MODELS,
        sequence_signature({**_CONTIGS, **_DECOY}),
        ["hs37d5", "rCRS", "hs37d5.fa.gz"],
    )

    sample_dir = tmp_path / "sample"
    sample_dir.mkdir()
    reads = [
        f"r{i}\t0\t1\t{1 + 20 * i}\t60\t50M\t*\t0\t0\t"
        f"{_sequence(3000, 0)[20 * i : 20 * i + 50]}\t{'I' * 50}"
        for i in range(40)
    ]
    sam = sample_dir / "in.sam"
    sam.write_text(
        "\n".join(
            ["@HD\tVN:1.6\tSO:coordinate"]
            + [f"@SQ\tSN:{name}\tLN:{length}" for name, length in _CONTIGS.items()]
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


def _inspect(capsys, cram: Path, *options: str) -> tuple[int, dict]:
    capsys.readouterr()
    try:
        main(["--json", "inspect", "--input", str(cram), *options])
        code = 0
    except SystemExit as exc:
        code = int(exc.code or 0)
    return code, json.loads(capsys.readouterr().out)


def _warnings(result: dict) -> str:
    return " ".join(w["message"] for w in result.get("warnings", []))


def test_installed_library_genome_decodes_a_cram_without_ref(hs37_cram, capsys):
    code, result = _inspect(capsys, hs37_cram)

    assert code == 0, result
    assert "not installed" not in _warnings(result)
    assert result["metrics"]["avg_read_len"] == 50


def test_installed_library_genome_serves_detailed_mode(hs37_cram, capsys):
    code, result = _inspect(capsys, hs37_cram, "--detailed")

    assert code == 0, result
    assert "not installed" not in json.dumps(result)


def test_ref_genome_id_selects_the_installed_genome(hs37_cram, capsys):
    code, result = _inspect(capsys, hs37_cram, "--ref", "hs37", "--detailed")

    assert code == 0, result
    assert result["metrics"]["avg_read_len"] == 50


def test_ref_genome_id_of_another_reference_says_it_does_not_match(hs37_cram, capsys):
    code, result = _inspect(capsys, hs37_cram, "--ref", "hs37d5", "--detailed")

    assert code == 2, result
    message = result["error"]["message"]
    assert "hs37d5 doesn't match" in message
    assert "hs37" in message.replace("hs37d5", "")
    assert "not installed" not in message


@pytest.mark.parametrize("ref", ["bla-bla-bla", "hs38"])
def test_unusable_ref_is_an_error_even_with_cached_metrics(hs37_cram, capsys, ref):
    own = hs37_cram.parent.parent / "data" / "hs37.fa.gz"
    code, result = _inspect(capsys, hs37_cram, "--ref", str(own))
    assert code == 0, result
    assert result["metrics"]["avg_read_len"] == 50

    code, result = _inspect(capsys, hs37_cram, "--ref", ref)

    assert code in (2, 3), result
    assert ref in result["error"]["message"]
