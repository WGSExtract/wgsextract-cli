"""--genome: a folder of the genome library, its genome-config.toml, and the
inputs each command resolves from it."""

import functools
import gzip
import json
import os
import shutil
from argparse import Namespace
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

try:
    import pysam as _pysam
except ImportError:
    _pysam = None

from tests.htslib_helpers import bgzip_index, needs_htslib, sam_to_bam
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.commands.vcf.inputs import resolve_vcf_input
from wgsextract_cli.core import exon_callability, panel
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.genome_library import (
    GENOME_CONFIG_NAME,
    apply_genome_selection,
    pair_stem,
    read_genome_config,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.main import main


@pytest.fixture
def library(tmp_path):
    """An empty genome library set in settings (conftest restores settings)."""
    root = tmp_path / "genomes"
    root.mkdir()
    settings["genome_library"] = str(root)
    return root


def _genome(library: Path, name: str, *files: str) -> Path:
    folder = library / name
    folder.mkdir()
    for rel in files:
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text("x", encoding="utf-8")
    return folder


def _select(genome: str, explicit: set[str] | None = None, **fields) -> Namespace:
    args = Namespace(genome=genome, outdir=None, input=None, **fields)
    apply_genome_selection(args, explicit or set())
    return args


def test_without_a_genome_nothing_changes(library):
    args = Namespace(genome=None, input="x.bam", outdir=None)
    apply_genome_selection(args, set())
    assert args == Namespace(genome=None, input="x.bam", outdir=None)


def test_without_the_setting_genomes_are_in_the_users_workspace(library, monkeypatch):
    settings.pop("genome_library")
    monkeypatch.setattr("wgsextract_cli.core.runtime.repo_root", lambda: library.parent)
    default = Path.home() / "wgs-extract" / "mygenomes"
    with pytest.raises(
        WGSExtractError, match="not found in the My Genomes library"
    ) as e:
        _select("ken", command="info")
    assert str(default / "ken") in str(e.value)


def test_unknown_genome_names_its_folder(library):
    with pytest.raises(WGSExtractError, match="not found in the My Genomes library"):
        _select("nobody", command="info")


def test_first_use_writes_the_config_with_placeholders(library):
    genome = _genome(library, "ken", "crams/ken.cram", "ken.cram.crai", ".ken.bam")

    args = _select("ken", command="microarray")

    assert args.input == str(genome / "crams" / "ken.cram")
    assert args.outdir is None
    assert args.genome_dir == str(genome)
    lines = (genome / GENOME_CONFIG_NAME).read_text(encoding="utf-8").splitlines()
    assert lines[4] == 'alignment = "crams/ken.cram"'
    assert '# vcf = "relative/path/to/file"' in lines[5:]
    assert '# fastq_r1 = "relative/path/to/file"' in lines[5:]
    assert '# fastq_r2 = "relative/path/to/file"' in lines[5:]


def test_an_unchanged_config_is_not_rewritten(library):
    genome = _genome(library, "ken", "ken.bam", "a.vcf.gz", "b.vcf.gz")
    config = genome / GENOME_CONFIG_NAME
    config.write_text('# my notes\nalignment = "ken.bam"\n', encoding="utf-8")

    args = _select("ken", command="info")

    assert args.input == str(genome / "ken.bam")
    assert config.read_text(encoding="utf-8") == '# my notes\nalignment = "ken.bam"\n'


def test_a_bom_config_with_non_ascii_paths_survives_discovery(library):
    # Issue #554 / PR #558: Windows editors save UTF-8 with a byte-order mark;
    # the rewrite after discovery must stay readable UTF-8 on any code page.
    genome = _genome(library, "ken", "Müller.bam", "ken.vcf.gz")
    config = genome / GENOME_CONFIG_NAME
    config.write_bytes('\ufeffalignment = "Müller.bam"\n'.encode())

    assert _select("ken", command="info").input == str(genome / "Müller.bam")
    assert 'vcf = "ken.vcf.gz"' in config.read_text(encoding="utf-8")
    assert _select("ken", command="info").input == str(genome / "Müller.bam")


def test_a_broken_config_is_reported_with_its_path(library):
    genome = _genome(library, "ken", "ken.bam")
    (genome / GENOME_CONFIG_NAME).write_text("alignment = \n", encoding="utf-8")

    with pytest.raises(WGSExtractError, match="Failed to read .*genome-config.toml"):
        _select("ken", command="info")


def test_an_invalid_utf8_config_is_reported_with_its_path(library):
    genome = _genome(library, "ken", "ken.bam")
    config = genome / GENOME_CONFIG_NAME
    config.write_bytes(b'alignment = "\xff"\n')

    with pytest.raises(
        WGSExtractError,
        match=r"Failed to read .*genome-config\.toml: invalid UTF-8 at byte 14",
    ):
        read_genome_config(config)
    with pytest.raises(
        WGSExtractError,
        match=r"Failed to read .*genome-config\.toml: invalid UTF-8 at byte 14",
    ):
        _select("ken", command="info")


def test_a_configured_file_that_is_gone_names_the_config(library):
    genome = _genome(library, "ken", "ken.bam")
    (genome / GENOME_CONFIG_NAME).write_text(
        'alignment = "old.bam"\n', encoding="utf-8"
    )

    with pytest.raises(WGSExtractError, match="Configured alignment does not exist"):
        _select("ken", command="info")


def test_a_configured_absolute_path_outside_the_folder_is_used(library, tmp_path):
    elsewhere = tmp_path / "nas" / "ken.cram"
    elsewhere.parent.mkdir()
    elsewhere.write_text("x", encoding="utf-8")
    genome = _genome(library, "ken", "local.bam")
    (genome / GENOME_CONFIG_NAME).write_text(
        f'alignment = "{elsewhere.as_posix()}"\n', encoding="utf-8"
    )

    assert _select("ken", command="info").input == str(elsewhere)


def test_a_non_string_config_value_is_kept_and_discovery_used(library):
    genome = _genome(library, "ken", "ken.bam")
    (genome / GENOME_CONFIG_NAME).write_text("alignment = 5\n", encoding="utf-8")

    args = _select("ken", command="info")

    assert args.input == str(genome / "ken.bam")
    assert "alignment = 5" in (genome / GENOME_CONFIG_NAME).read_text(encoding="utf-8")


def test_explicit_input_and_outdir_win(library):
    _genome(library, "ken", "ken.bam")

    args = Namespace(genome="ken", input="mine.bam", outdir="mine", command="info")
    apply_genome_selection(args, {"input", "outdir"})

    assert (args.input, args.outdir) == ("mine.bam", "mine")


def test_no_alignment_says_where_to_configure_one(library):
    _genome(library, "ken", "reads.ccs.bam")

    with pytest.raises(WGSExtractError, match="No alignment file found"):
        _select("ken", command="info")


def test_vcf_commands_resolve_the_vcf_and_clear_the_alignment(library):
    genome = _genome(library, "ken", "ken.bam", "calls/ken.vcf.gz")

    args = _select("ken", command="vcf", vcf_cmd="filter", vcf_input=None)

    assert args.vcf_input == str(genome / "calls" / "ken.vcf.gz")
    assert args.input is None


def test_vcf_calling_commands_resolve_the_alignment(library):
    genome = _genome(library, "ken", "ken.bam", "ken.vcf.gz")

    args = _select("ken", command="vcf", vcf_cmd="snp", vcf_input=None)

    assert args.input == str(genome / "ken.bam")
    assert args.vcf_input is None


def test_phase_resolves_both_the_calls_and_the_reads(library):
    # #464 review: `call phase --genome` resolved only one of its two inputs.
    genome = _genome(library, "ken", "ken.bam", "calls/ken.vcf.gz")

    args = _select("ken", command="call", call_cmd="phase", vcf_input=None)
    assert args.input == str(genome / "ken.bam")
    assert args.vcf_input == str(genome / "calls" / "ken.vcf.gz")

    args = _select(
        "ken", {"vcf_input"}, command="call", call_cmd="phase", vcf_input="mine.vcf"
    )
    assert (args.input, args.vcf_input) == (str(genome / "ken.bam"), "mine.vcf")

    args = _select("ken", {"input"}, command="call", call_cmd="phase", vcf_input=None)
    assert args.input is None
    assert args.vcf_input == str(genome / "calls" / "ken.vcf.gz")


def test_explicit_vcf_input_is_kept(library):
    _genome(library, "ken", "a.vcf.gz", "b.vcf.gz")

    args = _select(
        "ken", {"vcf_input"}, command="vcf", vcf_cmd="filter", vcf_input="mine.vcf"
    )

    assert args.vcf_input == "mine.vcf"


def test_ambiguous_vcfs_are_listed(library):
    _genome(library, "ken", "a.vcf.gz", "b.vcf")

    with pytest.raises(
        WGSExtractError, match=r"Ambiguous vcf files.*a\.vcf\.gz, b\.vcf"
    ):
        _select("ken", command="annotate", annotate_cmd="custom", vcf_input=None)


def test_no_vcf_says_where_to_configure_one(library):
    _genome(library, "ken", "ken.bam")

    with pytest.raises(WGSExtractError, match="No vcf file found"):
        _select("ken", qc_cmd="vcf", command="qc", vcf_input=None)


@functools.lru_cache(maxsize=1)
def _cached_parser():
    return build_parser(lazy=True)


def _indexed_vcf(path: Path, pos: int) -> str:
    path.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=1000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        f"chr1\t{pos}\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    return bgzip_index(path)


@pytest.fixture(scope="module")
def _htslib_templates(tmp_path_factory):
    root = tmp_path_factory.mktemp("genome_library_htslib")
    vcfs = {
        pos: Path(_indexed_vcf(root / f"pos_{pos}.vcf", pos)) for pos in (10, 20, 30)
    }
    empty_bam = Path(sam_to_bam(["@SQ\tSN:chr1\tLN:1000"], root / "empty.bam"))
    return {"vcfs": vcfs, "empty_bam": empty_bam}


def _copy_indexed_vcf(templates, pos: int, dest_vcf: Path) -> str:
    src = templates["vcfs"][pos]
    dest_gz = dest_vcf.with_suffix(dest_vcf.suffix + ".gz")
    shutil.copy2(src, dest_gz)
    shutil.copy2(Path(f"{src}.tbi"), Path(f"{dest_gz}.tbi"))
    return str(dest_gz)


def _copy_bam(src: Path, dest: Path) -> str:
    shutil.copy2(src, dest)
    bai = Path(f"{src}.bai")
    if bai.is_file():
        shutil.copy2(bai, Path(f"{dest}.bai"))
    return str(dest)


def _vcf_positions(vcf_path: Path) -> list[str]:
    if _pysam is not None:
        with _pysam.VariantFile(str(vcf_path)) as vf:
            assert len(vf.header.samples) == 1
            return [str(record.pos) for record in vf]
    return run_command(
        ["bcftools", "query", "-f", "%POS\n", str(vcf_path)],
        capture_output=True,
    ).stdout.splitlines()


@needs_htslib
@pytest.mark.parametrize(
    ("command", "selection"),
    [
        (("vcf", "filter"), "explicit"),
        (("vcf", "filter"), "ambiguous"),
        (("vcf", "filter"), "both-flags"),
        (("vcf", "filter"), "same-path"),
        (("vcf", "filter"), "genome-only"),
        (("vcf", "export"), "ambiguous"),
        (("vcf", "export"), "configured-default"),
        (("qc", "vcf"), "ambiguous"),
    ],
)
def test_1219_single_vcf_input_wins_over_genome_discovery(
    tmp_path, capsys, _htslib_templates, command, selection
):
    genome = tmp_path / "genomes" / "A"
    genome.mkdir(parents=True)
    from_genome = str(genome / "a.vcf.gz")
    if selection == "configured-default":
        _copy_bam(_htslib_templates["empty_bam"], genome / "a.bam")
    else:
        _copy_indexed_vcf(_htslib_templates, 10, genome / "a.vcf")
    other = _copy_indexed_vcf(_htslib_templates, 20, tmp_path / "b.vcf")
    config = tmp_path / "config.toml"
    default_vcf = from_genome if selection == "both-flags" else other
    config.write_text(
        f"mygenomes_library = {json.dumps(str(genome.parent))}\n"
        f"default_input_vcf = {json.dumps(default_vcf)}\n",
        encoding="utf-8",
    )
    if selection in {"ambiguous", "both-flags"}:
        _copy_indexed_vcf(_htslib_templates, 30, genome / "second.vcf")

    flags: list[str] = []
    expected_input, expected_pos, expected_role = from_genome, "10", "vcf_input"
    if selection == "configured-default":
        expected_input, expected_pos = other, "20"
    elif selection != "genome-only":
        flags = ["--input", other]
        expected_input, expected_pos, expected_role = other, "20", "input"
    if selection in {"both-flags", "same-path"}:
        expected_role = "vcf_input"
        if selection == "both-flags":
            expected_input, expected_pos = from_genome, "10"
        flags.extend(["--vcf-input", expected_input])

    out = tmp_path / "out"
    main([
        "--config", str(config), *command, "--genome", "A",
        *flags, "--outdir", str(out), "--json",
    ])  # fmt: skip
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert [
        (Path(entry["path"]).resolve(), entry["role"]) for entry in result["inputs"]
    ] == [(Path(expected_input).resolve(), expected_role)]
    if command[1] == "filter":
        filtered = out / "filtered.vcf.gz"
        assert _vcf_positions(filtered) == [expected_pos]
        manifest = json.loads(
            next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
        )
        assert manifest["inputs"] == result["inputs"]
    elif command[1] == "export":
        table = next(out.glob("*.tsv")).read_text(encoding="utf-8")
        assert table.splitlines()[1].split("\t")[:2] == ["chr1", expected_pos]
    else:
        report = (out / "b.vcf.gz.vcfstats.txt").read_text(encoding="utf-8")
        assert any(
            line.startswith("ID\t0\t") and line.endswith("b.vcf.gz")
            for line in report.splitlines()
        )


def test_trio_keeps_an_explicit_proband(library):
    _genome(library, "child", "child.vcf.gz")

    args = _select(
        "child",
        {"proband"},
        command="vcf",
        vcf_cmd="trio",
        proband="mine.vcf.gz",
        vcf_input=None,
    )

    assert (args.proband, args.vcf_input) == ("mine.vcf.gz", None)


def test_fastp_resolves_the_read_pair(library):
    genome = _genome(library, "ken", "ken_R1.fq.gz", "ken_R2.fq.gz", "ken.bam")

    args = _select("ken", command="qc", qc_cmd="fastp", r1=None, r2=None)

    assert (args.r1, args.r2) == (
        str(genome / "ken_R1.fq.gz"),
        str(genome / "ken_R2.fq.gz"),
    )
    assert args.input is None


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("r2_config", [False, True])
def test_orphan_r2_is_not_selected_or_saved_as_r1(library, caplog, linked, r2_config):
    if linked:
        outside = library.parent / "external-genome"
        outside.mkdir()
        (outside / "ken_R2.fastq.gz").write_bytes(b"reads")
        genome = library / "ken"
        genome.symlink_to(outside, target_is_directory=True)
    else:
        genome = _genome(library, "ken", "ken_R2.fastq.gz")
    if r2_config:
        (genome / GENOME_CONFIG_NAME).write_text('fastq_r2 = "ken_R2.fastq.gz"\n')

    with caplog.at_level("INFO"):
        args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert (args.r1, args.r2) == (None, None)
    assert "fastq_r1" not in read_genome_config(genome / GENOME_CONFIG_NAME)
    assert "ken_R2.fastq.gz" in caplog.text
    assert "R1 is missing" in caplog.text


@pytest.mark.parametrize("unlabelled", [False, True])
def test_configured_external_r2_is_not_selected_as_r1(library, unlabelled, caplog):
    genome = _genome(library, "ken")
    r2 = library.parent / "external_R2.fastq"
    r2.write_bytes(b"reads")
    (genome / GENOME_CONFIG_NAME).write_text(f"fastq_r2 = {json.dumps(str(r2))}\n")
    if unlabelled:
        (genome / "unlabelled.fastq").write_bytes(b"reads")
        with pytest.raises(WGSExtractError, match="Ambiguous FASTQ set"):
            _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)
    else:
        with caplog.at_level("INFO"):
            args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)
        assert (args.r1, args.r2) == (None, None)
        assert "R1 is missing" in caplog.text
    assert "fastq_r1" not in read_genome_config(genome / GENOME_CONFIG_NAME)


def test_r1_arriving_after_r2_is_discovered_as_a_pair(library):
    genome = _genome(library, "ken", "ken_R2.fastq.gz")
    _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)
    (genome / "ken_R1.fastq.gz").write_bytes(b"reads")

    args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert (args.r1, args.r2) == (
        str(genome / "ken_R1.fastq.gz"),
        str(genome / "ken_R2.fastq.gz"),
    )


@pytest.mark.parametrize("selection", ["config", "explicit", "discovery"])
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_fastq_mates_must_be_distinct_files(library, selection, link):
    genome = _genome(library, "ken", "ken_R1.fastq")
    r1, r2 = genome / "ken_R1.fastq", genome / "ken_R2.fastq"
    if link == "symlink":
        r2.symlink_to(r1)
    else:
        os.link(r1, r2)
    explicit, paths = set(), {"r1": None, "r2": None}
    if selection == "config":
        (genome / GENOME_CONFIG_NAME).write_text(
            'fastq_r1 = "ken_R1.fastq"\nfastq_r2 = "ken_R2.fastq"\n'
        )
    elif selection == "explicit":
        explicit, paths = {"r1", "r2"}, {"r1": str(r1), "r2": str(r2)}
    with pytest.raises(WGSExtractError, match="R1 and R2 must be different files"):
        _select("ken", explicit, command="reads", reads_cmd="align", **paths)


def test_orphan_r2_and_unlabelled_reads_require_a_choice(library):
    _genome(library, "ken", "ken_R2.fastq.gz", "unlabelled.fastq.gz")

    with pytest.raises(WGSExtractError, match="Ambiguous FASTQ set") as error:
        _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert "ken_R2.fastq.gz" in str(error.value)
    assert "unlabelled.fastq.gz" in str(error.value)
    assert "set fastq_r1 and fastq_r2 to the intended relative path" in str(error.value)


@pytest.mark.parametrize(
    "files,expected",
    [
        (
            ("ken_R1.fastq.gz", "ken_R2.fastq.gz"),
            ("ken_R1.fastq.gz", "ken_R2.fastq.gz"),
        ),
        (("ken.fastq.gz",), ("ken.fastq.gz", None)),
        (("ken_R1.fastq.gz",), ("ken_R1.fastq.gz", None)),
    ],
)
def test_read_pair_and_single_file_discovery_unchanged(
    library, files, expected, caplog
):
    genome = _genome(library, "ken", *files)

    with caplog.at_level("INFO"):
        args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert (args.r1, args.r2) == tuple(
        str(genome / name) if name else None for name in expected
    )
    assert "without an R1 mate" not in caplog.text


def test_explicit_r2_finds_its_r1(library):
    genome = _genome(library, "ken", "ken_1.fastq", "ken_2.fastq")

    args = _select(
        "ken",
        {"r2"},
        command="reads",
        reads_cmd="align",
        r1=None,
        r2=str(genome / "ken_2.fastq"),
    )

    assert args.r1 == str(genome / "ken_1.fastq")


@pytest.mark.parametrize(
    "config_text",
    [
        pytest.param(
            'fastq_r1 = "b_R1.fq"\nfastq_r2 = "b_R2.fq"\n', id="explicit-pair"
        ),
        pytest.param('fastq_r1 = "b_R1.fq"\n', id="r1-infers-r2"),
    ],
)
def test_configured_reads_are_used(library, config_text):
    genome = _genome(library, "ken", "a_R1.fq", "a_R2.fq", "b_R1.fq", "b_R2.fq")
    (genome / GENOME_CONFIG_NAME).write_text(config_text, encoding="utf-8")

    args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert (args.r1, args.r2) == (str(genome / "b_R1.fq"), str(genome / "b_R2.fq"))


def test_several_pacbio_read_bams_are_ambiguous(library):
    _genome(library, "ken", "a.ccs.bam", "b.subreads.bam")

    with pytest.raises(WGSExtractError, match="Ambiguous PacBio read BAM"):
        _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)


def test_a_genome_without_reads_leaves_align_inputs_alone(library):
    _genome(library, "ken", "ken.bam")

    args = _select("ken", command="reads", reads_cmd="align", r1=None, r2=None)

    assert (args.r1, args.r2) == (None, None)


def test_the_parsed_command_line_resolves_genome_inputs(library):
    genome = _genome(library, "ken mcdonald", "ken.cram")

    args, explicit = parse_args(
        *_cached_parser(),
        ["--genome", "ken mcdonald", "microarray", "make", "--formats", "all"],
    )
    apply_genome_selection(args, explicit)

    assert (args.input, args.outdir) == (str(genome / "ken.cram"), None)


@needs_htslib
def test_comprehensive_with_genome_resolves_output_beside_catalogued_lab_input(
    library, tmp_path
):
    from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry

    lab = tmp_path / "lab"
    lab.mkdir()
    bam = Path(
        sam_to_bam(
            [
                "@HD\tVN:1.6\tSO:coordinate",
                "@SQ\tSN:chr1\tLN:248956422",
                "read\t0\tchr1\t1\t60\t4M\t*\t0\t0\tACGT\tIIII",
            ],
            lab / "sample.bam",
        )
    )
    entry = library / "sample"
    entry.mkdir()
    Entry(
        "sample", entry, "Sample", files=[CatalogFile(bam, "alignment", "lab")]
    ).save()
    (entry / GENOME_CONFIG_NAME).write_text(
        f'alignment = "{bam.as_posix()}"\n', encoding="utf-8"
    )
    config = tmp_path / "config.toml"
    config.write_text(f'mygenomes_library = "{library.as_posix()}"\n', encoding="utf-8")
    receipt = tmp_path / "result.json"
    main(
        [
            "--config",
            str(config),
            "--result-file",
            str(receipt),
            "--genome",
            "sample",
            "workflow",
            "run",
            "--dry-run",
            "--skip-calling",
        ]
    )
    params = json.loads(receipt.read_text(encoding="utf-8"))["provenance"]["params"]
    assert (params["input"], params["outdir"]) == (str(bam), str(lab / "WGSEv6"))


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_symlinked_genome_folder_is_allowed(library, tmp_path):
    nas = tmp_path / "nas" / "ken"
    nas.mkdir(parents=True)
    (nas / "ken.bam").write_text("x", encoding="utf-8")
    (library / "ken").symlink_to(nas, target_is_directory=True)

    assert _select("ken", command="info").input == str(library / "ken" / "ken.bam")


def test_a_nested_genome_id_resolves_to_its_own_folder(library):
    genome = library / "test-1000genomes" / "na12878-lowcov-bam"
    genome.mkdir(parents=True)
    (genome / "na12878.bam").write_text("x", encoding="utf-8")

    args, explicit = parse_args(
        *_cached_parser(),
        ["--genome", "test-1000genomes/na12878-lowcov-bam/", "inspect"],
    )
    apply_genome_selection(args, explicit)

    assert (args.input, args.outdir, args.genome_dir) == (
        str(genome / "na12878.bam"),
        None,
        str(genome),
    )
    assert (genome / GENOME_CONFIG_NAME).is_file()


@pytest.mark.parametrize(
    "genome_id",
    [
        "",
        " ",
        ".",
        "..",
        "./ken",
        "../ken",
        "ken/..",
        "a/../ken",
        "a//ken",
        "/ken",
        "//server/share/ken",
        "ken\\x",
        "..\\ken",
        "\\\\server\\share",
        "C:\\ken",
        "C:ken",
        "C:/ken",
    ],
)
def test_genome_ids_that_could_escape_the_library_are_refused(library, genome_id):
    _genome(library, "ken", "ken.bam")
    with pytest.raises(WGSExtractError, match="Genome ID"):
        _select(genome_id, command="info")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_link_out_of_the_library_on_the_way_to_a_genome_is_refused(library, tmp_path):
    outside = tmp_path / "elsewhere"
    (outside / "ken").mkdir(parents=True)
    (outside / "ken" / "ken.bam").write_text("x", encoding="utf-8")
    (library / "people").symlink_to(outside, target_is_directory=True)

    with pytest.raises(WGSExtractError, match="cannot escape the My Genomes library"):
        _select("people/ken", command="info")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("target", ["library", "parent"])
def test_a_genome_linked_to_the_library_or_above_is_refused(library, target):
    destination = library if target == "library" else library.parent
    (library / "loop").symlink_to(destination, target_is_directory=True)

    with pytest.raises(WGSExtractError, match="cannot escape the My Genomes library"):
        _select("loop", command="info")


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs chmod")
def test_a_read_only_genome_folder_still_resolves(library):
    genome = _genome(library, "ken", "ken.bam")
    genome.chmod(0o555)
    try:
        args = Namespace(genome="ken", input=None, outdir="out", command="info")
        apply_genome_selection(args, {"outdir"})
    finally:
        genome.chmod(0o755)

    assert args.input == str(genome / "ken.bam")


@pytest.mark.parametrize(
    "argv",
    [
        ["health", "pgx", "--genome", "ken", "--vcf-input", "sample.vcf"],
        [
            "health",
            "pgx",
            "--genome",
            "ken",
            "--vcf-input",
            "sample.vcf",
            "--alignment",
            "sample.bam",
        ],
        [
            "health",
            "acmg",
            "--genome",
            "ken",
            "--vcf-input",
            "sample.vcf",
            "--research-acmg",
        ],
        ["health", "callability", "--genome", "ken", "--vcf-input", "sample.vcf"],
        [
            "health",
            "panel",
            "audit",
            "--genome",
            "ken",
            "--panel",
            "panel.toml",
            "--vcf-input",
            "sample.vcf",
            "--research-panel",
        ],
    ],
)
@pytest.mark.parametrize(
    "genome_files",
    [
        ("ken.vcf.gz",),
        ("ken.bam", "a.vcf.gz", "b.vcf.gz"),
    ],
)
def test_health_vcf_commands_keep_explicit_vcf_override(library, argv, genome_files):
    genome = _genome(library, "ken", *genome_files)

    args, explicit = parse_args(*_cached_parser(), argv)
    apply_genome_selection(args, explicit)
    assert args.input is None
    assert args.vcf_input == "sample.vcf"
    resolve_vcf_input(args)

    assert args.vcf_input == "sample.vcf"
    assert args.input is None
    assert args.outdir is None
    assert args.genome_dir == str(genome)


@pytest.mark.parametrize(
    "argv",
    [
        ["health", "pgx", "--genome", "ken", "--input", "sample.vcf"],
        [
            "health",
            "acmg",
            "--genome",
            "ken",
            "--input",
            "sample.vcf",
            "--research-acmg",
        ],
        ["health", "callability", "--genome", "ken", "--input", "sample.vcf"],
    ],
)
def test_health_vcf_commands_keep_explicit_input_override_on_vcf_only_genome(
    library, argv
):
    genome = _genome(library, "ken", "a.vcf.gz", "b.vcf.gz")
    settings["default_input_vcf"] = str(genome / "a.vcf.gz")

    args, explicit = parse_args(*_cached_parser(), argv)
    apply_genome_selection(args, explicit)
    resolve_vcf_input(args)

    assert args.input == "sample.vcf"
    assert args.vcf_input is None
    assert args.outdir is None
    assert args.genome_dir == str(genome)


@pytest.mark.parametrize(
    ("argv", "expected_inputs"),
    [
        (
            ["ancestry", "relate", "--genome", "ken", "a.vcf", "b.vcf"],
            ["a.vcf", "b.vcf"],
        ),
        (
            ["reads", "merge", "--genome", "ken", "run1.bam", "run2.bam"],
            ["run1.bam", "run2.bam"],
        ),
    ],
)
@pytest.mark.parametrize(
    "genome_files",
    [
        ("ken.vcf.gz",),
        ("run1.bam", "run2.bam"),
        ("ken.bam",),
    ],
)
def test_multi_input_commands_skip_genome_alignment_resolution(
    library, argv, expected_inputs, genome_files
):
    genome = _genome(library, "ken", *genome_files)

    args, explicit = parse_args(*_cached_parser(), argv)
    apply_genome_selection(args, explicit)

    assert args.inputs == expected_inputs
    assert args.input is None
    assert args.outdir is None
    assert args.genome_dir == str(genome)


@pytest.mark.parametrize(
    "genome_files",
    [
        ("ken.vcf.gz",),
        ("ken_R1.fq.gz", "ken_R2.fq.gz"),
    ],
)
def test_reads_archive_skips_genome_alignment_resolution(library, genome_files):
    genome = _genome(library, "ken", *genome_files)

    args, explicit = parse_args(
        *_cached_parser(),
        [
            "reads",
            "archive",
            "--genome",
            "ken",
            "--r1",
            "sample_R1.fq.gz",
            "--output",
            "sample.wgfq",
        ],
    )
    apply_genome_selection(args, explicit)

    assert args.r1 == "sample_R1.fq.gz"
    assert args.r2 is None
    assert args.input is None
    assert args.genome_dir == str(genome)


class _HeaderOnlyBytesResource:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read_bytes(self) -> bytes:
        return self._payload


class _HeaderOnlyFilesRoot:
    def __init__(self, real_root: Any, target: str, payload: bytes) -> None:
        self._real_root = real_root
        self._target = target
        self._payload = payload

    def joinpath(self, *descendants: str) -> Any:
        if len(descendants) == 1 and descendants[0] == self._target:
            return _HeaderOnlyBytesResource(self._payload)
        return self._real_root.joinpath(*descendants)


_ORIG_LOAD_ANNOTATIONS = panel.load_annotations.__wrapped__


def _load_contig_header_annotations(build: str) -> panel.Annotations:
    """Invoke the real production ``panel.load_annotations`` parser on the
    shipped table's contig/header lines (``GENE1`` is synthetic in ``exons.tsv``)."""
    target = f"assets/panel/genes_{build}.tsv.gz"
    real_files = resources.files
    real_root = real_files("wgsextract_cli")
    raw = gzip.decompress(real_root.joinpath(target).read_bytes())
    filtered = b"".join(
        line
        for line in raw.splitlines(keepends=True)
        if line.startswith((b"#", b"chrom\t"))
    )
    payload = gzip.compress(filtered, compresslevel=1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel.resources,
            "files",
            lambda pkg: (
                _HeaderOnlyFilesRoot(real_root, target, payload)
                if pkg == "wgsextract_cli"
                else real_files(pkg)
            ),
        )
        return _ORIG_LOAD_ANNOTATIONS(build)


@needs_htslib
def test_health_callability_dispatches_explicit_vcf_on_vcf_only_genome(
    tmp_path, capsys, monkeypatch, _htslib_templates
):
    monkeypatch.setattr(panel, "load_annotations", _load_contig_header_annotations)
    genome = tmp_path / "genomes" / "ken"
    genome.mkdir(parents=True)
    _copy_indexed_vcf(_htslib_templates, 10, genome / "ken.vcf")
    explicit_gvcf = tmp_path / "sample.g.vcf"
    explicit_gvcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr7,length=1000>\n"
        '##ALT=<ID=NON_REF,Description="Reference block">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr7\t100\t.\tA\t<NON_REF>\t.\t.\tEND=300\tGT:DP:GQ\t0/0:30:99\n",
        encoding="utf-8",
    )
    explicit_path = bgzip_index(explicit_gvcf)
    exons = tmp_path / "exons.tsv"
    exons.write_text(
        "# Test exons.\n"
        "#contig\tchr7\t1000\n" + "\t".join(exon_callability.MODEL_COLUMNS) + "\n"
        "GENE1\tNM_1.1\tMANE Select\t+\t1\t1\tchr7\t120\t220\t120\t220\t\n",
        encoding="utf-8",
    )
    config = tmp_path / "config.toml"
    config.write_text(
        f"mygenomes_library = {json.dumps(str(genome.parent))}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"

    main(
        [
            "--config",
            str(config),
            "health",
            "callability",
            "--genome",
            "ken",
            "--vcf-input",
            explicit_path,
            "--genes",
            "GENE1",
            "--exons",
            str(exons),
            "--outdir",
            str(out),
            "--json",
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "ok"
    assert [
        (Path(entry["path"]).resolve(), entry["role"]) for entry in result["inputs"]
    ] == [(Path(explicit_path).resolve(), "vcf_input")]


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("HG00096_R1", "HG00096"),
        ("sample.2", "sample"),
        ("s_S1_L001_R2_001", "s_S1_L001_001"),
        ("s_R1_val_1", "s_val_1"),
        ("reads_1_001", "reads_001"),
        ("R1", "R1"),
        ("run12", "run12"),
    ],
)
def test_pair_stem_drops_the_mate_marker(stem, expected):
    assert pair_stem(stem) == expected
