"""PharmCAT reference evidence and manifest details."""

import json
import shutil
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.test_pharmcat import (
    REF_SEQS,
    SNPS,
    _base,
    _release,
    _vcf,
    _view,
)
from tests.test_pharmcat import (
    pharmcat_env as pharmcat_env,
)
from tests.test_pharmcat_resources import update_positions
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.cli.parser import build_parser, parse_args
from wgsextract_cli.core.config import get_config_path
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.reference_evidence import DEPTH_ONLY, ROLE, Provenance
from wgsextract_cli.core.results import CommandResult
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.main import main

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_POSITIONS_CACHE: dict[str | None, tuple[bytes, bytes]] = {}
_BAM_ALIGNMENT_CACHE: dict[tuple[str, str | None], tuple[bytes, bytes]] = {}


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_caller_fakes(monkeypatch)


@cache
def _cli_parser() -> tuple[Any, Any]:
    return build_parser(lazy=True)


def run_wgsextract(*argv: str) -> None:
    args, _ = parse_args(*_cli_parser(), list(argv))
    args.func(args)


@pytest.fixture
def inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    release = _release(tmp_path / "pharmcat")
    bgzip = get_tool_path("bgzip")
    cached_pos = _POSITIONS_CACHE.get(bgzip)
    if cached_pos is None:
        targets = [
            (p, _base(p))
            for p in (110, 125, 130, 135, 140, 145, 155, 160, 175, 185, 195, 199)
        ] + [(165, _base(165) + _base(166))]
        update_positions(
            release,
            "".join(
                f"chr1\t{pos}\t.\t{ref}\t{'A' if ref == 'T' else 'T'}\t.\t.\t.\n"
                for pos, ref in targets
            ),
        )
        _POSITIONS_CACHE[bgzip] = (
            (release / "pharmcat_positions.vcf").read_bytes(),
            (release / "pharmcat_positions.vcf.bgz").read_bytes(),
        )
    else:
        (release / "pharmcat_positions.vcf").write_bytes(cached_pos[0])
        (release / "pharmcat_positions.vcf.bgz").write_bytes(cached_pos[1])
    vcf = Path(
        _vcf(
            tmp_path / "sample.vcf.gz",
            f"{{c}}\t155\t.\t{_base(155)}\tT\t.\tPASS\t.\tGT\t./.\n"
            f"{{c}}\t190\t.\t{_base(190)}\tT\t.\tPASS\t.\tGT\t0/1\n",
        )
    )
    return release, vcf, write_fasta(tmp_path / "genome.fa", {"chr1": REF_SEQS["chr1"]})


def _alignment(
    path: Path,
    *,
    sample: str = "HG002",
    contig: str = "chr1",
    chr1_length: int = 400,
    reference: Path | None = None,
    extra_contigs: tuple[tuple[str, int], ...] = (),
) -> Path:
    sam = path.with_suffix(".sam")
    with sam.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(
            f"@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:{contig}\tLN:{chr1_length}\n"
        )
        for name, length in extra_contigs:
            stream.write(f"@SQ\tSN:{name}\tLN:{length}\n")
        if sample:
            stream.write(f"@RG\tID:one\tSM:{sample}\n")
        rg = "\tRG:Z:one" if sample else ""
        for pos, count, alt_count, mapq, quality in (
            (110, 12, 0, 60, "I"),
            (125, 4, 0, 60, "I"),
            (130, 12, 0, 255, "I"),
            (135, 12, 0, 60, "*"),
            (140, 12, 0, 60, "I"),
            (145, 12, 1, 60, "I"),
            (155, 12, 0, 60, "I"),
            (160, 12, 0, 60, "I"),
            (165, 12, 0, 60, "I"),
            (175, 12, 0, 60, "+"),
            (185, 12, 0, 10, "I"),
        ):
            for i in range(count):
                base = _base(pos) if i >= alt_count else "C"
                stream.write(
                    f"r{pos}_{i}\t0\t{contig}\t{pos}\t{mapq}\t1M\t*\t0\t0\t"
                    f"{base}\t{quality}{rg if pos != 140 else ''}\n"
                )
            if pos == 155:
                # The deletion's anchor is outside the definition at 160.
                seq = REF_SEQS["chr1"][156:159] + REF_SEQS["chr1"][162:164]
                for i in range(12):
                    stream.write(
                        f"del{i}\t0\t{contig}\t157\t60\t3M3D2M\t*\t0\t0\t"
                        f"{seq}\t{'I' * len(seq)}{rg}\n"
                    )
        # A supported insertion anchored at 199 must not become a reference call.
        start = 198
        bases = REF_SEQS["chr1"][start - 1 : start + 8]
        for i in range(12):
            seq = f"{bases[:2]}A{bases[2:]}" if i < 6 else bases
            cigar = "2M1I7M" if i < 6 else "9M"
            stream.write(
                f"indel{i}\t0\t{contig}\t{start}\t60\t{cigar}\t*\t0\t0\t"
                f"{seq}\t{'I' * len(seq)}{rg}\n"
            )
    if reference is None:
        sam_text = sam.read_text(encoding="utf-8")
        key = (sam_text, get_tool_path("samtools"))
        cached_bam = _BAM_ALIGNMENT_CACHE.get(key)
        if cached_bam is not None:
            path.write_bytes(cached_bam[0])
            Path(f"{path}.bai").write_bytes(cached_bam[1])
            return path
        run_command(["samtools", "view", "-b", "-o", str(path), str(sam)])
        run_command(["samtools", "index", str(path)])
        _BAM_ALIGNMENT_CACHE[key] = (
            path.read_bytes(),
            Path(f"{path}.bai").read_bytes(),
        )
        return path
    run_command(
        ["samtools", "view", "-C", "-T", str(reference), "-o", str(path), str(sam)]
    )
    run_command(["samtools", "index", str(path)])
    return path


@pytest.mark.parametrize("kind", ["bam", "cram", "cram-auto", "cram-library-fasta"])
def test_1477_alignment_only_fills_absent_and_covered_ref_only_sites(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None, kind: str
) -> None:
    release, vcf, ref = inputs
    library = tmp_path / "library"
    auto = kind in {"cram-auto", "cram-library-fasta"}
    extra = (("decoy", 10), ("DECOY", 20)) if auto else ()
    sequences = {"1": REF_SEQS["chr1"], **{n: "A" * k for n, k in extra}}
    cram_ref = write_fasta(ref, sequences) if kind != "bam" else None
    aln = _alignment(
        tmp_path / ("reads.cram" if cram_ref is not None else "reads.bam"),
        reference=cram_ref,
        contig="1" if cram_ref is not None else "chr1",
        extra_contigs=extra,
    )
    if auto:
        (library / "genomes").mkdir(parents=True)
        write_fasta(library / "genomes" / "decoy.fa", {"chr1": REF_SEQS["chr1"]})
        # A FASTA may list contigs in a different order than the CRAM header.
        original = write_fasta(
            tmp_path / "reordered.fa", dict(reversed(sequences.items()))
        )
        moved = (
            library / "genomes" if kind == "cram-auto" else tmp_path
        ) / "original.fa.bgz"
        with moved.open("wb") as stream:
            run_command(["bgzip", "-c", str(original)], stdout=stream)
        run_command(["samtools", "faidx", str(moved)])
        incomplete = moved.with_name("incomplete.fa.bgz")
        shutil.copyfile(moved, incomplete)
        shutil.copyfile(f"{moved}.fai", f"{incomplete}.fai")
        ref.unlink()
    else:
        moved = ref.with_name("moved.fa")
        if cram_ref is not None:
            # A decoder must use the supplied FASTA, not the CRAM's original UR.
            ref.rename(moved)
            Path(f"{ref}.fai").rename(Path(f"{moved}.fai"))
    out = tmp_path / "out"
    argv = ["health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir",
            str(release), "--alignment", str(aln), "--outdir", str(out),
            "--confidence-depth", "8", "20"]  # fmt: skip
    if auto:
        config = get_config_path()
        with config.open("a", encoding="utf-8") as settings:
            settings.write(f"reference_library = {json.dumps(str(library))}\n")
    if kind == "cram-library-fasta":
        argv.extend(("--ref", str(moved)))
    elif not auto:
        argv.extend(("--alignment-reference", str(moved if cram_ref else ref)))
    main(argv)
    rows = (r.split("\t") for r in _view(release / "seen.vcf.gz", "-H"))
    assert {int(row[1]): row[9] for row in rows} == {
        110: "0/0",
        125: "./.",
        130: "./.",
        135: "./.",
        140: "./.",
        145: "./.",
        155: "./.",
        160: "./.",
        165: "./.",
        175: "./.",
        185: "./.",
        190: "0/1",
        195: "./.",
        199: "./.",
    }
    report = json.loads(
        (out / "sample.reference-evidence.json").read_text(encoding="utf-8")
    )
    assert report["source"] == "alignment"
    assert report["made_reference"] == 1
    assert report["left_missing"] == 11
    assert report["thresholds"]["min_depth"] == 8
    assert {row["pos"] for row in report["missing_positions"]} == {
        125,
        130,
        135,
        140,
        145,
        160,
        165,
        175,
        185,
        195,
        199,
    }
    manifest_path = next(out.glob("manifests/*.manifest.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    summary = manifest["details"]["pharmcat_reference_evidence"]
    assert summary == {
        key: value for key, value in report.items() if key != "missing_positions"
    }
    assert any(item["path"] == str(aln) for item in manifest["inputs"])
    assert next(
        item["path"]
        for item in manifest["inputs"]
        if item["role"] == "alignment_reference"
    ) == str(moved if cram_ref else ref)


@pytest.mark.parametrize(
    ("matching", "problem"),
    [(False, "No indexed FASTA matches"), (True, "Multiple indexed FASTAs match")],
)
def test_1885_alignment_reference_lookup_rejects_non_unique_matches(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    matching: bool,
    problem: str,
) -> None:
    release, vcf, ref = inputs
    aln = _alignment(tmp_path / "reads.cram", reference=ref)
    library = tmp_path / "library"
    library.mkdir()
    sequence = REF_SEQS["chr1"] if matching else REF_SEQS["chr1"] + "N"
    for name in ("first.fa", "second.fa"):
        write_fasta(library / name, {"chr1": sequence})
    args = [
        "health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir", str(release),
        "--alignment", str(aln), "--ref", str(library),
    ]  # fmt: skip
    with pytest.raises(WGSExtractError, match=f"{problem}.*--alignment-reference"):
        run_wgsextract(*args)
    assert not (release / "seen.vcf.gz").exists()
    if matching:
        run_wgsextract(*args, "--alignment-reference", str(ref))
        assert (release / "seen.vcf.gz").is_file()


def test_1885_manifest_preserves_reported_activity_scores(
    tmp_path: Path, pharmcat_env: None
) -> None:
    release = _release(tmp_path / "pharmcat")
    shutil.copyfile(
        Path(__file__).parent / "fixtures" / "pharmcat_activity_scores.phenotype.json",
        release / "recorded.phenotype.json",
    )
    (release / "pharmcat_pipeline").write_text(
        "import shutil, sys\n"
        "from pathlib import Path\n"
        "out = Path(sys.argv[sys.argv.index('-o') + 1])\n"
        "stem = sys.argv[sys.argv.index('-bf') + 1]\n"
        "shutil.copyfile(Path(__file__).with_name('recorded.phenotype.json'), "
        "out / f'{stem}.phenotype.json')\n",
        encoding="utf-8",
    )
    vcf = _vcf(tmp_path / "sample.vcf.gz", SNPS)
    out = tmp_path / "out"
    main(["health", "pgx", "--vcf-input", vcf, "--pharmcat-dir", str(release),
          "--outdir", str(out)])  # fmt: skip
    manifest_path = next(out.glob("manifests/*.manifest.json"))
    genes = json.loads(manifest_path.read_text(encoding="utf-8"))["details"][
        "pharmcat_genes"
    ]
    assert {
        row["gene"]: (
            [call["activity_score"] for call in row["alternatives"]],
            row["activity_score_consistent"],
            row["activity_score"],
        )
        for row in genes
    } == {
        "CYP2C9": (["0.0"], True, "0.0"),
        "CYP2C19": ([None], False, None),
        "CYP2D6": (["≥3.0", "≥3.0"], True, "≥3.0"),
        "DPYD": (["1.0", "1.5"], False, None),
        "TPMT": (["No Result"], False, None),
    }


@pytest.mark.parametrize(
    ("sample", "length", "problem"),
    [("other", 400, "sample mismatch"), ("HG002", 401, "length")],
)
def test_1477_refuses_incompatible_alignment(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    sample: str,
    length: int,
    problem: str,
) -> None:
    release, vcf, ref = inputs
    aln = _alignment(tmp_path / "reads.bam", sample=sample, chr1_length=length)
    with pytest.raises(WGSExtractError, match=problem):
        run_wgsextract(
            "health", "pgx", "--vcf-input", str(vcf),
            "--pharmcat-dir", str(release), "--alignment", str(aln),
            "--alignment-reference", str(ref),
        )  # fmt: skip
    assert not (release / "seen.vcf.gz").exists()


def test_1477_refuses_vcf_assembly_without_contig_lengths(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, _, _ = inputs
    vcf = tmp_path / "grch37.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,assembly=GRCh37>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n",
        encoding="utf-8",
        newline="\n",
    )
    aln = _alignment(tmp_path / "reads.bam")
    with pytest.raises(WGSExtractError, match="GRCh38 VCF"):
        run_wgsextract(
            "health", "pgx", "--vcf-input", str(vcf),
            "--pharmcat-dir", str(release), "--alignment", str(aln),
        )  # fmt: skip


def test_1477_pileup_limit_applies_before_base_quality(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, vcf, fasta = inputs
    reads = tmp_path / "capped.bam"
    sam = reads.with_suffix(".sam")
    ref = _base(110)
    with sam.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(
            "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chr1\tLN:400\n@RG\tID:one\tSM:HG002\n"
        )
        values = [(ref, "I")] * 12 + [(ref, "+")] * 10_000 + [("A", "I")] * 12
        for i, (base, quality) in enumerate(values):
            stream.write(
                f"r{i}\t0\tchr1\t110\t60\t1M\t*\t0\t0\t{base}\t{quality}\tRG:Z:one\n"
            )
    run_command(["samtools", "view", "-b", "-o", str(reads), str(sam)])
    run_command(["samtools", "index", str(reads)])
    main(["health", "pgx", "--vcf-input", str(vcf), "--pharmcat-dir",
          str(release),           "--alignment", str(reads), "--alignment-reference", str(fasta),
          "--outdir", str(tmp_path / "out")])  # fmt: skip
    rows = (r.split("\t") for r in _view(release / "seen.vcf.gz", "-H"))
    assert next(row[9] for row in rows if row[1] == "110") == "./."


def test_1477_explicit_alignment_overrides_companion_but_not_no_calls(
    tmp_path: Path, inputs: tuple[Path, Path, Path], pharmcat_env: None
) -> None:
    release, vcf, ref = inputs
    gvcf = _vcf(
        tmp_path / "companion.g.vcf.gz",
        "{c}\t101\t.\tA\t<*>\t.\tPASS\tEND=200;MIN_DP=30\tGT:DP\t0/0:30\n",
        header=Provenance("bcftools", "1.24", DEPTH_ONLY).header()
        + '\n##INFO=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Read depth">\n',
    )
    producer = CommandResult(command="call all")
    producer.add_output(vcf, "variants")
    producer.add_output(gvcf, ROLE)
    producer.set_manifest_stem(tmp_path / "producer")
    producer.finalize(probe_tools=False)
    producer.write_manifest()
    params = api.HealthPgxParams(vcf_input=vcf, pharmcat_dir=release)
    companion = api.health.pgx(params)
    assert companion.details is not None
    summary = companion.details["pharmcat_reference_evidence"]
    assert isinstance(summary, dict) and summary["source"] == "companion_gvcf"
    aln = _alignment(tmp_path / "reads.bam", sample="")
    aligned = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf, pharmcat_dir=release, alignment=aln, alignment_reference=ref
        )
    )
    assert all(item.role != ROLE for item in aligned.inputs)
    assert any(w.code == "alignment_sample_unverified" for w in aligned.warnings)
    rows = {
        r.split("\t")[1]: r.split("\t")[9] for r in _view(release / "seen.vcf.gz", "-H")
    }
    assert rows["125"] == "./." and rows["155"] == "./."
    with pytest.raises(UsageError, match="cannot be used together"):
        api.HealthPgxParams(vcf_input=vcf, alignment=aln, absent_to_ref=True)


@pytest.mark.parametrize("alignment_kind", ["bam", "cram", "unknown", "none"])
def test_1967_joint_pgx_confidence_uses_only_the_matched_alignment_freemix(
    tmp_path: Path,
    inputs: tuple[Path, Path, Path],
    pharmcat_env: None,
    alignment_kind: str,
) -> None:
    release, _, reference = inputs
    (tmp_path / "genome-config.toml").touch()
    joint = tmp_path / "family.vcf"
    joint.write_text(
        "##fileformat=VCFv4.2\n##reference=GRCh38\n##contig=<ID=chr1,length=400>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tOTHER\tHG002\n"
        f"chr1\t150\t.\t{_base(150)}\tT\t50\tPASS\t.\tGT:DP:GQ:AD\t0/0:40:90:40,0\t0/1:40:90:20,20\n",
        encoding="utf-8",
    )
    workspace = SampleWorkspace(tmp_path)
    other = _alignment(tmp_path / "other.bam", sample="OTHER")
    workspace.record(
        "contamination", other, 0.4, method="VerifyBamID2", confidence="high"
    )
    alignment = None
    if alignment_kind != "none":
        cram = alignment_kind == "cram"
        alignment = _alignment(
            tmp_path / ("selected.cram" if cram else "selected.bam"),
            sample="" if alignment_kind == "unknown" else "HG002",
            reference=reference if cram else None,
        )
        workspace.record(
            "contamination", alignment, 0.2, method="VerifyBamID2", confidence="high"
        )

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=joint,
            sample="HG002",
            pharmcat_dir=release,
            alignment=alignment,
            alignment_reference=reference if alignment is not None else None,
        )
    )
    contaminated = alignment_kind in {"bam", "cram"}
    assert [
        warning.details["freemix"]
        for warning in result.warnings
        if warning.code == "sample_contamination"
    ] == ([0.2] if contaminated else [])
    assert result.details is not None
    (summary,) = [
        row for row in result.details["confidence"] if row["role"] == "pgx_calls"
    ]
    (finding,) = [row for row in summary["findings"] if row["pos"] == 150]
    assert finding["confidence"] == ("moderate" if contaminated else "high")
