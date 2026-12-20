"""`inspect --input sample.cram --ref <genome id>` (#2859: an hs37 CRAM said
"the hs37 reference is not installed" after `ref get hs37`; `--ref hs37d5` was
ignored; `--ref bla-bla-bla` was accepted once a metrics cache existed).
Automatic use of installed references with no `--ref` is #2886."""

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
from wgsextract_cli.core.ref_library import catalog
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
    signatures = {
        "hs37": sequence_signature(_CONTIGS),
        "hs37d5": sequence_signature({**_CONTIGS, **_DECOY}),
    }
    for code, signature in signatures.items():
        monkeypatch.setitem(
            REFERENCE_MODELS, signature, [code, "rCRS", f"{code}.fa.gz"]
        )
    catalog_genomes = [
        {**g, "md5": signatures.get(g["code"], g["md5"])}
        for g in catalog.get_available_genomes()
    ]
    monkeypatch.setattr(catalog, "get_available_genomes", lambda: catalog_genomes)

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


def test_no_ref_keeps_the_not_installed_warning_naming_the_genome_id(hs37_cram, capsys):
    """With no --ref and no reference_library, inspect searches no library,
    as before #2859; the warning names the genome ID to pass as --ref."""
    code, result = _inspect(capsys, hs37_cram)

    assert code == 0, result
    assert not result["metrics"].get("avg_read_len")
    assert result["provenance"]["reference"] is None
    warning = next(
        w for w in result["warnings"] if w["code"] == "cram_reference_missing"
    )
    assert "the hs37 reference is not installed" in warning["message"]
    assert "ref get hs37) and pass --ref hs37," in warning["message"]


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


@pytest.mark.parametrize("command", [("inspect", "--detailed"), ("qc", "coverage")])
def test_online_only_genome_id_fasta_is_not_read_offline(
    hs37_cram, capsys, monkeypatch, command
):
    """A genome ID's FASTA goes through online-only admission as a FASTA path
    does: a local .fai doesn't let the run read an online-only body."""
    fasta = hs37_cram.parent.parent / "app" / "genomes" / "hs37.fa.gz"
    _offline(monkeypatch, fasta)

    code, result = _run(capsys, *command, "--input", str(hs37_cram), "--ref", "hs37")

    assert code == 2, result
    assert str(fasta) in result["error"]["message"]
    assert not result.get("metrics")


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_admission_discloses_the_online_only_fasta_of_a_genome_id(
    hs37_cram, monkeypatch, operation
):
    """The CLI's admission names the genome ID's FASTA, and only that one."""
    from wgsextract_cli.api._online_only import check_reference_inputs
    from wgsextract_cli.api._params import with_config_defaults
    from wgsextract_cli.core.online_only import OnlineOnlyError
    from wgsextract_cli.server.operation_specs import spec_operations
    from wgsextract_cli.server.path_guard import params_from_json

    genomes = hs37_cram.parent.parent / "app" / "genomes"
    hs37, hs37d5 = genomes / "hs37.fa.gz", genomes / "hs37d5.fa.gz"
    _offline(monkeypatch, hs37, hs37d5)
    params = with_config_defaults(
        params_from_json(
            spec_operations()[operation], {"input": str(hs37_cram), "ref": "hs37"}
        )
    )

    with pytest.raises(OnlineOnlyError) as refused:
        check_reference_inputs(params)

    assert str(hs37) in str(refused.value)
    assert str(hs37d5) not in str(refused.value)


@pytest.mark.parametrize("operation", ["inspect", "qc/coverage"])
def test_server_submission_refuses_a_genome_id_ref(hs37_cram, operation):
    """Genome IDs are for the command line: a guarded server submission
    still needs an absolute --ref path, so the path guard sees the file."""
    from tests.server_preflight_helpers import estimate_adapter
    from wgsextract_cli.server.operation_specs import find_spec
    from wgsextract_cli.server.path_guard import PathGuard, RequestError

    root = hs37_cram.parent.parent
    manager = estimate_adapter(config_path=root / "config.toml")

    with pytest.raises(RequestError, match="'ref' must be an absolute path"):
        manager.prepare_submission(
            find_spec(operation),
            {"input": str(hs37_cram), "ref": "hs37", "outdir": str(root / "out")},
            PathGuard([root]),
        )


def _coverage(capsys, cram: Path, *options: str) -> tuple[int, dict]:
    return _run(capsys, "qc", "coverage", "--input", str(cram), *options)


def test_qc_coverage_ref_genome_id_selects_the_installed_genome(hs37_cram, capsys):
    code, result = _coverage(capsys, hs37_cram, "--ref", "hs37")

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
    "gzi_bytes", [b"", b"\x01" + b"\x00" * 7], ids=["empty", "short"]
)
def test_ref_genome_id_with_a_damaged_gzi_is_missing_even_with_cached_metrics(
    hs37_cram, capsys, gzi_bytes
):
    """A valid .fai doesn't make the genome usable when its BGZF index is
    empty or shorter than its entry count says: that is a missing reference
    to re-index, even when cached metrics would let the run go ahead."""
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
    gzi = root / "app" / "genomes" / "hs37d5.fa.gz.gzi"
    gzi.write_bytes(gzi_bytes)

    code, result = _inspect(capsys, bam, "--ref", "hs37d5")

    assert code == 3, result
    assert result["error"]["code"] == "reference_missing"
    assert str(gzi) in result["error"]["message"]
    assert "ref index" in result["error"]["message"]


def test_ref_genome_id_with_an_empty_fai_is_missing_for_an_unaligned_bam(
    hs37_cram, capsys
):
    """The .fai check doesn't depend on the input having a signature."""
    ubam = _bam(hs37_cram.parent / "reads.bam", {})
    fai = hs37_cram.parent.parent / "app" / "genomes" / "hs37.fa.gz.fai"
    fai.write_bytes(b"")

    code, result = _inspect(capsys, ubam, "--ref", "hs37")

    assert code == 3, result
    assert result["error"]["code"] == "reference_missing"
    assert str(fai) in result["error"]["message"]


def _cram(folder: Path, contigs: dict[str, int], writer_name: str) -> Path:
    """An indexed CRAM of reads on the first of ``contigs``, written against a
    FASTA named ``writer_name`` that is then removed."""
    folder.mkdir()
    writer = _fasta(folder / writer_name, contigs)
    first = next(iter(contigs))
    reads = [
        f"r{i}\t0\t{first}\t{1 + 20 * i}\t60\t50M\t*\t0\t0\t"
        f"{_sequence(contigs[first], 0)[20 * i : 20 * i + 50]}\t{'I' * 50}"
        for i in range(40)
    ]
    sam = folder / "in.sam"
    sam.write_text(
        "\n".join(
            ["@HD\tVN:1.6\tSO:coordinate"]
            + [f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs.items()]
            + reads
        )
        + "\n",
        encoding="utf-8",
    )
    cram = folder / "sample.cram"
    samtools = get_tool_path("samtools")
    subprocess.run(
        [samtools, "view", "-C", "-T", str(writer), "-o", str(cram), str(sam)],
        check=True,
    )
    subprocess.run([samtools, "index", str(cram)], check=True)
    sam.unlink()
    for suffix in ("", ".fai", ".gzi"):
        Path(f"{writer}{suffix}").unlink()
    return cram


@pytest.fixture
def chm13_cram(hs37_cram, tmp_path, monkeypatch):
    """A CRAM whose dictionary is the CHM13 v2.0 one T2Tv20 and T2Tv20u share,
    with neither installed and no reference file name in its header."""
    from wgsextract_cli.core.ref_library import models

    contigs = {"chrY": 3000}
    cram = _cram(tmp_path / "chm13", contigs, "writer.fa.gz")
    signature = sequence_signature(contigs)
    shared = models._CHM13_V2_SIGNATURE
    monkeypatch.setattr(models, "_CHM13_V2_SIGNATURE", signature)
    monkeypatch.setitem(REFERENCE_MODELS, signature, REFERENCE_MODELS[shared])
    genomes = [
        {**g, "md5": signature} if g["md5"] == shared else g
        for g in catalog.get_available_genomes()
    ]
    monkeypatch.setattr(catalog, "get_available_genomes", lambda: genomes)
    return cram


def _missing_reference_messages(capsys, cram: Path) -> tuple[str, str]:
    """The warning without --detailed, and the error with it."""
    code, result = _inspect(capsys, cram)
    assert code == 0, result
    warning = next(
        w for w in result["warnings"] if w["code"] == "cram_reference_missing"
    )
    code, detailed = _inspect(capsys, cram, "--detailed")
    assert code == 2, detailed
    return warning["message"], detailed["error"]["message"]


def test_missing_reference_advice_names_the_unmasked_chm13_its_chry_identifies(
    chm13_cram, capsys, monkeypatch
):
    """T2Tv20 comes first in the catalog; chrY's M5 says T2Tv20u, the only
    one `--ref` accepts."""
    import hashlib

    from wgsextract_cli.core.ref_library import models

    chry = hashlib.md5(_sequence(3000, 0).encode()).hexdigest()
    monkeypatch.setattr(models, "CHM13_CHRY_UNMASKED_MD5", chry)

    for message in _missing_reference_messages(capsys, chm13_cram):
        assert "ref get T2Tv20u) and pass --ref T2Tv20u," in message
        assert "T2Tv20)" not in message
        assert "--ref T2Tv20," not in message


def test_missing_reference_advice_names_no_chm13_variant_when_ambiguous(
    chm13_cram, capsys
):
    for message in _missing_reference_messages(capsys, chm13_cram):
        assert "(wgsextract ref get) or pass --ref with its FASTA" in message
        assert "T2Tv20" not in message


def test_mismatch_never_recommends_a_genome_id_from_the_contig_count(
    hs37_cram, capsys, tmp_path
):
    """86 contigs is hs37d5's count, but this unknown dictionary's signature
    isn't hs37d5's: the message mustn't recommend the ID it just refused."""
    contigs = {"c0": 3000, **{f"c{i}": 100 for i in range(1, 86)}}
    cram = _cram(tmp_path / "unknown", contigs, "writer.fa.gz")

    code, result = _inspect(capsys, cram, "--ref", "hs37d5", "--detailed")

    assert code == 2, result
    message = result["error"]["message"]
    assert "--ref hs37d5 doesn't match" in message
    assert "aligned to another reference genome" in message
    assert "Pass --ref hs37d5" not in message
