"""`wgsextract tools needs -- COMMAND`: the reference data a command line needs
and the library lacks, so the desktop app can offer to install it before the
run (a CRAM whose hs37d5 wasn't installed ran `info` and reported "Could not
compute" for every read-based field)."""

import json
import shutil
import subprocess
from collections.abc import Iterator
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import sam_to_bam
from tests.prepared_data import sparse_truncate
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import _command_names_snapshot
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.main import main

pytestmark = pytest.mark.skipif(
    not get_tool_path("samtools"), reason="samtools not available"
)

# 86 sequences with hs37d5's chr1 length: the catalog's hs37d5 by contig count.
HS37D5_LIKE = [("1", 249250621)] + [(f"c{i}", 1000 + i) for i in range(85)]
READ = "r1\t0\tc0\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"

_PARSER_IGNORED_SETTINGS = frozenset(
    {"state_directory", "reference_library", "genome_library"}
)
_FIXTURE_CACHE_DIR: Path | None = None


@cache
def _real_build_parser() -> Any:
    from wgsextract_cli.cli import parser as cli_parser

    return cli_parser.build_parser


def _parser_settings_snapshot() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in settings.items()
            if key not in _PARSER_IGNORED_SETTINGS
        )
    )


@lru_cache(maxsize=16)
def _cached_parser_for(
    settings_snapshot: tuple[tuple[str, str], ...],
    command_names: tuple[tuple[str, str], ...],
    lazy: bool,
) -> tuple[Any, Any]:
    del settings_snapshot, command_names
    return _real_build_parser()(lazy=lazy)


@pytest.fixture(scope="module", autouse=True)
def _ref_needs_cache_dir(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[Path]:
    global _FIXTURE_CACHE_DIR
    cache_dir = shared_basetemp_cache(tmp_path_factory, "ref-needs")
    prev = _FIXTURE_CACHE_DIR
    _FIXTURE_CACHE_DIR = cache_dir
    try:
        yield cache_dir
    finally:
        _FIXTURE_CACHE_DIR = prev


@pytest.fixture(autouse=True)
def _fast_ref_needs_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    from wgsextract_cli.cli import parser as cli_parser

    _real_build_parser()

    def _cached_build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        return _cached_parser_for(
            _parser_settings_snapshot(), _command_names_snapshot(), lazy
        )

    monkeypatch.setattr(cli_parser, "build_parser", _cached_build_parser)
    install_tool_version_cache(monkeypatch)


def _write_sized_placeholder(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    sparse_truncate(path, size)


def _header(contigs):
    return ["@HD\tVN:1.6\tSO:coordinate"] + [
        f"@SQ\tSN:{name}\tLN:{length}" for name, length in contigs
    ]


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "reference"
    (lib / "genomes").mkdir(parents=True)
    return lib


def _install_fasta(
    library: Path, name: str, contigs, *, like: str | None = None, m5: str = ""
) -> Path:
    """An indexed FASTA in the library with these sequence lengths (the
    sequence itself is never read), and a .dict like an installed genome's:
    the M5 checksums of the alignment file ``like``, or ``m5`` for every
    sequence (a different genome's sequences)."""
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.ref_library.assets import (
        header_sequences,
        reference_dict_path,
    )

    fasta = library / "genomes" / name
    fasta.parent.mkdir(parents=True, exist_ok=True)
    fasta.write_text(">c0\nACGT\n", encoding="utf-8")
    Path(f"{fasta}.fai").write_text(
        "".join(f"{n}\t{ln}\t0\t60\t61\n" for n, ln in contigs), encoding="utf-8"
    )
    recorded = header_sequences(get_bam_header(like) or "") if like else []
    sums = {sq["SN"]: sq.get("M5", "") for sq in recorded}
    Path(reference_dict_path(fasta)).write_text(
        "\n".join(
            ["@HD\tVN:1.0"]
            + [
                f"@SQ\tSN:{n}\tLN:{ln}\tM5:{m5 or sums.get(n) or '0' * 32}"
                for n, ln in contigs
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return fasta


def _cram(tmp_path: Path, contigs) -> str:
    """A real CRAM with this sequence dictionary (written against a throwaway
    FASTA so the library under test doesn't hold its reference)."""
    work = tmp_path / "writer"
    work.mkdir()
    ref = work / "ref.fa"
    ref.write_text(
        "".join(f">{n}\n{'A' * min(ln, 50)}\n" for n, ln in contigs), encoding="utf-8"
    )
    samtools = get_tool_path("samtools")
    assert samtools is not None
    subprocess.run([samtools, "faidx", str(ref)], check=True)
    sam = work / "in.sam"
    sam.write_text(
        "\n".join(_header(contigs) + [READ.replace("ACGT", "AAAA")]) + "\n",
        encoding="utf-8",
    )
    cram = tmp_path / "sample.cram"
    subprocess.run(
        [samtools, "view", "-C", "-T", str(ref), "-o", str(cram), str(sam)],
        check=True,
    )
    return str(cram)


def _hs37d5_bam(tmp_path: Path) -> str:
    lines = tuple(_header(HS37D5_LIKE) + [READ])
    samtools = get_tool_path("samtools")
    dest = tmp_path / "sample.bam"
    if _FIXTURE_CACHE_DIR is not None and samtools is not None:
        cached = atomic_fixture_cache(
            _FIXTURE_CACHE_DIR,
            json.dumps(("bam", lines)).encode("utf-8"),
            source_files=(Path(__file__),),
            tools=(samtools,),
            names=("sample.bam", "sample.bam.bai"),
            build=lambda root: sam_to_bam(list(lines), root / "sample.bam"),
        )
        shutil.copy2(cached / "sample.bam", dest)
        shutil.copy2(cached / "sample.bam.bai", Path(f"{dest}.bai"))
        return str(dest)
    return sam_to_bam(list(lines), dest)


def _needs(capsys, library: Path, *command: str) -> list[dict]:
    config = library.parent / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    capsys.readouterr()
    main(["--config", str(config), "--json", "tools", "needs", "--", *command])
    return json.loads(capsys.readouterr().out)["details"]["missing"]


def test_info_on_a_cram_whose_reference_is_missing_names_its_install(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)

    missing = _needs(capsys, library, "inspect", "--input", cram)

    assert [(m["kind"], m["name"]) for m in missing] == [("genome", "hs37d5")]
    assert missing[0]["installArguments"] == ["ref", "get", "hs37d5"]


def test_the_installed_reference_satisfies_a_cram(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)

    assert _needs(capsys, library, "inspect", "--input", cram) == []


def test_same_names_and_lengths_with_other_sequences_cannot_decode_a_cram(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, m5="f" * 32)

    assert [m["id"] for m in _needs(capsys, library, "inspect", "--input", cram)] == [
        "hs37d5"
    ]


def test_a_bam_needs_a_reference_holding_its_contigs(tmp_path, library, capsys):
    bam = _hs37d5_bam(tmp_path)
    # Same build, other contig names: bcftools can't call this BAM against it.
    _install_fasta(library, "hg19.fa.gz", [("chr1", 249250621), ("chrM", 16571)])

    calls = _needs(capsys, library, "call", "small", "--input", bam)

    assert [m["id"] for m in calls] == ["hs37d5"]


def test_mt_haplogroup_on_a_bam_needs_the_reference(tmp_path, library, capsys):
    bam = _hs37d5_bam(tmp_path)

    missing = _needs(capsys, library, "lineage", "mt", "--input", bam)

    assert [m["id"] for m in missing] == ["hs37d5", "haplogrep-trees"]


def test_realign_decodes_a_cram_with_a_matching_target(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    target = _install_fasta(tmp_path / "elsewhere", "target.fa", HS37D5_LIKE, like=cram)

    missing = _needs(
        capsys, library, "reads", "realign", "--input", cram, "--ref", str(target)
    )

    assert missing == []


def test_a_new_library_folder_is_where_the_install_goes(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    new = tmp_path / "new-library"

    missing = _needs(capsys, library, "inspect", "--input", cram, "--ref", str(new))

    assert missing[0]["installArguments"] == [
        "ref",
        "get",
        "hs37d5",
        "--ref",
        str(new),
    ]


def test_the_commands_own_config_chooses_the_library(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)
    other = tmp_path / "other"
    (other / "genomes").mkdir(parents=True)
    other_config = tmp_path / "other.toml"
    other_config.write_text(
        f"reference_library = {json.dumps(str(other))}\n", encoding="utf-8"
    )

    missing = _needs(
        capsys, library, "inspect", "--config", str(other_config), "--input", cram
    )

    assert missing[0]["installArguments"] == [
        "--config",
        str(other_config.resolve()),
        "ref",
        "get",
        "hs37d5",
    ]
    # The outer settings are back once the check is done.
    assert _needs(capsys, library, "inspect", "--input", cram) == []


def test_another_genome_of_the_same_build_cannot_decode_a_cram(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hg19.fa.gz", [("chr1", 249250621), ("chrM", 16571)])

    missing = _needs(capsys, library, "inspect", "--input", cram)

    assert [m["id"] for m in missing] == ["hs37d5"]


def test_a_bam_needs_no_reference_to_read_but_one_to_call_variants(
    tmp_path, library, capsys
):
    bam = _hs37d5_bam(tmp_path)

    assert _needs(capsys, library, "inspect", "--input", bam) == []
    calls = _needs(capsys, library, "call", "small", "--input", bam)
    assert [m["id"] for m in calls] == ["hs37d5"]
    # The GUI's Default calling button runs call all (PR 1060 review).
    calls = _needs(capsys, library, "call", "all", "--input", bam)
    assert [m["id"] for m in calls] == ["hs37d5"]


def test_an_explicit_fasta_is_trusted(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    fasta = tmp_path / "mine.fa"
    fasta.write_text(">1\nA\n", encoding="utf-8")

    assert (
        _needs(capsys, library, "inspect", "--input", cram, "--ref", str(fasta)) == []
    )


def test_a_header_only_command_needs_nothing(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)

    assert _needs(capsys, library, "inspect", "build", "--input", cram) == []


def test_a_command_line_that_does_not_parse_needs_nothing(library, capsys):
    assert _needs(capsys, library, "inspect", "--no-such-option") == []


def test_missing_annotation_data_names_its_download(tmp_path, library, capsys):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )

    missing = _needs(capsys, library, "annotate", "clinvar", "--vcf-input", str(vcf))

    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "clinvar")]
    assert missing[0]["installArguments"][:3] == ["data", "get", "clinvar"]


def _vcf(tmp_path: Path) -> str:
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    return str(vcf)


def test_1419_gnomad_install_suggestion_explicitly_enables_download(
    tmp_path, library, capsys
):
    missing = _needs(
        capsys, library, "annotate", "gnomad", "--vcf-input", _vcf(tmp_path)
    )

    assert [resource["id"] for resource in missing] == ["gnomad"]
    assert missing[0]["installArguments"][:3] == ["data", "get", "gnomad"]


def test_annotation_reads_the_vcf_the_command_would(tmp_path, library, capsys):
    vcf = _vcf(tmp_path)

    by_input = _needs(capsys, library, "annotate", "clinvar", "--input", vcf)

    assert [m["id"] for m in by_input] == ["clinvar"]


def test_annotation_reads_the_configured_default_vcf(tmp_path, library, capsys):
    vcf = _vcf(tmp_path)
    cram = _cram(tmp_path, HS37D5_LIKE)
    config = tmp_path / "defaults.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        f"default_input_vcf = {json.dumps(vcf)}\n"
        f"input_path = {json.dumps(cram)}\n",
        encoding="utf-8",
    )

    missing = _needs(capsys, library, "annotate", "clinvar", "--config", str(config))

    # The configured CRAM isn't read, so its genome isn't needed.
    assert [m["id"] for m in missing] == ["clinvar"]


def test_the_check_is_not_recorded_as_the_last_run(tmp_path, library, capsys):
    from wgsextract_cli.core.last_run import last_run_path

    state = tmp_path / "state"
    logs = tmp_path / "logs"
    config = library.parent / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n"
        f"state_directory = {json.dumps(str(state))}\n"
        f"log_dir = {json.dumps(str(logs))}\n",
        encoding="utf-8",
    )
    main(
        ["--config", str(config), "tools", "needs", "--", "inspect", "--input", "x.bam"]
    )

    assert not last_run_path().exists()
    assert not logs.exists() or not any(logs.iterdir())


def test_report_json_prints_only_the_missing_list(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    config = library.parent / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    capsys.readouterr()

    main(
        [
            "--config",
            str(config),
            "tools",
            "needs",
            "--report-json",
            "--",
            "inspect",
            "--input",
            cram,
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert [m["id"] for m in report["missing"]] == ["hs37d5"]


def _install_transcripts(library: Path, build: str = "hg38") -> None:
    target = library / "ref"
    target.mkdir(parents=True, exist_ok=True)
    (target / f"transcripts_{build}.bed.gz").write_bytes(b"")
    (target / f"transcripts_{build}.bed.gz.tbi").write_bytes(b"")


def test_info_gene_reports_missing_gene_map_and_cram_reference_only(
    tmp_path, library, capsys
):
    # Default hg38 gene query needs the RefSeq gene map transcripts in reference data.
    missing = _needs(capsys, library, "lookup", "gene", "--gene", "BRCA1")
    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "gene-map")]
    assert missing[0]["installArguments"] == ["data", "get", "gene-map"]

    # T2T has no refGene transcript models, so gene-map is not required.
    assert (
        _needs(capsys, library, "lookup", "gene", "--gene", "BRCA1", "--build", "t2t")
        == []
    )

    # Unannotated VCF does not trigger VCF-annotation prerequisites (only gene-map).
    vcf = _vcf(tmp_path)
    vcf_missing = _needs(
        capsys, library, "lookup", "gene", "--gene", "BRCA1", "--vcf-input", vcf
    )
    assert [m["id"] for m in vcf_missing] == ["gene-map"]

    # Once hg38 transcript models exist, lookup gene with the VCF needs nothing.
    _install_transcripts(library, "hg38")
    assert (
        _needs(capsys, library, "lookup", "gene", "--gene", "BRCA1", "--vcf-input", vcf)
        == []
    )

    # A CRAM input needs both its reference genome and its build's gene map.
    cram = _cram(tmp_path, HS37D5_LIKE)
    cram_missing = _needs(
        capsys, library, "lookup", "gene", "--gene", "BRCA1", "--input", cram
    )
    assert [(m["kind"], m["id"]) for m in cram_missing] == [
        ("genome", "hs37d5"),
        ("annotation", "gene-map"),
    ]

    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)
    _install_transcripts(library, "hg19")
    assert (
        _needs(capsys, library, "lookup", "gene", "--gene", "BRCA1", "--input", cram)
        == []
    )


def test_ancestral_roots_needs_its_reference_unless_it_may_download(
    tmp_path, library, capsys
):
    raw = tmp_path / "chip.txt"
    raw.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8")
    command = ["ancestry", "admixture", "--input", str(raw)]

    missing = _needs(capsys, library, *command)
    assert [(m["kind"], m["id"]) for m in missing] == [
        ("annotation", "ancestry-reference")
    ]
    assert missing[0]["installArguments"][:3] == ["data", "get", "ancestry"]

    # With --download the command fetches the reference itself.
    assert _needs(capsys, library, *command, "--download") == []

    # Once installed, nothing is missing.
    from wgsextract_cli.core import ancestry_reference

    installed = library / ancestry_reference.FOLDER / ancestry_reference.NAME
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")
    assert _needs(capsys, library, *command) == []


def test_lineage_y_needs_yleaf_tables_unless_installed_or_download(
    tmp_path, library, capsys
):
    bam = _hs37d5_bam(tmp_path)
    command = ["lineage", "y", "--input", str(bam)]

    missing = _needs(capsys, library, *command)
    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "yleaf-tables")]
    # One Reference Data entry installs every tree.
    assert missing[0]["installArguments"] == ["data", "get", "yleaf"]

    # Several missing trees still need only that one install.
    multi = _needs(capsys, library, *command, "--tree", "yfull,ftdna,isogg")
    assert [m["id"] for m in multi] == ["yleaf-tables"]

    # With --download the command fetches the tables itself.
    assert _needs(capsys, library, *command, "--download") == []

    # Once all default yfull assets exist with expected sizes, nothing is missing.
    from wgsextract_cli.ydna.yleaf_native import trees

    for asset in trees.tree_download_assets("yfull", "hg38", library, use_panel=True):
        for rel, meta in asset.files.items():
            _write_sized_placeholder(asset.extract_root / rel, meta["size"])
    assert _needs(capsys, library, *command) == []


def test_lineage_mt_needs_selected_haplogrep_tree_unless_installed_or_download(
    tmp_path, library, capsys
):
    vcf = _vcf(tmp_path)
    command = ["lineage", "mt", "--input", str(vcf), "--tree", "mitotree-rcrs"]

    missing = _needs(capsys, library, *command)
    assert [(m["kind"], m["id"]) for m in missing] == [
        ("annotation", "haplogrep-trees")
    ]
    assert missing[0]["installArguments"] == ["data", "get", "haplogrep"]

    # With --download the command fetches the tree itself.
    assert _needs(capsys, library, *command, "--download") == []

    # Once cached with expected sizes, nothing is missing.
    from wgsextract_cli.core import haplogrep_trees

    def install(tree_id: str) -> None:
        tree = haplogrep_trees.tree_location(tree_id, library)
        for rel, meta in haplogrep_trees.MANIFEST["trees"][tree_id]["files"].items():
            _write_sized_placeholder(tree.path.parent / rel, meta["size"])

    install("mitotree-rcrs")
    assert _needs(capsys, library, *command) == []

    # A multi-tree run still needs the trees not yet installed.
    multi = _needs(
        capsys,
        library,
        "lineage",
        "mt",
        "--input",
        str(vcf),
        "--tree",
        "phylotree-fu-rcrs,mitotree-rcrs",
    )
    assert [m["id"] for m in multi] == ["haplogrep-trees"]


def test_2167_lineage_mt_closest_needs_verified_mitoleaf_table(
    tmp_path, library, capsys, monkeypatch
):
    import hashlib

    from wgsextract_cli.core import mitoleaf

    vcf = _vcf(tmp_path)
    tree = tmp_path / "tree.xml"
    tree.write_text("<tree/>\n", encoding="utf-8")
    command = ["lineage", "mt", "--input", str(vcf), "--tree-file", str(tree)]
    assert _needs(capsys, library, *command) == []
    missing = _needs(capsys, library, *command, "--closest")
    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "mitoleaf")]
    assert missing[0]["installArguments"] == ["data", "get", "mitoleaf"]
    explicit = [*command, "--closest", "3", "--ref", str(library)]
    assert _needs(capsys, library, *explicit)[0]["installArguments"] == [
        "data",
        "get",
        "mitoleaf",
        "--ref",
        str(library),
    ]
    assert _needs(capsys, library, *explicit, "--download") == []

    # Tiny published-byte stand-in: exercise real size and digest verification.
    content = b"table fixture"
    monkeypatch.setattr(mitoleaf, "SIZE", len(content))
    monkeypatch.setattr(mitoleaf, "SHA256", hashlib.sha256(content).hexdigest())
    table = mitoleaf.table_path(library)
    table.parent.mkdir(parents=True)
    table.write_bytes(b"wrong fixture")
    assert [m["id"] for m in _needs(capsys, library, *explicit)] == ["mitoleaf"]
    table.write_bytes(content)
    assert _needs(capsys, library, *explicit) == []


def test_ref_status_reports_all_tree_installs(tmp_path, library):
    from wgsextract_cli.commands.ref.library_status import (
        _haplogrep_status,
        _yleaf_status,
    )
    from wgsextract_cli.core import haplogrep_trees
    from wgsextract_cli.ydna.yleaf_native import trees

    assert "yfull_v10" not in trees.TREE_IDS
    assert _yleaf_status(str(library))["installed"] is False
    assert _haplogrep_status(str(library))["installed"] is False

    for tree_id in trees.TREE_IDS:
        for build in trees.BUILDS:
            for asset in trees.tree_download_assets(tree_id, build, library):
                for rel, meta in asset.files.items():
                    path = asset.extract_root / rel
                    if not path.exists():
                        _write_sized_placeholder(path, meta["size"])
    yleaf = _yleaf_status(str(library))
    assert yleaf["installed"] is True
    assert yleaf["installedTrees"] == list(trees.TREE_IDS)

    for tree_id in haplogrep_trees.TREE_IDS:
        tree = haplogrep_trees.tree_location(tree_id, library)
        for rel, meta in haplogrep_trees.MANIFEST["trees"][tree_id]["files"].items():
            _write_sized_placeholder(tree.path.parent / rel, meta["size"])
    assert _haplogrep_status(str(library))["installed"] is True


def test_2181_tools_list_with_cram_input_reports_no_missing_reference(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)
    assert _needs(capsys, library, "tools", "list", "--input", cram) == []


def test_2787_tools_needs_check_exits_3_only_when_missing(tmp_path, library):
    from wgsextract_cli import api
    from wgsextract_cli.api import ToolsNeedsParams

    raw = tmp_path / "chip.txt"
    raw.write_text("# rsid\tchromosome\tposition\tgenotype\n", encoding="utf-8")
    command = ("ancestry", "admixture", "--input", str(raw), "--ref", str(library))

    report = api.tools.needs(ToolsNeedsParams(command_line=command), check=False)
    assert report.exit_code == 0
    assert report.details["missing"]

    checked = api.tools.needs(
        ToolsNeedsParams(check=True, command_line=command), check=False
    )
    assert checked.exit_code == 3
    assert checked.error is not None
    assert checked.error.kind == "missing_dependency"

    ok = api.tools.needs(
        ToolsNeedsParams(check=True, command_line=(*command, "--download")),
        check=False,
    )
    assert ok.exit_code == 0
    assert ok.details["missing"] == []


def test_2787_missing_reference_error_names_genome_and_exits_3(tmp_path):
    from wgsextract_cli.core.ref_library.needs import missing_reference_error
    from wgsextract_cli.core.results import CommandResult, fail_from_exception
    from wgsextract_cli.server.job_failure import advice_for

    bam = _hs37d5_bam(tmp_path)
    err = missing_reference_error("variant calling", input_path=bam)
    assert err.code == "reference_missing"
    assert "wgsextract ref get" in str(err)

    result = CommandResult("call small")
    fail_from_exception(result, err)
    assert result.exit_code == 3
    assert result.error is not None
    assert result.error.kind == "missing_dependency"
    assert result.error.code == "reference_missing"
    assert advice_for("failed", result.to_dict()["error"], 3, "call/small") == {
        "reason": "reference_missing"
    }
    assert advice_for(
        "failed",
        {"kind": "missing_dependency", "code": "public_data_missing", "message": ""},
        3,
        "ancestry/admixture",
    ) == {"reason": "public_data"}

    unknown = missing_reference_error("microarray generation")
    assert unknown.code == "reference_missing"
    assert "wgsextract ref list" in str(unknown)
    assert "wgsextract ref get <CODE>" in str(unknown)


def test_needs_keeps_report_on_unreadable_annotation_header(tmp_path, library, capsys):
    source = tmp_path / "broken.vcf.gz"
    source.write_bytes(b"unreadable")
    assert isinstance(
        _needs(capsys, library, "annotate", "clinvar", "--vcf-input", str(source)), list
    )


def test_tools_keep_other_items_when_cram_dictionary_probe_fails(
    tmp_path, library, capsys, monkeypatch
):
    from argparse import Namespace

    from wgsextract_cli.core import utils
    from wgsextract_cli.core.readiness.data import data_items
    from wgsextract_cli.core.ref_library.assets import reference_dict_path

    cram = _cram(tmp_path, HS37D5_LIKE)
    ref = _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)
    Path(reference_dict_path(ref)).unlink()
    run = utils.run_command

    def fail_dict(cmd, **kwargs):
        if cmd[1] == "dict":
            raise utils.ToolExecutionError(1, cmd, stderr="dictionary unavailable")
        return run(cmd, **kwargs)

    monkeypatch.setattr(utils, "run_command", fail_dict)
    items = data_items("inspect", Namespace(input=cram, ref=str(library)), [])
    assert any(
        i.kind == "reference"
        and i.status == "unverified"
        and "dictionary unavailable" in i.detail
        for i in items
    )
    assert not _needs(capsys, library, "inspect", "--input", cram)
