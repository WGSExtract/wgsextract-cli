"""`wgsextract ref needs -- COMMAND`: the reference data a command line needs
and the library lacks, so the desktop app can offer to install it before the
run (a CRAM whose hs37d5 wasn't installed ran `info` and reported "Could not
compute" for every read-based field)."""

import json
from pathlib import Path

import pytest

from tests.htslib_helpers import sam_to_bam
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.main import main

pytestmark = pytest.mark.skipif(
    not get_tool_path("samtools"), reason="samtools not available"
)

# 86 sequences with hs37d5's chr1 length: the catalog's hs37d5 by contig count.
HS37D5_LIKE = [("1", 249250621)] + [(f"c{i}", 1000 + i) for i in range(85)]
READ = "r1\t0\tc0\t1\t60\t4M\t*\t0\t0\tACGT\tIIII"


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
    import subprocess

    work = tmp_path / "writer"
    work.mkdir()
    ref = work / "ref.fa"
    ref.write_text(
        "".join(f">{n}\n{'A' * min(ln, 50)}\n" for n, ln in contigs), encoding="utf-8"
    )
    samtools = get_tool_path("samtools")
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


def _needs(capsys, library: Path, *command: str) -> list[dict]:
    config = library.parent / "config.toml"
    config.write_text(
        f"reference_library = {json.dumps(str(library))}\n", encoding="utf-8"
    )
    capsys.readouterr()
    main(["--config", str(config), "--json", "ref", "needs", "--", *command])
    return json.loads(capsys.readouterr().out)["details"]["missing"]


def test_info_on_a_cram_whose_reference_is_missing_names_its_install(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)

    missing = _needs(capsys, library, "info", "--input", cram)

    assert [(m["kind"], m["name"]) for m in missing] == [("genome", "hs37d5")]
    assert missing[0]["installArguments"] == ["ref", "library", "--install", "hs37d5"]


def test_the_installed_reference_satisfies_a_cram(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)

    assert _needs(capsys, library, "info", "--input", cram) == []


def test_same_names_and_lengths_with_other_sequences_cannot_decode_a_cram(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, m5="f" * 32)

    assert [m["id"] for m in _needs(capsys, library, "info", "--input", cram)] == [
        "hs37d5"
    ]


def test_a_bam_needs_a_reference_holding_its_contigs(tmp_path, library, capsys):
    bam = sam_to_bam(_header(HS37D5_LIKE) + [READ], tmp_path / "sample.bam")
    # Same build, other contig names: bcftools can't call this BAM against it.
    _install_fasta(library, "hg19.fa.gz", [("chr1", 249250621), ("chrM", 16571)])

    calls = _needs(capsys, library, "call", "small", "--input", bam)

    assert [m["id"] for m in calls] == ["hs37d5"]


def test_mt_haplogroup_on_a_bam_needs_the_reference(tmp_path, library, capsys):
    bam = sam_to_bam(_header(HS37D5_LIKE) + [READ], tmp_path / "sample.bam")

    missing = _needs(capsys, library, "lineage", "mt", "--input", bam)

    assert [m["id"] for m in missing] == ["hs37d5"]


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

    missing = _needs(capsys, library, "info", "--input", cram, "--ref", str(new))

    assert missing[0]["installArguments"] == [
        "ref",
        "library",
        "--install",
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
        capsys, library, "info", "--config", str(other_config), "--input", cram
    )

    assert missing[0]["installArguments"] == [
        "--config",
        str(other_config.resolve()),
        "ref",
        "library",
        "--install",
        "hs37d5",
    ]
    # The outer settings are back once the check is done.
    assert _needs(capsys, library, "info", "--input", cram) == []


def test_another_genome_of_the_same_build_cannot_decode_a_cram(
    tmp_path, library, capsys
):
    cram = _cram(tmp_path, HS37D5_LIKE)
    _install_fasta(library, "hg19.fa.gz", [("chr1", 249250621), ("chrM", 16571)])

    missing = _needs(capsys, library, "info", "--input", cram)

    assert [m["id"] for m in missing] == ["hs37d5"]


def test_a_bam_needs_no_reference_to_read_but_one_to_call_variants(
    tmp_path, library, capsys
):
    bam = sam_to_bam(_header(HS37D5_LIKE) + [READ], tmp_path / "sample.bam")

    assert _needs(capsys, library, "info", "--input", bam) == []
    calls = _needs(capsys, library, "call", "small", "--input", bam)
    assert [m["id"] for m in calls] == ["hs37d5"]
    # The GUI's Default calling button runs call all (PR 1060 review).
    calls = _needs(capsys, library, "call", "all", "--input", bam)
    assert [m["id"] for m in calls] == ["hs37d5"]


def test_an_explicit_fasta_is_trusted(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)
    fasta = tmp_path / "mine.fa"
    fasta.write_text(">1\nA\n", encoding="utf-8")

    assert _needs(capsys, library, "info", "--input", cram, "--ref", str(fasta)) == []


def test_a_header_only_command_needs_nothing(tmp_path, library, capsys):
    cram = _cram(tmp_path, HS37D5_LIKE)

    assert _needs(capsys, library, "bam", "identify", "--input", cram) == []


def test_a_command_line_that_does_not_parse_needs_nothing(library, capsys):
    assert _needs(capsys, library, "info", "--no-such-option") == []


def test_missing_annotation_data_names_its_download(tmp_path, library, capsys):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )

    missing = _needs(capsys, library, "annotate", "clinvar", "--vcf-input", str(vcf))

    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "clinvar")]
    assert missing[0]["installArguments"][:2] == ["ref", "clinvar"]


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
    assert "--download" in missing[0]["installArguments"]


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
    main(["--config", str(config), "ref", "needs", "--", "info", "--input", "x.bam"])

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
            "ref",
            "needs",
            "--report-json",
            "--",
            "info",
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
    missing = _needs(capsys, library, "info", "gene", "--gene", "BRCA1")
    assert [(m["kind"], m["id"]) for m in missing] == [("annotation", "gene-map")]
    assert missing[0]["installArguments"] == ["ref", "gene-map"]

    # T2T has no refGene transcript models, so gene-map is not required.
    assert (
        _needs(capsys, library, "info", "gene", "--gene", "BRCA1", "--build", "t2t")
        == []
    )

    # Unannotated VCF does not trigger VCF-annotation prerequisites (only gene-map).
    vcf = _vcf(tmp_path)
    vcf_missing = _needs(
        capsys, library, "info", "gene", "--gene", "BRCA1", "--vcf-input", vcf
    )
    assert [m["id"] for m in vcf_missing] == ["gene-map"]

    # Once hg38 transcript models exist, info gene with the VCF needs nothing.
    _install_transcripts(library, "hg38")
    assert (
        _needs(capsys, library, "info", "gene", "--gene", "BRCA1", "--vcf-input", vcf)
        == []
    )

    # A CRAM input needs both its reference genome and its build's gene map.
    cram = _cram(tmp_path, HS37D5_LIKE)
    cram_missing = _needs(
        capsys, library, "info", "gene", "--gene", "BRCA1", "--input", cram
    )
    assert [(m["kind"], m["id"]) for m in cram_missing] == [
        ("genome", "hs37d5"),
        ("annotation", "gene-map"),
    ]

    _install_fasta(library, "hs37d5.fa.gz", HS37D5_LIKE, like=cram)
    _install_transcripts(library, "hg19")
    assert (
        _needs(capsys, library, "info", "gene", "--gene", "BRCA1", "--input", cram)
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
    assert missing[0]["installArguments"][:3] == ["ref", "ancestry", "--install"]

    # With --download the command fetches the reference itself.
    assert _needs(capsys, library, *command, "--download") == []

    # Once installed, nothing is missing.
    from wgsextract_cli.core import ancestry_reference

    installed = library / ancestry_reference.FOLDER / ancestry_reference.NAME
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"")
    assert _needs(capsys, library, *command) == []
