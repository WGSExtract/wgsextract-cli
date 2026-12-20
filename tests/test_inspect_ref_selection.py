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
    rng = random.Random(seed)
    return "".join(rng.choice("ACGT") for _ in range(length))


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

    _fasta(path, {"chrY": 600})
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

    fasta = _fasta(tmp_path / "hs37.fa.gz", _CONTIGS)
    signature = sequence_signature(_CONTIGS)
    header = "".join(f"@SQ\tSN:{n}\tLN:{ln}\n" for n, ln in _CONTIGS.items())

    check_genome_matches("hs37", str(fasta), signature.upper(), header, "s.cram")


def test_fixture_sequences_are_not_homopolymers():
    assert len(set(_sequence(50, 0))) == 4


def _offline(monkeypatch, *paths: Path) -> None:
    """Mark ``paths`` online-only, as a cloud placeholder's attributes do."""
    from types import SimpleNamespace

    from wgsextract_cli.core import paths as core_paths

    offline = {(p.stat().st_dev, p.stat().st_ino) for p in paths}
    monkeypatch.setattr(core_paths, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        core_paths,
        "is_cloud_offline",
        lambda info: (info.st_dev, info.st_ino) in offline,
    )


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_admission_does_not_disclose_a_fasta_beside_the_input(
    hs37_cram, monkeypatch, operation
):
    """inspect and qc coverage search the default library, never the input's
    folder: job admission asks for no approval of a FASTA there, as
    readiness and the worker don't use it."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.commands.inspect.reference_choice import run_info_reference
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.variant_files import calculate_bam_md5
    from wgsextract_cli.server.job_paths import online_only_input_entries
    from wgsextract_cli.server.operation_specs import spec_operations
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json
    from wgsextract_cli.server.reference_probe import local_reference

    root = hs37_cram.parent.parent
    for genome in (root / "app" / "genomes").iterdir():
        genome.unlink()  # An empty default library.
    beside = hs37_cram.parent / "hs37.fa.gz"
    for suffix in ("", ".fai", ".gzi"):
        shutil.copy2(root / "data" / f"hs37.fa.gz{suffix}", f"{beside}{suffix}")
    _offline(monkeypatch, beside)
    header = get_bam_header(hs37_cram)
    guard = PathGuard([root])

    assert (
        run_info_reference(None, calculate_bam_md5("", header=header), header) is None
    )
    probed = local_reference(None, hs37_cram, header, guard, operation=operation)
    assert probed.fasta is None and probed.unconfirmed is None
    values = {"input": str(hs37_cram)}
    params = with_config_defaults(
        params_from_json(spec_operations()[operation], values)
    )
    admission = online_only_input_entries(operation, params, values, guard)

    assert beside not in {path for _, path in admission.entries}
    assert not admission.unconfirmed_references


def test_uppercase_embedded_signature_selects_the_chry_m5_variant(
    tmp_path, monkeypatch
):
    """Automatic selection lowercases an embedded @CO MD5 before matching, so
    the masked and unmasked CHM13 v2.0 are told apart by chrY's M5 instead
    of the first installed one being guessed."""
    from wgsextract_cli.commands.inspect.reference_choice import run_info_reference
    from wgsextract_cli.core.ref_library import assets, models
    from wgsextract_cli.server.path_guard import PathGuard
    from wgsextract_cli.server.reference_probe import local_reference

    genomes = tmp_path / "app" / "genomes"
    genomes.mkdir(parents=True)
    monkeypatch.setattr(runtime, "shared_data_root", lambda: tmp_path / "app")
    for key in ("reference_library", "reference_genome_library", "reference_fasta"):
        monkeypatch.delitem(settings, key, raising=False)
    chm13 = "ed9f80c8e04c461cba35dd1b85a2e2e8"
    for name in ("chm13v2.0_maskedY.fa.gz", "chm13v2.0.fa.gz"):
        _fasta(genomes / name, {"chrY": 600})
    # Both carry the shared CHM13 v2.0 signature.
    monkeypatch.setattr(assets, "fasta_signature", lambda fasta, *, probe=None: chm13)
    header = (
        "@HD\tVN:1.6\n"
        f"@SQ\tSN:chrY\tLN:600\tM5:{models.CHM13_CHRY_UNMASKED_MD5}\n"
        f"@CO\tMD5:{chm13.upper()}\n"
    )
    cram = tmp_path / "sample.cram"
    cram.touch()

    resolved = run_info_reference(None, chm13.upper(), header)
    probed = local_reference(
        None, cram, header, PathGuard([tmp_path]), operation="inspect"
    )

    assert resolved is not None and Path(resolved).name == "chm13v2.0.fa.gz"
    assert probed.fasta is not None and probed.fasta.name == "chm13v2.0.fa.gz"


def test_ref_genome_id_with_an_online_only_fai_asks_for_approval(
    hs37_cram, capsys, monkeypatch
):
    """An online-only .fai can't be read for the genome ID's signature; that is
    an approval request, not a false mismatch."""
    root = hs37_cram.parent.parent
    bam = hs37_cram.with_suffix(".bam")
    subprocess.run(
        [
            get_tool_path("samtools"),
            *("view", "-b", "-T", str(root / "data" / "hs37.fa.gz")),
            *("-o", str(bam), str(hs37_cram)),
        ],
        check=True,
    )
    fai = root / "app" / "genomes" / "hs37.fa.gz.fai"
    _offline(monkeypatch, fai)

    code, result = _inspect(capsys, bam, "--ref", "hs37")

    assert code == 2, result
    message = result["error"]["message"]
    assert "doesn't match" not in message
    assert str(fai) in message


def _bam(path: Path, contigs: dict[str, int]) -> Path:
    """A BAM whose @SQ lines are ``contigs``, with reads aligned to the first
    one; with no contigs, an unaligned BAM (uBAM) with no @SQ lines."""
    name = next(iter(contigs), "*")
    reads = [
        f"r{i}\t{0 if contigs else 4}\t{name}\t{1 + 20 * i if contigs else 0}\t"
        f"{60 if contigs else 0}\t{'50M' if contigs else '*'}\t*\t0\t0\t"
        f"{_sequence(50, i)}\t{'I' * 50}"
        for i in range(20)
    ]
    sam = path.with_suffix(".sam")
    sam.write_text(
        "\n".join(
            [f"@HD\tVN:1.6\tSO:{'coordinate' if contigs else 'unsorted'}"]
            + [f"@SQ\tSN:{n}\tLN:{length}" for n, length in contigs.items()]
            + reads
        )
        + "\n",
        encoding="utf-8",
    )
    samtools = get_tool_path("samtools")
    subprocess.run([samtools, "view", "-b", "-o", str(path), str(sam)], check=True)
    sam.unlink()
    return path


def _library_fastas(cram: Path) -> list[Path]:
    """Both FASTAs the fixture installs in the default library, hs37 and hs37d5."""
    genomes = cram.parent.parent / "app" / "genomes"
    return sorted(genomes.glob("*.fa.gz"))


def test_ref_genome_id_with_an_empty_fai_is_missing_even_with_cached_metrics(
    hs37_cram, capsys
):
    """An installed genome whose .fai is empty can't show whether it matches
    the input: that is a missing reference to re-index, never an accepted
    --ref, even when cached metrics would let the run go ahead."""
    root = hs37_cram.parent.parent
    own = root / "data" / "hs37.fa.gz"
    bam = hs37_cram.with_suffix(".bam")
    subprocess.run(
        [
            get_tool_path("samtools"),
            *("view", "-b", "-T", str(own), "-o", str(bam), str(hs37_cram)),
        ],
        check=True,
    )
    code, result = _inspect(capsys, bam, "--ref", str(own))
    assert code == 0, result
    fai = root / "app" / "genomes" / "hs37d5.fa.gz.fai"
    fai.write_bytes(b"")

    code, result = _inspect(capsys, bam, "--ref", "hs37d5")

    assert code == 3, result
    assert result["error"]["code"] == "reference_missing"
    assert str(fai) in result["error"]["message"]
    assert "ref index" in result["error"]["message"]


@pytest.mark.parametrize(
    "contigs",
    [{}, {"contig_x": 3000}],
    ids=["unaligned-without-sq", "unknown-signature"],
)
@pytest.mark.parametrize("online_only", [False, True])
def test_default_library_gives_no_fasta_without_a_matching_signature(
    hs37_cram, capsys, monkeypatch, contigs, online_only
):
    """With no reference_library, only a FASTA whose signature matches the
    input comes from the default library: an unaligned BAM, or one aligned
    to a genome the library lacks, gets none, never the first installed
    genome. An unrelated online-only genome there doesn't stop the run."""
    bam = _bam(hs37_cram.parent / "other.bam", contigs)
    if online_only:
        _offline(monkeypatch, *_library_fastas(hs37_cram))

    code, result = _inspect(capsys, bam)

    assert code == 0, result
    assert result["provenance"]["reference"] is None


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_readiness_and_admission_take_no_unmatched_default_library_fasta(
    hs37_cram, monkeypatch, operation
):
    """Several genomes in the default library, none matching the input: the
    worker, preflight readiness and job admission all select none, so an
    unrelated online-only genome needs no approval."""
    from wgsextract_cli.commands.inspect.reference_choice import run_info_reference
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.variant_files import calculate_bam_md5

    bam = _bam(hs37_cram.parent / "other.bam", {"contig_x": 3000})
    library = _library_fastas(hs37_cram)
    assert len(library) == 2
    _offline(monkeypatch, *library)
    header = get_bam_header(bam)

    assert (
        run_info_reference(None, calculate_bam_md5("", header=header), header) is None
    )
    probed, admission = _readiness_and_admission(
        hs37_cram.parent.parent, bam, operation
    )
    assert probed.fasta is None and probed.unconfirmed is None
    assert not {path for _, path in admission.entries} & set(library)
    assert not admission.unconfirmed_references


def _readiness_and_admission(root: Path, path: Path, operation: str):
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.server.job_paths import online_only_input_entries
    from wgsextract_cli.server.operation_specs import spec_operations
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json
    from wgsextract_cli.server.reference_probe import local_reference

    guard = PathGuard([root])
    probed = local_reference(
        None, path, get_bam_header(path) or "", guard, operation=operation
    )
    values = {"input": str(path)}
    params = with_config_defaults(
        params_from_json(spec_operations()[operation], values)
    )
    return probed, online_only_input_entries(operation, params, values, guard)


def _renamed_bam(cram: Path, name: str) -> Path:
    """The fixture's hs37 alignment as a BAM without a BAM suffix."""
    renamed = cram.parent / name
    subprocess.run(
        [
            get_tool_path("samtools"),
            *("view", "-b", "-T", str(cram.parent.parent / "data" / "hs37.fa.gz")),
            *("-o", str(renamed), str(cram)),
        ],
        check=True,
    )
    return renamed


@pytest.mark.parametrize("name", ["sample", "sample.data"])
@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_admission_discloses_the_default_library_fasta_of_a_renamed_bam(
    hs37_cram, monkeypatch, operation, name
):
    """A BAM without a .bam suffix is still an alignment to inspect and
    qc coverage, so admission reads its header and asks approval for the
    online-only library FASTA that matches it, and only that one."""
    renamed = _renamed_bam(hs37_cram, name)
    hs37, hs37d5 = (
        hs37_cram.parent.parent / "app" / "genomes" / f"{g}.fa.gz"
        for g in ("hs37", "hs37d5")
    )
    _offline(monkeypatch, hs37, hs37d5)

    _, admission = _readiness_and_admission(hs37_cram.parent.parent, renamed, operation)

    disclosed = {path for _, path in admission.entries}
    assert hs37 in disclosed
    assert hs37d5 not in disclosed
    assert not admission.unconfirmed_references


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_admission_names_no_library_fasta_for_a_renamed_bam_without_a_match(
    hs37_cram, monkeypatch, operation
):
    renamed = _bam(hs37_cram.parent / "other.bam", {"contig_x": 3000}).rename(
        hs37_cram.parent / "other"
    )
    library = _library_fastas(hs37_cram)
    _offline(monkeypatch, *library)

    _, admission = _readiness_and_admission(hs37_cram.parent.parent, renamed, operation)

    assert not {path for _, path in admission.entries} & set(library)
    assert not admission.unconfirmed_references


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_admission_discloses_every_library_fasta_for_an_online_only_renamed_input(
    hs37_cram, monkeypatch, operation
):
    """Admission can't read an online-only input's header without
    downloading it, so it can't tell which library FASTA the worker
    would match: it names each online-only one."""
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.server.job_paths import online_only_input_entries
    from wgsextract_cli.server.operation_specs import spec_operations
    from wgsextract_cli.server.path_guard import PathGuard, params_from_json

    renamed = _renamed_bam(hs37_cram, "sample")
    library = _library_fastas(hs37_cram)
    _offline(monkeypatch, renamed, *library)
    values = {"input": str(renamed)}
    params = with_config_defaults(
        params_from_json(spec_operations()[operation], values)
    )
    admission = online_only_input_entries(
        operation, params, values, PathGuard([hs37_cram.parent.parent])
    )

    assert set(library) <= {path for _, path in admission.entries}
