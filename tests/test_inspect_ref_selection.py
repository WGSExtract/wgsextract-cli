"""`inspect --input sample.cram` with the CRAM's reference genome in the library
(#2859: an hs37 CRAM said "the hs37 reference is not installed" after
`ref get hs37`; `--ref hs37d5` was ignored; `--ref bla-bla-bla` was accepted
once a metrics cache existed)."""

import json
import shutil
from pathlib import Path

import pytest

from tests.hs37_default_library import (
    HS37_CONTIGS,
    indexed_fasta,
)
from tests.hs37_default_library import (
    hs37_cram as hs37_cram,
)
from tests.htslib_helpers import needs_tools
from wgsextract_cli.core.ref_library.assets import sequence_signature
from wgsextract_cli.main import main

pytestmark = needs_tools("samtools", "bgzip")


def _run(capsys, *argv: str) -> tuple[int, dict]:
    capsys.readouterr()
    try:
        main(["--json", *argv])
        code = 0
    except SystemExit as exc:
        code = int(exc.code or 0)
    return code, json.loads(capsys.readouterr().out)


def _inspect(capsys, cram: Path, *options: str) -> tuple[int, dict]:
    return _run(capsys, "inspect", "--input", str(cram), *options)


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


@pytest.mark.parametrize(
    ("ref", "exit_code", "error", "says"),
    [
        ("bla-bla-bla", 2, ("usage", None), "not a FASTA file"),
        ("hs38", 3, ("missing_dependency", "reference_missing"), "not installed"),
        ("hs37d5", 2, ("usage", None), "doesn't match"),
    ],
)
def test_unusable_ref_is_an_error_even_with_cached_metrics(
    hs37_cram, capsys, ref, exit_code, error, says
):
    own = hs37_cram.parent.parent / "data" / "hs37.fa.gz"
    code, result = _inspect(capsys, hs37_cram, "--ref", str(own))
    assert code == 0, result
    assert result["metrics"]["avg_read_len"] == 50

    code, result = _inspect(capsys, hs37_cram, "--ref", ref)

    assert code == exit_code, result
    assert (result["error"]["kind"], result["error"].get("code")) == error
    assert ref in result["error"]["message"]
    assert says in result["error"]["message"]


def test_ref_genome_id_without_its_gzi_is_unindexed_as_in_ref_list(hs37_cram, capsys):
    library_copy = hs37_cram.parent.parent / "app" / "genomes" / "hs37.fa.gz"
    Path(f"{library_copy}.gzi").unlink()

    code, result = _inspect(capsys, hs37_cram, "--ref", "hs37")

    assert code == 3, result
    assert result["error"]["code"] == "reference_missing"
    assert "installed but not indexed" in result["error"]["message"]
    assert "ref index" in result["error"]["message"]


def test_ref_genome_id_resolves_in_reference_fasta_library(hs37_cram, capsys, tmp_path):
    """`ref list` and `ref get` use reference_fasta's library over
    reference_library; so does a genome ID."""
    other = tmp_path / "other" / "genomes"
    other.mkdir(parents=True)
    own = tmp_path / "data" / "hs37.fa.gz"
    for suffix in ("", ".fai", ".gzi"):
        shutil.copy2(f"{own}{suffix}", other / f"hs37.fa.gz{suffix}")
    empty = tmp_path / "empty-library"
    empty.mkdir()
    # Not installed in the default library, so only reference_fasta's has it.
    (tmp_path / "app" / "genomes" / "hs37.fa.gz").unlink()
    config = tmp_path / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(empty))}\n"
        f"reference_fasta = {json.dumps(str(other / 'hs37.fa.gz'))}\n",
        encoding="utf-8",
    )
    code, listed = _run(capsys, "--config", str(config), "ref", "list")
    assert code == 0, listed
    genomes = listed["details"]["genomes"]
    assert next(g for g in genomes if g["code"] == "hs37")["status"] == "installed"

    code, result = _run(
        capsys,
        *("--config", str(config), "inspect", "--input", str(hs37_cram)),
        *("--ref", "hs37", "--detailed"),
    )

    assert code == 0, result
    assert result["metrics"]["avg_read_len"] == 50


def test_online_only_library_fasta_is_not_read_offline(hs37_cram, capsys, monkeypatch):
    """The default library's FASTA goes through the resolver's online-only
    check: a local .fai doesn't let inspect read an online-only body."""
    from types import SimpleNamespace

    from wgsextract_cli.core import paths as core_paths

    fasta = hs37_cram.parent.parent / "app" / "genomes" / "hs37.fa.gz"
    offline = {(fasta.stat().st_dev, fasta.stat().st_ino)}
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (info.st_dev, info.st_ino) in offline,
    )

    code, result = _inspect(capsys, hs37_cram, "--detailed")

    assert code == 2, result
    assert str(fasta) in result["error"]["message"]
    assert not result.get("metrics")


def _coverage(capsys, cram: Path, *options: str) -> tuple[int, dict]:
    return _run(capsys, "qc", "coverage", "--input", str(cram), *options)


def test_qc_coverage_finds_the_installed_library_genome(hs37_cram, capsys):
    code, result = _coverage(capsys, hs37_cram)

    assert code == 0, result
    assert "not installed" not in json.dumps(result)


@pytest.mark.parametrize(
    ("ref", "exit_code"), [("bla-bla-bla", 2), ("hs38", 3), ("hs37d5", 2)]
)
def test_qc_coverage_refuses_an_unusable_ref(hs37_cram, capsys, ref, exit_code):
    code, result = _coverage(capsys, hs37_cram, "--ref", ref)

    assert code == exit_code, result
    assert ref in result["error"]["message"]


def _chm13_fasta(path: Path) -> tuple[Path, str]:
    """A small indexed FASTA named as a CHM13 v2.0 variant, and its signature."""
    from wgsextract_cli.core.ref_library.assets import fasta_signature

    indexed_fasta(path, {"chrY": 600})
    signature = fasta_signature(path)
    assert signature
    return path, signature


@pytest.mark.parametrize(
    ("chosen", "chry_m5", "names"),
    [
        ("chm13v2.0_maskedY.fa.gz", "UNMASKED", "T2Tv20u"),
        ("chm13v2.0.fa.gz", "MASKED", "T2Tv20"),
    ],
)
def test_shared_signature_genome_id_contradicted_by_chry_m5_is_refused(
    tmp_path, chosen, chry_m5, names
):
    """T2Tv20 and T2Tv20u share a signature; chrY's M5 tells them apart."""
    from wgsextract_cli.commands.inspect.reference_choice import check_genome_matches
    from wgsextract_cli.core.ref_library import models
    from wgsextract_cli.core.utils import UsageError

    fasta, signature = _chm13_fasta(tmp_path / chosen)
    m5 = getattr(models, f"CHM13_CHRY_{chry_m5}_MD5")
    header = f"@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:600\tM5:{m5}\n"

    with pytest.raises(UsageError, match=f"aligned to {names}"):
        check_genome_matches("T2T", str(fasta), signature, header, "s.cram")
    # The chosen variant's own chrY M5 is accepted.
    own = (
        models.CHM13_CHRY_MASKED_MD5
        if "masked" in chosen
        else (models.CHM13_CHRY_UNMASKED_MD5)
    )
    header = f"@HD\tVN:1.6\n@SQ\tSN:chrY\tLN:600\tM5:{own}\n"
    check_genome_matches("T2T", str(fasta), signature, header, "s.cram")


def test_uppercase_embedded_signature_matches_its_genome(tmp_path):
    from wgsextract_cli.commands.inspect.reference_choice import check_genome_matches

    fasta = indexed_fasta(tmp_path / "hs37.fa.gz", HS37_CONTIGS)
    signature = sequence_signature(HS37_CONTIGS)
    header = "".join(f"@SQ\tSN:{n}\tLN:{ln}\n" for n, ln in HS37_CONTIGS.items())

    check_genome_matches("hs37", str(fasta), signature.upper(), header, "s.cram")
