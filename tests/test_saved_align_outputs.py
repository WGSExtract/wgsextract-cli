"""Saved CLI alignment naming must preserve runs without changing read selection."""

import json
import random
from pathlib import Path

import pytest
import tomli_w

from tests.cli_helpers import parse_wgsextract, run_cli
from tests.htslib_helpers import needs_tools, write_fasta
from tests.test_saved_trim_galore_outputs import saved_reads
from wgsextract_cli.core.utils import run_command


def align_saved(settings, name, ref, out, species):
    args = [
        "--config",
        str(settings),
        "reads",
        "align",
        "--genome",
        name,
        "--species",
        species,
        "--ref",
        str(ref),
        "--threads",
        "1",
        "--outdir",
        str(out),
        "--json",
    ]
    if species == "human":
        args += [
            "--aligner",
            "minimap2",
            "--platform",
            "illumina",
            "--native-aligners",
            "off",
        ]
        code, stdout, stderr = run_cli([*args, "--dry-run"])
        assert code == 0, (stdout, stderr)
        planned = Path(json.loads(stdout)["details"]["outputs"][0])
    code, stdout, stderr = run_cli(args)
    assert code == 0, (stdout, stderr)
    result = json.loads(stdout)
    outputs = {Path(item["path"]) for item in result["outputs"]}
    outputs.add(Path(result["manifest"]))
    if species == "human":
        assert planned in outputs
    return result, outputs


@needs_tools("minimap2", "samtools", "bwa", "bcftools")
@pytest.mark.parametrize("species", ["human", "dog", "cat"])
@pytest.mark.parametrize(
    "reverse,extension,chunk", [(False, ".fq", ""), (True, ".fastq.gz", "_001")]
)
def test_saved_align_preserves_first_run_after_second_publication(
    tmp_path, species, reverse, extension, chunk
):
    root = tmp_path / "library"
    delivery = tmp_path / "delivery"
    delivery.mkdir()
    sequence = "".join(random.Random(3233).choices("ACGT", k=2000))
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": sequence})
    selections = [
        saved_reads(
            root,
            delivery,
            name,
            f"run.{run}.sample_1{chunk}_val_1{extension}",
            f"run.{run}.sample_2{chunk}_val_2{extension}",
            seed=3233,
            pairs=pairs,
            reverse=reverse,
        )
        for name, run, pairs in (("RunA", "R1", 15), ("RunB", "R2", 12))
    ]
    settings = tmp_path / "config.toml"
    settings.write_text(
        tomli_w.dumps(
            {
                "mygenomes_library": str(root),
                "state_directory": str(tmp_path / "state"),
            }
        ),
        encoding="utf-8",
    )
    originals = {path: path.read_bytes() for pair in selections for path in pair}
    originals.update(
        {path: path.read_bytes() for path in root.glob("*/genome-config.toml")}
    )
    out = tmp_path / "out"
    out.mkdir()
    legacy = (
        out
        / f"run.sample_{2 if reverse else 1}{chunk}_val_{2 if reverse else 1}{'_aligned' if species == 'human' else '_' + species}.bam"
    )
    legacy.write_bytes(b"existing output must stay unchanged")
    originals[legacy] = legacy.read_bytes()
    first_result, first = align_saved(settings, "RunA", ref, out, species)
    before_second = {
        path: path.read_bytes() for path in out.rglob("*") if path.is_file()
    }
    second_result, second = align_saved(settings, "RunB", ref, out, species)
    for path, content in before_second.items():
        assert path.read_bytes() == content, f"RunB replaced RunA output: {path}"
    assert first.isdisjoint(second)
    for run, result, outputs, selected, pairs in (
        ("R1", first_result, first, selections[0], 15),
        ("R2", second_result, second, selections[1], 12),
    ):
        inputs = {item["role"]: Path(item["path"]) for item in result["inputs"]}
        assert inputs["fastq_r1"] == selected[0]
        assert inputs["fastq_r2"] == selected[1]
        suffix = "aligned" if species == "human" else species
        bam = out / f"run.{run}.sample{chunk}_val_1_{suffix}.bam"
        assert bam in outputs
        assert (
            int(
                run_command(
                    ["samtools", "view", "-c", "-F", "2304", str(bam)],
                    capture_output=True,
                ).stdout
            )
            == pairs * 2
        )
        header = run_command(
            ["samtools", "view", "-H", str(bam)], capture_output=True
        ).stdout
        groups = [line for line in header.splitlines() if line.startswith("@RG\t")]
        assert len(groups) == 1
        # Naming correction must not change the shipped sample/read-group name.
        assert (
            f"ID:run.sample_{2 if reverse else 1}{chunk}_val_{2 if reverse else 1}"
            in groups[0].split("\t")
        )
        assert f"SM:run.sample_{2 if reverse else 1}{chunk}_val" in groups[0].split(
            "\t"
        )
        if species != "human":
            assert out / f"run.{run}.sample{chunk}_val_1_{species}.vcf.gz" in outputs
    for path, content in originals.items():
        assert path.read_bytes() == content


@pytest.mark.parametrize("typed", ["neither", "both", "r1", "r2", "input"])
def test_saved_align_naming_requires_genome_without_read_overrides(typed):
    flags = []
    for field in ("r1", "r2", "input"):
        if typed == field or (typed == "both" and field != "input"):
            flags += [f"--{field}", f"sample.{field}"]
    args, _ = parse_wgsextract("reads", "align", "--genome", "Sample", *flags)
    assert args._saved_read_pair == (typed == "neither")
    args, _ = parse_wgsextract("reads", "align", *flags)
    assert not args._saved_read_pair
