"""Numeric Trim Galore discovery and CLI naming for explicit and library pairs."""

import json
import random
from pathlib import Path

import pytest
import tomli_w

from tests.cli_helpers import parse_wgsextract, run_cli
from tests.htslib_helpers import needs_tools, write_fasta, write_read_pairs
from wgsextract_cli import api
from wgsextract_cli.core.read_inventory import observe_read
from wgsextract_cli.core.read_set import ReadChoice, ReadSetRequest, resolve_read_set


def reads(tmp_path):
    sequence = "".join(random.Random(3233).choices("ACGT", k=2000))
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": sequence})
    r1 = tmp_path / "run.R1.sample_1_val_1.fq"
    r2 = tmp_path / "run.R1.sample_2_val_2.fq"
    write_read_pairs(sequence, r1, r2, range(0, 1500, 100))
    return ref, r1, r2


@needs_tools("fastp")
@pytest.mark.parametrize("typed", ["both", "r1", "r2", "neither"])
def test_fastp_cli_provenance_survives_resolved_path_values(tmp_path, typed):
    _, r1, r2 = reads(tmp_path)
    out = tmp_path / "out"
    flags = []
    if typed in {"both", "r1"}:
        flags += ["--r1", str(r1)]
    if typed in {"both", "r2"}:
        flags += ["--r2", str(r2)]
    args, _ = parse_wgsextract(
        "qc", "fastp", *flags, "--threads", "1", "--outdir", str(out)
    )
    # Selection/default filling occurs after parsing. Identical values must not
    # turn absent flags into evidence that both mates were typed.
    args.r1, args.r2 = str(r1), str(r2)
    args.func(args)
    stem = "run.R1.sample_val_1" if typed == "both" else "run.sample_1_val_1"
    assert (out / f"{stem}_fp_1.fastq.gz").is_file()
    assert (out / f"{stem}_fp_2.fastq.gz").is_file()
    assert (
        json.loads((out / f"{stem}_fastp.json").read_text())["summary"][
            "before_filtering"
        ]["total_reads"]
        == 30
    )


@needs_tools("fastp")
def test_fastp_direct_api_retains_base_output_name(tmp_path):
    _, r1, r2 = reads(tmp_path)
    out = tmp_path / "api"
    result = api.qc.fastp(api.FastpParams(r1=r1, r2=r2, outdir=out, threads=1))
    assert result.exit_code == 0
    assert (out / "run.sample_1_val_1_fp_1.fastq.gz").is_file()


@needs_tools("fastp", "minimap2", "samtools")
@pytest.mark.parametrize("operation", ["fastp", "align"])
def test_inferred_genome_numeric_repeat_preserves_run_name(tmp_path, operation):
    root = tmp_path / "library"
    sample = root / "Sample"
    sample.mkdir(parents=True)
    ref, r1, r2 = reads(sample)
    settings = tmp_path / "config.toml"
    settings.write_text(
        tomli_w.dumps(
            {"mygenomes_library": str(root), "state_directory": str(tmp_path / "state")}
        ),
        encoding="utf-8",
    )
    out = tmp_path / "out"
    command = (
        ["qc", "fastp"]
        if operation == "fastp"
        else [
            "reads",
            "align",
            "--ref",
            str(ref),
            "--aligner",
            "minimap2",
            "--platform",
            "illumina",
            "--native-aligners",
            "off",
        ]
    )
    assert not (sample / "genome-config.toml").exists()
    code, stdout, stderr = run_cli(
        [
            "--config",
            str(settings),
            *command,
            "--genome",
            "Sample",
            "--threads",
            "1",
            "--outdir",
            str(out),
            "--json",
        ]
    )
    assert code == 0, (stdout, stderr)
    inputs = {item["role"]: Path(item["path"]) for item in json.loads(stdout)["inputs"]}
    assert (inputs["fastq_r1"], inputs["fastq_r2"]) == (r1, r2)
    suffixes = (
        ["fp_1.fastq.gz", "fp_2.fastq.gz"] if operation == "fastp" else ["aligned.bam"]
    )
    for suffix in suffixes:
        assert (out / f"run.R1.sample_val_1_{suffix}").is_file()


@needs_tools("fastp")
@pytest.mark.parametrize("typed", ["neither", "both", "r1", "r2"])
def test_saved_cli_pair_naming_ignores_unrelated_bad_catalogue(tmp_path, typed):
    _, r1, r2 = reads(tmp_path)
    root = tmp_path / "library"
    sample = root / "Sample"
    sample.mkdir(parents=True)
    config = {
        "fastq_r1": str(r1),
        "fastq_r2": str(r2),
        "entry": {"name": "Sample", "kind": "genome"},
    }
    (sample / "genome-config.toml").write_text(tomli_w.dumps(config))
    broken = root / "Broken"
    broken.mkdir()
    (broken / "genome-config.toml").write_text("[broken\n")
    out = tmp_path / "out"
    settings = tmp_path / "config.toml"
    settings.write_text(
        tomli_w.dumps(
            {"mygenomes_library": str(root), "state_directory": str(tmp_path / "state")}
        )
    )
    flags = []
    if typed in {"both", "r1"}:
        flags += ["--r1", str(r1)]
    if typed in {"both", "r2"}:
        flags += ["--r2", str(r2)]
    code, stdout, stderr = run_cli(
        [
            "--config",
            str(settings),
            "qc",
            "fastp",
            "--genome",
            "Sample",
            *flags,
            "--threads",
            "1",
            "--outdir",
            str(out),
            "--json",
        ]
    )
    if typed == "r2":
        assert code == 1, (stdout, stderr)
        assert "missing mate" in json.loads(stdout)["error"]["message"]
        assert not list(out.glob("*_fp_*.fastq.gz"))
        return
    assert code == 0, (stdout, stderr)
    stem = "run.R1.sample_1_val_1" if typed == "r1" else "run.R1.sample_val_1"
    assert (out / f"{stem}_fp_1.fastq.gz").is_file()
    assert (out / f"{stem}_fp_2.fastq.gz").is_file() == (typed != "r1")


@needs_tools("minimap2", "samtools")
@pytest.mark.parametrize("numeric", [True, False])
def test_alignment_cli_plan_and_output_agree_without_changing_headers(
    tmp_path, numeric
):
    from wgsextract_cli.commands.dev.benchmark.setup import _align_output_stem
    from wgsextract_cli.core.utils import run_command

    ref, r1, r2 = reads(tmp_path)
    if not numeric:
        r1 = r1.rename(tmp_path / "sample_R1.fq")
        r2 = r2.rename(tmp_path / "sample_R2.fq")
    out = tmp_path / "cli"
    args = [
        "reads",
        "align",
        "--r1",
        str(r1),
        "--r2",
        str(r2),
        "--ref",
        str(ref),
        "--aligner",
        "minimap2",
        "--platform",
        "illumina",
        "--native-aligners",
        "off",
        "--threads",
        "1",
        "--outdir",
        str(out),
        "--json",
    ]
    code, stdout, stderr = run_cli([*args, "--dry-run"])
    assert code == 0, (stdout, stderr)
    planned = json.loads(stdout)["details"]["outputs"][0]
    expected = "run.R1.sample_val_1" if numeric else "sample"
    assert _align_output_stem(r1, r2) == expected
    assert Path(planned) == out / f"{_align_output_stem(r1, r2)}_aligned.bam"
    code, stdout, stderr = run_cli(args)
    assert code == 0, (stdout, stderr)
    assert Path(planned).is_file()
    direct = api.reads.align(
        api.ReadsAlignParams(
            r1=r1,
            r2=r2,
            ref=ref,
            aligner="minimap2",
            platform="illumina",
            native_aligners="off",
            threads=1,
            outdir=tmp_path / "api",
        )
    )
    assert direct.exit_code == 0
    base_stem = "run.sample_1_val_1" if numeric else "sample"
    base = tmp_path / "api" / f"{base_stem}_aligned.bam"
    assert base.is_file()
    groups = []
    for path in (Path(planned), base):
        header = run_command(
            ["samtools", "view", "-H", str(path)], capture_output=True
        ).stdout
        groups.append(
            [line for line in header.splitlines() if line.startswith("@RG\t")]
        )
    assert groups[0] == groups[1]
    assert groups[0]


@pytest.mark.parametrize(
    "names,expected",
    [
        (["sample_1_val_1.fq", "sample_2_val_2.fq"], [(0, 1)]),
        (["patient_1_val_1.fq", "patient_1_val_2.fq"], [(0, 1)]),
        (
            [
                "patient_1_val_1.fq",
                "patient_1_val_2.fq",
                "patient_2_val_1.fq",
                "patient_2_val_2.fq",
            ],
            [(0, 1), (2, 3)],
        ),
        (["patient_1_val_1.fq", "patient_2_val_2.fq", "patient_1_val_2.fq"], [(0, 2)]),
    ],
)
def test_numeric_repeat_discovery_prefers_literal_pairs(tmp_path, names, expected):
    files = []
    for name in names:
        path = tmp_path / name
        path.write_text("reads")
        files.append(observe_read(path))
    result = resolve_read_set(ReadSetRequest(tuple(files)))
    choices = result.candidates or (result.selected,)
    assert [
        (files.index(c.r1), files.index(c.r2)) for c in choices if c.r1 and c.r2
    ] == expected


@pytest.mark.parametrize("source", ["saved", "explicit"])
def test_numeric_repeat_anchors_and_pair_warnings_are_unchanged(tmp_path, source):
    r1, r2 = tmp_path / "sample_1_val_1.fq", tmp_path / "sample_2_val_2.fq"
    r1.touch()
    r2.touch()
    files = (observe_read(r1), observe_read(r2))
    for choice, status in [
        (ReadChoice(files[0]), "single_end"),
        (ReadChoice(None, files[1]), "missing_mate"),
        (ReadChoice(*files), "complete_pair"),
    ]:
        result = resolve_read_set(ReadSetRequest(files, **{source: choice}))
        assert result.status == status
        assert result.selected == choice
        if status == "complete_pair":
            assert "names_unverified" in result.warnings


@pytest.mark.parametrize(
    "extension",
    [
        ".fastq",
        ".fq",
        ".fastq.gz",
        ".fq.gz",
        ".fastq.bgz",
        ".fastq.bgzf",
        ".fastq.bz2",
        ".fastq.ora",
        ".fq.bgz",
        ".fq.bgzf",
        ".fq.bz2",
    ],
)
@pytest.mark.parametrize("prefix", ["run.R1.", "run.R2.", ""])
@pytest.mark.parametrize("chunk", ["", "_001"])
@pytest.mark.parametrize("reverse", [False, True])
def test_explicit_numeric_output_contract(extension, prefix, chunk, reverse):
    from wgsextract_cli.commands.alignment.common import aligned_output_path
    from wgsextract_cli.commands.qc.commands import fastp_stem

    side = 2 if reverse else 1
    first = f"{prefix}sample_{side}{chunk}_val_{side}{extension}"
    second = f"{prefix}sample_{3 - side}{chunk}_val_{3 - side}{extension}"
    supported = extension in {".fastq", ".fq", ".fastq.gz", ".fq.gz"}
    legacy = (
        f"run.sample_{side}{chunk}_val_{side}"
        if prefix
        else f"sample_{side}{chunk}_val"
    )
    if not supported:
        legacy = (
            f"run.sample_{side}{chunk}_val_{side}"
            if prefix
            else f"sample_{side}{chunk}_val_{side}"
        ) + extension.rsplit(".", 1)[0]
    corrected = f"{prefix}sample{chunk}_val_1" if supported else legacy
    assert fastp_stem(first, second) == legacy
    assert fastp_stem(first, second, explicit_read_pair=True) == corrected
    assert fastp_stem(first, second, saved_read_pair=True) == (
        corrected if prefix else legacy
    )
    assert (
        Path(
            aligned_output_path("out", first, second, "BAM", explicit_read_pair=True)
        ).name
        == f"{corrected}_aligned.bam"
    )
    saved = corrected if prefix else legacy
    assert (
        Path(
            aligned_output_path("out", first, second, "BAM", saved_read_pair=True)
        ).name
        == f"{saved}_aligned.bam"
    )
    assert Path(aligned_output_path("out", first, second, "BAM")).name == (
        f"{legacy}_aligned.bam"
    )


@pytest.mark.parametrize(
    "case",
    json.loads(
        (Path(__file__).parent / "fixtures/read_set/output_names.json").read_text()
    ),
)
def test_cli_naming_flags_preserve_all_shipped_output_fixture_rows(case):
    from wgsextract_cli.commands.alignment.common import aligned_output_path
    from wgsextract_cli.commands.qc.commands import fastp_stem

    assert (
        Path(
            aligned_output_path(
                "out", case["r1"], case["r2"], "BAM", saved_read_pair=True
            )
        ).name
        == f"{case['pair_stem']}_aligned.bam"
    )

    assert (
        fastp_stem(case["r1"], case["r2"], explicit_read_pair=True) == case["pair_stem"]
    )
    assert fastp_stem(case["r1"], case["r2"], saved_read_pair=True) == case["pair_stem"]


@pytest.mark.parametrize(
    "first,second,stem",
    [
        ("patient_1_val_1", "patient_1_val_2", "patient_1_val"),
        ("run.R1.rep_1_val_1", "run.R1.rep_1_val_2", "run.R1.rep_1_val"),
        ("run.R2.rep_1_val_1", "run.R2.rep_1_val_2", "run.R2.rep_1_val"),
        ("run.R1.sample_1_val_2", "run.R1.sample_2_val_1", "run.sample_1_val_2"),
        ("run.R1_1_val_1", "run.R1_2_val_2", "run_1_val_1"),
    ],
)
def test_explicit_near_misses_retain_base_names(first, second, stem):
    from wgsextract_cli.commands.alignment.common import aligned_output_path
    from wgsextract_cli.commands.qc.commands import fastp_stem

    assert (
        Path(
            aligned_output_path(
                "out", first + ".fq.gz", second + ".fq.gz", "BAM", saved_read_pair=True
            )
        ).name
        == f"{stem}_aligned.bam"
    )

    assert (
        fastp_stem(first + ".fq.gz", second + ".fq.gz", explicit_read_pair=True) == stem
    )


@needs_tools("bwa", "samtools", "bcftools")
def test_pet_cli_explicit_output_and_api_base_output(tmp_path):
    ref, r1, r2 = reads(tmp_path)
    out = tmp_path / "cli"
    code, stdout, stderr = run_cli(
        [
            "reads",
            "align",
            "--species",
            "dog",
            "--r1",
            str(r1),
            "--r2",
            str(r2),
            "--ref",
            str(ref),
            "--threads",
            "1",
            "--outdir",
            str(out),
            "--json",
        ]
    )
    assert code == 0, (stdout, stderr)
    assert (out / "run.R1.sample_val_1_dog.bam").is_file()
    assert (out / "run.R1.sample_val_1_dog.vcf.gz").is_file()
    direct = api.reads.align(
        api.ReadsAlignParams(
            species="dog", r1=r1, r2=r2, ref=ref, threads=1, outdir=tmp_path / "api"
        )
    )
    assert direct.exit_code == 0
    assert (tmp_path / "api" / "run.sample_1_val_1_dog.bam").is_file()


def test_library_numeric_repeat_discovery_respects_subsequent_edits(tmp_path):
    from wgsextract_cli.core.mygenomes.catalog import CatalogFile, Entry
    from wgsextract_cli.core.mygenomes.plan import (
        add_files,
        remove_files,
        set_primary_defaults,
    )

    _, r1, r2 = reads(tmp_path)
    folder = tmp_path / "entry"
    folder.mkdir()
    item = Entry("entry", folder, "Entry")
    add_files(item, [CatalogFile(r1, "fastq", "lab"), CatalogFile(r2, "fastq", "lab")])
    assert item.primary == {"fastq_r1": r1, "fastq_r2": r2}
    set_primary_defaults(item, (r1,))
    assert item.primary == {"fastq_r1": r1}
    literal = tmp_path / "run.R1.sample_1_val_2.fq"
    literal.write_text("@r\nA\n+\nI\n")
    add_files(item, [CatalogFile(literal, "fastq", "lab")])
    assert item.primary == {"fastq_r1": r1, "fastq_r2": literal}
    remove_files(item, [literal])
    assert item.primary == {"fastq_r1": r1}
    assert literal.is_file()


@pytest.mark.parametrize("reverse", [False, True])
def test_import_plan_order_keeps_numeric_repeat_with_its_owner(tmp_path, reverse):
    from wgsextract_cli.core.mygenomes.catalog import entry
    from wgsextract_cli.core.mygenomes.plan import apply_plan

    _, r1, r2 = reads(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    literal = other / "run.R1.sample_1_val_2.fq"
    literal.write_text("@r\nA\n+\nI\n")
    proposed = [
        {"name": "A", "files": [{"path": str(r1)}, {"path": str(r2)}]},
        {"name": "B", "files": [{"path": str(literal)}]},
    ]
    root = tmp_path / "library"
    apply_plan(
        {
            "schema": "wgsextract.mygenomes-plan/1",
            "entries": proposed[::-1] if reverse else proposed,
        },
        root,
    )
    assert entry("A", root).primary == {"fastq_r1": r1, "fastq_r2": r2}
