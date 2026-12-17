from __future__ import annotations

import csv
import json
import subprocess
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest

from tests.cli_helpers import run_cli
from tests.real_smoke_data import (
    RealDataset,
    dataset_from_benchmark_cache,
    dataset_from_config,
    dataset_from_options,
)
from tests.smoke_utils import (
    check_tool,
    vep_cache_dir,
    verify_bam,
    verify_fastq,
    verify_vcf,
    yleaf_tables_cached,
)
from wgsextract_cli.core.alignment.metadata import get_vcf_build
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.microarray.templates import _resolve_templates_roots
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary
from wgsextract_cli.core.tool_commands import _tool_command_parts
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5, vcf_index_chromosomes


@pytest.fixture(scope="session")
def real_dataset(pytestconfig: pytest.Config) -> RealDataset:
    dataset = (
        dataset_from_options(pytestconfig)
        or dataset_from_config()
        or dataset_from_benchmark_cache()
    )
    if dataset is None:
        message = (
            "real smoke data not configured; pass --real-input/--real-vcf/--real-ref, "
            "enable real_genome_tests_enabled with real_genome_test_path in the [dev] "
            "table of the CLI config.toml, or run the real benchmark smoke first"
        )
        if pytestconfig.getoption("--ci-require-real-data"):
            pytest.fail(message)
        pytest.skip(message)
    return replace(
        dataset,
        region=pytestconfig.getoption("real_region"),
    )


def _run_ok(args: list[str]) -> tuple[str, str]:
    rc, stdout, stderr = run_cli(args)
    assert rc == 0, (
        f"CLI command failed:\nargs={args!r}\nstdout:\n{stdout}\nstderr:\n{stderr}"
    )
    return stdout, stderr


def _reference_fai(ref: Path) -> Path | None:
    fasta = _reference_fasta(ref)
    if fasta is None:
        return None
    fai = Path(f"{fasta}.fai")
    return fai if fai.exists() else None


def _reference_fasta(ref: Path) -> Path | None:
    if ref.is_file():
        return ref
    if not ref.is_dir():
        return None

    candidates: list[Path] = []
    for subdir in ("genomes", "ref", ""):
        root = ref / subdir if subdir else ref
        if root.is_dir():
            candidates.extend(root.glob("*.fa"))
            candidates.extend(root.glob("*.fa.gz"))
            candidates.extend(root.glob("*.fasta"))
            candidates.extend(root.glob("*.fasta.gz"))
    indexed = [
        candidate for candidate in candidates if Path(f"{candidate}.fai").exists()
    ]
    return sorted(indexed or candidates)[0] if candidates else None


def _reference_contigs(ref: Path) -> list[str]:
    fai = _reference_fai(ref)
    if not fai:
        return []
    contigs: list[str] = []
    with fai.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                contigs.append(line.split("\t", 1)[0])
    return contigs


def _reference_region(dataset: RealDataset, *preferred: str) -> str:
    if dataset.region:
        return dataset.region

    contigs = _reference_contigs(dataset.ref)
    if not contigs:
        pytest.skip(f"reference index missing for {dataset.ref}")

    for contig in preferred:
        if contig in contigs:
            return contig
    return contigs[0]


def _target_tab(dataset: RealDataset) -> Path:
    if dataset.target_tab and dataset.target_tab.exists():
        return dataset.target_tab

    for root in (dataset.vcf.parent, dataset.ref.parent, dataset.bam.parent):
        matches = sorted(root.glob("*.targets.tab.gz"))
        if matches:
            return matches[0]

    # What the CLI itself uses when --ref-vcf-tab is not given.
    input_path = str(dataset.cram or dataset.bam)
    library = ReferenceLibrary(
        str(dataset.ref), calculate_bam_md5(input_path, None), input_path=input_path
    )
    if library.ref_vcf_tab and Path(library.ref_vcf_tab).is_file():
        return Path(library.ref_vcf_tab)
    pytest.skip("microarray target tab not found; pass --real-targets")


def _microarray_template_roots(dataset: RealDataset) -> list[str]:
    ref_root = dataset.ref if dataset.ref.is_dir() else dataset.ref.parent
    return [str(ref_root), str(_target_tab(dataset).parent)]


def test_microarray_template_roots_search_reference_directory(tmp_path: Path) -> None:
    ref_dir = tmp_path / "reference"
    target_dir = tmp_path / "microarray"
    ref_dir.mkdir()
    target_dir.mkdir()
    target_tab = target_dir / "targets.tab.gz"
    target_tab.touch()

    dataset = RealDataset(
        bam=tmp_path / "sample.bam",
        vcf=tmp_path / "sample.vcf.gz",
        ref=ref_dir,
        target_tab=target_tab,
        fastq_r1=None,
        fastq_r2=None,
        cram=None,
    )

    assert _microarray_template_roots(dataset) == [str(ref_dir), str(target_dir)]


def _require_microarray_templates(dataset: RealDataset) -> None:
    if not _resolve_templates_roots(_microarray_template_roots(dataset)):
        pytest.skip("microarray raw_file_templates not available for real smoke data")


def _single_file(outdir: Path, pattern: str) -> Path:
    matches = sorted(outdir.glob(pattern))
    assert matches, f"missing output matching {pattern} in {outdir}"
    return matches[0]


def _assert_combined_kit_has_calls(path: Path) -> None:
    valid_calls = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.startswith("#"):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 4 and len(parts[3]) == 2 and set(parts[3]) <= set("ACGT"):
                valid_calls += 1
                break
    assert valid_calls > 0, f"no concrete genotype calls found in {path}"


def _samtools_count(bam: Path, region: str, ref: Path) -> int:
    if not check_tool("samtools"):
        pytest.skip("samtools missing")
    command = ["samtools", "view", "-c"]
    if bam.suffix == ".cram":
        fasta = _reference_fasta(ref)
        if fasta is None:
            pytest.skip(f"reference FASTA not resolvable for CRAM input: {bam}")
        command.extend(["-T", str(fasta)])
    command.extend([str(bam), region])
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        pytest.skip(f"samtools count timed out for {bam} {region}")
    except subprocess.CalledProcessError as exc:
        pytest.skip(
            f"samtools count failed for {bam} {region}: "
            f"{(exc.stderr or exc.stdout or '').strip()}"
        )
    return int(result.stdout.strip())


@cache
def _tool_unusable(tool: str, *args: str) -> bool:
    command = get_tool_path(tool)
    if command is None:
        return True
    try:
        result = subprocess.run(
            [*_tool_command_parts(command), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    return result.returncode != 0


def test_real_vcf_trio(real_dataset: RealDataset, tmp_path: Path) -> None:
    child = real_dataset.vcf
    # This fixture has one real genome. Exercise a whole-genome merge with
    # unassessed parents rather than treating the child as its own parents.
    header = run_command(
        ["bcftools", "view", "--no-version", "-h", child], capture_output=True
    ).stdout.splitlines()
    parents = []
    for role in ("mother", "father"):
        parent = tmp_path / f"{role}.vcf"
        columns = "\t".join([*header[-1].split("\t")[:9], role])
        parent.write_text("\n".join([*header[:-1], columns, ""]), encoding="utf-8")
        parents.append(parent)

    _run_ok(
        [
            "vcf",
            "trio",
            "--proband",
            str(child),
            "--mother",
            str(parents[0]),
            "--father",
            str(parents[1]),
            "--outdir",
            str(tmp_path),
        ]
    )

    assert verify_vcf(str(tmp_path / "trio_denovo.vcf.gz"), allow_empty=True)


def test_real_vcf_microarray(real_dataset: RealDataset, tmp_path: Path) -> None:
    _require_microarray_templates(real_dataset)

    _run_ok(
        [
            "microarray",
            "make",
            "--download",
            "--input",
            str(real_dataset.vcf),
            "--ref",
            str(real_dataset.ref),
            "--ref-vcf-tab",
            str(_target_tab(real_dataset)),
            "--outdir",
            str(tmp_path),
            "--formats",
            "23andme_v5,ancestry_v2",
        ]
    )

    combined_kit = _single_file(tmp_path, "*_CombinedKit.txt")
    _assert_combined_kit_has_calls(combined_kit)
    assert _single_file(tmp_path, "*_23andMe_V5.zip").exists()
    assert _single_file(tmp_path, "*_Ancestry_V2ab.zip").exists()


def test_real_bam_microarray(real_dataset: RealDataset, tmp_path: Path) -> None:
    _require_microarray_templates(real_dataset)

    _run_ok(
        [
            "microarray",
            "make",
            "--download",
            "--input",
            str(real_dataset.cram or real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--ref-vcf-tab",
            str(_target_tab(real_dataset)),
            "--outdir",
            str(tmp_path),
            "--parallel",
            "--formats",
            "23andme_v5,ancestry_v2",
        ]
    )

    combined_kit = _single_file(tmp_path, "*_CombinedKit.txt")
    _assert_combined_kit_has_calls(combined_kit)


@pytest.mark.skipif(not check_tool("bwa"), reason="bwa missing")
def test_real_fastq_alignment(real_dataset: RealDataset, tmp_path: Path) -> None:
    if not real_dataset.fastq_r1 or not real_dataset.fastq_r2:
        pytest.skip("real FASTQ pair not configured")

    assert verify_fastq(str(real_dataset.fastq_r1))
    assert verify_fastq(str(real_dataset.fastq_r2))

    # FASTQs don't name their genome: align to the one the reads came from.
    source = str(real_dataset.cram or real_dataset.bam)
    ref = ReferenceLibrary(
        str(real_dataset.ref), calculate_bam_md5(source, None), input_path=source
    ).fasta
    assert ref, f"no FASTA in {real_dataset.ref} matches {source}"

    _run_ok(
        [
            "reads",
            "align",
            "--r1",
            str(real_dataset.fastq_r1),
            "--r2",
            str(real_dataset.fastq_r2),
            "--ref",
            ref,
            "--outdir",
            str(tmp_path),
            "--sample",
            "SmokeSample",
        ]
    )

    aligned = _single_file(tmp_path, "*.bam")
    assert verify_bam(str(aligned))
    # Reads extracted from the source genome must map back to it.
    idxstats = subprocess.run(
        ["samtools", "idxstats", str(aligned)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    rows = [line.split("\t") for line in idxstats.splitlines()]
    mapped = sum(int(row[2]) for row in rows)
    unmapped = sum(int(row[3]) for row in rows)
    assert mapped / (mapped + unmapped) > 0.95, (mapped, unmapped)


@pytest.mark.skipif(not check_tool("freebayes"), reason="freebayes missing")
def test_real_variant_calling(real_dataset: RealDataset, tmp_path: Path) -> None:
    region = _reference_region(real_dataset, "20", "chr20", "MT", "chrM")

    _run_ok(
        [
            "call",
            "small",
            "--caller",
            "freebayes",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path / "freebayes"),
            "--region",
            region,
        ]
    )
    assert verify_vcf(
        str(
            tmp_path
            / "freebayes"
            / f"{real_dataset.bam.stem}_snp.indel.freebayes.vcf.gz"
        ),
        allow_empty=True,
    )

    if check_tool("gatk"):
        _run_ok(
            [
                "call",
                "small",
                "--caller",
                "gatk",
                "--input",
                str(real_dataset.bam),
                "--ref",
                str(real_dataset.ref),
                "--outdir",
                str(tmp_path / "gatk"),
                "--region",
                region,
            ]
        )
        assert verify_vcf(
            str(tmp_path / "gatk" / f"{real_dataset.bam.stem}_snp.indel.gatk.vcf.gz"),
            allow_empty=True,
        )

    if check_tool("deepvariant"):
        _run_ok(
            [
                "call",
                "small",
                "--caller",
                "deepvariant",
                "--input",
                str(real_dataset.bam),
                "--ref",
                str(real_dataset.ref),
                "--outdir",
                str(tmp_path / "deepvariant"),
                "--region",
                region,
            ]
        )
        assert verify_vcf(
            str(
                tmp_path
                / "deepvariant"
                / f"{real_dataset.bam.stem}_snp.indel.deepvariant.vcf.gz"
            ),
            allow_empty=True,
        )


def _delly_region(real_dataset: RealDataset) -> str:
    region = _reference_region(real_dataset, "20", "chr20", "Y", "chrY")
    if _samtools_count(real_dataset.bam, region, real_dataset.ref) < 1000:
        pytest.skip(f"not enough reads in {region} for Delly library estimation")
    return region


@pytest.mark.skipif(_tool_unusable("delly", "--version"), reason="delly unavailable")
def test_real_structural_variant_calling(
    real_dataset: RealDataset, tmp_path: Path
) -> None:
    region = _delly_region(real_dataset)
    _run_ok(
        [
            "call",
            "sv",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path / "sv"),
            "--region",
            region,
        ]
    )
    assert verify_vcf(
        str(tmp_path / "sv" / f"{real_dataset.bam.stem}_sv.vcf.gz"), allow_empty=True
    )


@pytest.mark.skipif(_tool_unusable("delly", "--version"), reason="delly unavailable")
def test_real_cnv_calling(real_dataset: RealDataset, tmp_path: Path) -> None:
    region = _delly_region(real_dataset)

    _run_ok(
        [
            "call",
            "cnv",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path / "cnv"),
            "--region",
            region,
        ]
    )
    assert verify_vcf(
        str(tmp_path / "cnv" / f"{real_dataset.bam.stem}_cnv.vcf.gz"), allow_empty=True
    )


def test_real_mito_ydna_bam_extract(real_dataset: RealDataset, tmp_path: Path) -> None:
    contigs = set(_reference_contigs(real_dataset.ref))
    if contigs and not contigs.intersection({"MT", "chrM", "M"}):
        pytest.skip("reference has no mitochondrial contig")
    if contigs and not contigs.intersection({"Y", "chrY"}):
        pytest.skip("reference has no Y contig")

    _run_ok(
        [
            "reads",
            "extract",
            "--region",
            "mt",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path / "mt"),
        ]
    )
    assert verify_bam(str(_single_file(tmp_path / "mt", "*_mtDNA.bam")))

    _run_ok(
        [
            "reads",
            "extract",
            "--region",
            "y",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path / "y"),
        ]
    )
    assert verify_bam(str(_single_file(tmp_path / "y", "*_Y.bam")), allow_empty=True)


@pytest.mark.skipif(not check_tool("haplogrep3"), reason="haplogrep3 missing")
def test_real_mt_lineage(real_dataset: RealDataset, tmp_path: Path) -> None:
    _run_ok(
        [
            "lineage",
            "mt",
            "--download",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path),
        ]
    )
    assert (tmp_path / "haplogrep_results.txt").exists()


def test_real_y_lineage(real_dataset: RealDataset, tmp_path: Path) -> None:
    build = (
        canonical_build(
            get_vcf_build(str(real_dataset.vcf))
            or ReferenceLibrary(real_dataset.ref, input_path=real_dataset.vcf).build
        )
        or "hg38"
    )
    if not yleaf_tables_cached(build):
        pytest.skip("Native Yleaf reference tables are not cached")
    rc, stdout, stderr = run_cli(
        [
            "lineage",
            "y",
            "--download",
            "--input",
            str(real_dataset.vcf),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path),
        ]
    )
    manifest_path = real_dataset.ref.parent / "manifest.json"
    rebased_y = False
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        rebased_y = manifest.get("regions", {}).get("Y", {}).get("start", 1) > 1
    with (tmp_path / "yleaf" / "hg_prediction.hg").open(encoding="utf-8") as prediction:
        calls = [
            row["Hg"]
            for row in csv.DictReader(prediction, delimiter="\t")
            if row["Hg"] not in ("", "NA")
        ]
    if rebased_y:
        # The mini genome rebases chrY; its positions cannot match hg19 markers.
        assert rc == 1, (stdout, stderr)
        assert "could not predict a Y haplogroup" in stderr
        assert not calls
    else:
        assert rc == 0, (stdout, stderr)
        assert calls


@pytest.mark.skipif(not check_tool("vep"), reason="vep missing")
def test_real_vep(real_dataset: RealDataset, tmp_path: Path) -> None:
    vep_cache = vep_cache_dir(real_dataset.ref)
    if not (vep_cache / "homo_sapiens").exists():
        pytest.skip(f"VEP cache missing at {vep_cache / 'homo_sapiens'}")

    _run_ok(
        [
            "annotate",
            "vep",
            "--input",
            str(real_dataset.vcf),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path),
            "--vep-cache",
            str(vep_cache),
            "--vep-assembly",
            "GRCh38",
        ]
    )
    assert verify_vcf(str(_single_file(tmp_path, "*vep*.vcf.gz")), allow_empty=True)


def test_real_reference_library_robustness(
    real_dataset: RealDataset, tmp_path: Path
) -> None:
    if not real_dataset.ref.is_dir():
        pytest.skip("standard reference robustness checks require a reference library")

    stdout, stderr = _run_ok(["ref", "list", "--ref", str(real_dataset.ref)])
    assert any(
        build in stdout + stderr for build in ("hg19", "hg38", "GRCh37", "GRCh38")
    )

    stdout, stderr = _run_ok(
        [
            "inspect",
            "--input",
            str(real_dataset.bam),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path),
        ]
    )
    assert any(
        build in stdout + stderr for build in ("hg19", "hg38", "GRCh37", "GRCh38")
    )


def test_real_pharmcat(real_dataset: RealDataset, tmp_path: Path) -> None:
    if not (real_dataset.ref / "pharmcat" / "pharmcat_pipeline").is_file():
        pytest.skip("PharmCAT not extracted into <library>/pharmcat")

    _run_ok(
        [
            "health",
            "pgx",
            "--download",
            "--input",
            str(real_dataset.vcf),
            "--ref",
            str(real_dataset.ref),
            "--outdir",
            str(tmp_path),
        ]
    )

    stem = real_dataset.vcf.name.split(".")[0]
    assert (tmp_path / f"{stem}.report.html").stat().st_size > 0
    reports = json.loads(
        (tmp_path / f"{stem}.phenotype.json").read_text(encoding="utf-8")
    )
    cyp2c19 = reports["geneReports"]["CYP2C19"]["recommendationDiplotypes"]
    # A genome's CYP2C19 is always callable from a VCF (unlike CYP2D6).
    assert cyp2c19 and cyp2c19[0]["allele1"]["name"] != "Unknown"


def _first_record_with(vcf: Path, tag: str) -> str:
    """The first record carrying INFO/tag, reading only as far as it."""
    with subprocess.Popen(
        ["bcftools", "view", "-H", "-i", f'INFO/{tag}!="."', str(vcf)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    ) as proc:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        proc.kill()
    return line


def test_real_clinical_annotation_stack(
    real_dataset: RealDataset, tmp_path: Path
) -> None:
    if not real_dataset.ref.is_dir():
        pytest.skip("clinical annotation stack requires a reference library")

    resource_patterns = [
        "clinvar_*.vcf.gz",
        "gnomad_*",
        "revel_*.tsv.gz",
        "alphamissense_*",
        "pharmgkb_*",
    ]
    resource_roots = [real_dataset.ref / d for d in ("downloads", "ref")]
    missing = [
        pattern
        for pattern in resource_patterns
        if not any(next(root.glob(pattern), None) for root in resource_roots)
    ]
    if missing:
        pytest.skip(
            f"clinical annotation resources missing in {resource_roots[0]}: "
            f"{', '.join(missing)}"
        )

    # (command, output, the INFO tag it adds); each step reads the last one.
    steps = [
        ("clinvar", "clinvar_annotated.vcf.gz", "CLNSIG"),
        ("gnomad", "gnomad_annotated.vcf.gz", "GNOMAD_AF"),
        ("revel", "revel_annotated.vcf.gz", "REVEL"),
        ("alphamissense", "alphamissense_annotated.vcf.gz", "am_pathogenicity"),
        ("pharmgkb", "pharmgkb_annotated.vcf.gz", "PHARMGKB"),
    ]

    input_vcf = real_dataset.vcf
    contigs = set(vcf_index_chromosomes(str(input_vcf)))
    for command, output_name, tag in steps:
        _run_ok(
            [
                "vcf",
                command,
                "--input",
                str(input_vcf),
                "--ref",
                str(real_dataset.ref),
                "--outdir",
                str(tmp_path),
            ]
        )
        output = tmp_path / output_name
        assert verify_vcf(str(output), allow_empty=True)
        # A genome's worth of variants must pick up some of each annotation,
        # keeping the input's contig names (chr1 vs 1) whatever the resource's.
        record = _first_record_with(output, tag)
        assert record, f"no {tag} in {output_name}"
        assert record.split("\t")[0] in contigs, (output_name, record[:40])
        input_vcf = output
