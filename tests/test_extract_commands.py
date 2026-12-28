"""`extract` commands on a tiny BAM: which reads each one keeps, and the
haploid chrM/chrY calls and consensus made from a planted SNP."""

import gzip
import json
import logging
import random
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam, vcf_calls, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import dependency_checks
from wgsextract_cli.core.command_migration import LEGACY_CUSTOM_EXTRACT, migrate_paths
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()

CONTIGS = ("chr1", "chr7", "chrX", "chrY", "chrM")
SNP_POS = 300  # every chrY and chrM read carries an ALT base here
READ_STARTS = [201 + 8 * i for i in range(12)]  # all cover SNP_POS


def _alt(base: str) -> str:
    return {"A": "C", "C": "G", "G": "T", "T": "A"}[base]


def _write_ref(path: Path, seqs: dict[str, str]) -> Path:
    if _pysam is not None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for contig, seq in seqs.items():
                handle.write(f">{contig}\n{seq}\n")
        _pysam.faidx(str(path))
        return path
    return write_fasta(path, seqs)


def _write_bam(lines: list[str], bam_path: Path, *, index: bool = True) -> str:
    if _pysam is not None:
        header_lines = [line for line in lines if line.startswith("@")]
        body_lines = [line for line in lines if not line.startswith("@")]
        header = _pysam.AlignmentHeader.from_text("\n".join(header_lines) + "\n")
        raw = bam_path.with_suffix(".unsorted.bam") if index else bam_path
        with _pysam.AlignmentFile(str(raw), "wb", header=header) as out:
            for line in body_lines:
                out.write(_pysam.AlignedSegment.fromstring(line, out.header))
        if index:
            _pysam.sort("-o", str(bam_path), str(raw))
            raw.unlink(missing_ok=True)
            _pysam.index(str(bam_path))
        return str(bam_path)
    return sam_to_bam(lines, bam_path)


def _genome_seqs() -> dict[str, str]:
    rng = random.Random(7)
    return {c: "".join(rng.choice("ACGT") for _ in range(1000)) for c in CONTIGS}


@pytest.fixture(scope="module")
def genome(tmp_path_factory):
    """A reference and two BAMs: male (reads on every contig but chr7, two
    unmapped; sexed by chrY against chrX) and female (no chrY or unmapped
    reads; chrX as deep as chr7, so two X copies). Reads are named
    <contig>_<start>."""
    seqs = _genome_seqs()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "extract-commands-genome")
    cached_names = (
        "ref.fa",
        "ref.fa.fai",
        "male.bam",
        "male.bam.bai",
        "female.bam",
        "female.bam.bai",
        "wgsextract.sample.toml",
    )

    def _build(root: Path) -> None:
        _write_ref(root / "ref.fa", seqs)

        def reads(contig):
            seq = seqs[contig]
            if contig in ("chrY", "chrM"):
                seq = seq[: SNP_POS - 1] + _alt(seq[SNP_POS - 1]) + seq[SNP_POS:]
            return [
                f"{contig}_{s}\t0\t{contig}\t{s}\t60\t100M\t*\t0\t0\t"
                f"{seq[s - 1 : s + 99]}\t{'I' * 100}"
                for s in READ_STARTS
            ]

        header = [f"@SQ\tSN:{c}\tLN:1000" for c in CONTIGS]
        unmapped = [
            f"unmapped_{i}\t4\t*\t0\t0\t*\t*\t0\t0\tACGTACGT\tIIIIIIII" for i in (1, 2)
        ]
        male = _write_bam(
            header + [r for c in CONTIGS if c != "chr7" for r in reads(c)] + unmapped,
            root / "male.bam",
        )
        female = _write_bam(
            header + [r for c in ("chr1", "chr7", "chrX", "chrM") for r in reads(c)],
            root / "female.bam",
        )
        fast_run_wgsextract("library", "facts", "set", "--input", male, "--sex", "Male")
        fast_run_wgsextract(
            "library", "facts", "set", "--input", female, "--sex", "Female"
        )

    cached = atomic_fixture_cache(
        cache_dir,
        b"extract-commands-genome-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=cached_names,
        build=_build,
    )
    # Give each worker its own copy so workspace sidecar updates stay isolated.
    root = tmp_path_factory.mktemp("extract")
    for name in cached_names:
        shutil.copy2(cached / name, root / name)
    return {
        "ref": str(root / "ref.fa"),
        "seqs": dict(seqs),
        "male": str(root / "male.bam"),
        "female": str(root / "female.bam"),
    }


def _ordered_names(bam) -> list[str]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam), "rb") as aln:
            return [read.query_name or "" for read in aln.fetch(until_eof=True)]
    out = run_command(["samtools", "view", str(bam)], capture_output=True).stdout
    return [line.split("\t")[0] for line in out.splitlines()]


def _names(bam) -> set[str]:
    return set(_ordered_names(bam))


def _on(*contigs: str) -> set[str]:
    return {f"{c}_{s}" for c in contigs for s in READ_STARTS}


def _extract(cmd: str, bam: str, outdir: Path, *extra: str) -> None:
    group, *rest = cmd.split()
    args = (*rest, "--input", bam, "--outdir", str(outdir), *extra)
    # Literal groups let test selection see which commands this file runs.
    if group == "reads":
        fast_run_wgsextract("reads", *args)
    elif group == "call":
        fast_run_wgsextract("call", *args)
    else:
        assert group == "consensus"
        fast_run_wgsextract("consensus", *args)


@pytest.mark.parametrize(
    ("cmd", "suffix", "contigs"),
    [
        ("reads extract --region mt", "_mtDNA.bam", ["chrM"]),
        ("reads extract --region y", "_Y.bam", ["chrY"]),
        ("reads extract --region ymt", "_Y_MT.bam", ["chrY", "chrM"]),
    ],
)
def test_contig_extraction_keeps_only_that_contigs_reads(
    genome, tmp_path, caplog, cmd, suffix, contigs
):
    with caplog.at_level(logging.WARNING):
        _extract(cmd, genome["male"], tmp_path)
    out = tmp_path / f"male{suffix}"
    assert _names(out) == _on(*contigs)
    assert Path(f"{out}.bai").is_file()
    assert caplog.text == ""


def test_ydna_bam_of_a_female_sample_warns_it_holds_no_y_dna(genome, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        _extract("reads extract --region y", genome["female"], tmp_path)
    assert _names(tmp_path / "female_Y.bam") == set()
    assert "appears female" in caplog.text
    assert "has no reads" in caplog.text and "a female sample has none" in caplog.text


def test_unmapped_keeps_only_unmapped_reads(genome, tmp_path):
    _extract("reads extract --region unmapped", genome["male"], tmp_path)
    assert _names(tmp_path / "male_unmapped.bam") == {"unmapped_1", "unmapped_2"}
    assert not list(tmp_path.glob("*.fastq.gz"))


def test_unmapped_fastq_preserves_pairs_single_end_and_singletons(tmp_path):
    common = "\t*\t0\t0\t*\t*\t0\t0\tACGTACGT\tIIIIIIII"
    bam = _write_bam(
        [
            "@SQ\tSN:chr1\tLN:1000",
            "pair\t77" + common,
            "pair\t141" + common,
            "orphan\t77" + common,
            "single\t4" + common,
            "mapped\t0\tchr1\t1\t60\t8M\t*\t0\t0\tACGTACGT\tIIIIIIII",
        ],
        tmp_path / "mixed.bam",
    )
    out = tmp_path / "o"
    _extract(
        "reads extract --region unmapped",
        bam,
        out,
        "--fastq",
        "--threads",
        "2",
        "--memory",
        "256M",
    )
    for suffix, names in [
        ("R1", {"pair"}),
        ("R2", {"pair"}),
        ("SE", {"single"}),
        ("singletons", {"orphan"}),
    ]:
        with gzip.open(
            out / f"mixed_unmapped_{suffix}.fastq.gz", "rt", encoding="utf-8"
        ) as f:
            records = f.read().splitlines()
        assert {name[1:].split("/")[0] for name in records[::4]} == names
    assert _names(out / "mixed_unmapped.bam") == {"pair", "orphan", "single"}


@pytest.mark.parametrize(
    "code,signature",
    [
        ("hs38", None),
        ("hs37-", "88b5f4bbaaec4a097b3aa160bf776093"),
        ("GRCh37", "f8812b68f2aa4aa592e742e081f82807"),
    ],
)
def test_missing_reference_names_the_exact_catalog_install(tmp_path, code, signature):
    from wgsextract_cli.commands._extract_common import require_reference

    bam = _write_bam(
        ["@SQ\tSN:chr1\tLN:248956422"]
        + [f"@SQ\tSN:extra{i}\tLN:100" for i in range(194)]
        + ([f"@CO\tMD5:{signature}"] if signature else []),
        tmp_path / "hs38.bam",
        index=False,
    )
    with pytest.raises(WGSExtractError, match=f"wgsextract ref get {code}"):
        require_reference(None, "Y extraction", bam)


def test_unmapped_says_when_there_are_none(genome, tmp_path, caplog):
    with caplog.at_level(logging.INFO):
        _extract("reads extract --region unmapped", genome["female"], tmp_path)
    assert _names(tmp_path / "female_unmapped.bam") == set()
    assert "has no unmapped reads" in caplog.text


@pytest.mark.parametrize("bed", [False, True], ids=["contig", "bed"])
def test_migrated_custom_extract_keeps_reads_from_a_literal_preset_name(
    tmp_path, monkeypatch, bed
):
    monkeypatch.chdir(tmp_path)
    bam = _write_bam(
        [
            "@SQ\tSN:unmapped\tLN:1000",
            "mapped\t0\tunmapped\t101\t60\t8M\t*\t0\t0\tACGTACGT\tIIIIIIII",
            "other\t0\tunmapped\t201\t60\t8M\t*\t0\t0\tACGTACGT\tIIIIIIII",
            "no_alignment\t4\t*\t0\t0\t*\t*\t0\t0\tACGTACGT\tIIIIIIII",
        ],
        tmp_path / "source.bam",
    )
    if bed:
        Path("unmapped").write_text("unmapped\t100\t108\n", encoding="utf-8")
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "op": LEGACY_CUSTOM_EXTRACT.replace(" ", "/"),
                "params": {
                    "input": bam,
                    "region": "unmapped",
                    "outdir": str(tmp_path / "output"),
                },
            }
        ),
        encoding="utf-8",
    )

    assert migrate_paths([job]).rewritten == 1
    saved = json.loads(job.read_text(encoding="utf-8"))
    result = api.reads.extract(api.ReadsExtractParams(**saved["params"]))

    output = next(out for out in result.outputs if out.role == "region_bam")
    assert Path(output.path).name == "source_unmapped.bam"
    assert _names(output.path) == ({"mapped"} if bed else {"mapped", "other"})
    assert migrate_paths([job]).rewritten == 0


def test_custom_extracts_comma_separated_regions(genome, tmp_path):
    _extract(
        "reads extract", genome["male"], tmp_path, "-r", "chr1:201-210,chrM:380-388"
    )
    out = tmp_path / "male_chr1_201-210_chrM_380-388.bam"
    # Reads overlapping each region: the first two on chr1, the last two on chrM.
    assert _names(out) == {"chr1_201", "chr1_209", "chrM_281", "chrM_289"}


def test_custom_regions_out_of_order_or_overlapping_give_a_sorted_bam(genome, tmp_path):
    # Issue #434: chrM before chr1 wrote an unsorted BAM that failed to index,
    # and overlapping regions repeated the reads they share.
    _extract(
        "reads extract",
        genome["male"],
        tmp_path,
        "-r",
        "chrM:380-388,chr1:201-210,chr1:205-215",
    )
    out = tmp_path / "male_chrM_380-388_chr1_201-210_chr1_205-215.bam"
    assert (tmp_path / f"{out.name}.bai").is_file()
    assert _ordered_names(out) == ["chr1_201", "chr1_209", "chrM_281", "chrM_289"]


def test_y_mt_extract_with_chrm_before_chry_gives_a_sorted_bam(tmp_path):
    # Issue #434: on an hg19-style header (chrM first) the chrY reads came
    # first, so the BAM was unsorted and failed to index.
    header = [f"@SQ\tSN:{c}\tLN:1000" for c in ("chrM", "chr1", "chrY")]
    reads = [
        f"{c}_{s}\t0\t{c}\t{s}\t60\t8M\t*\t0\t0\tACGTACGT\tIIIIIIII"
        for c in ("chrM", "chr1", "chrY")
        for s in (101, 201)
    ]
    bam = _write_bam(header + reads, tmp_path / "hg19.bam")
    out = tmp_path / "out"
    _extract("reads extract --region ymt", bam, out)
    assert (out / "hg19_Y_MT.bam.bai").is_file()
    assert _ordered_names(out / "hg19_Y_MT.bam") == [
        "chrM_101",
        "chrM_201",
        "chrY_101",
        "chrY_201",
    ]


def test_custom_long_region_list_is_not_file_name_too_long_977(genome, tmp_path):
    # Issue #977: a --region list longer than a path (PATH_MAX, 4096) crashed
    # with "[Errno 36] File name too long" when checked for being a BED file.
    region = ",".join(f"chr1:{s}-{s}" for s in range(1, 501))
    assert len(region) > 4096
    _extract("reads extract", genome["male"], tmp_path, "-r", region)
    (out,) = tmp_path.glob("*.bam")
    assert len(out.name) < 255
    assert _names(out) == _on("chr1")


def test_custom_distinct_long_region_lists_keep_distinct_bams_977(tmp_path):
    # PR #978 review: an eight-hex-digit digest collides for these two lists.
    bam = _write_bam(
        ["@SQ\tSN:chr1\tLN:80000", "read\t0\tchr1\t1\t60\t1M\t*\t0\t0\tA\tI"],
        tmp_path / "source.bam",
    )
    head = ",".join(f"chr1:{s}-{s}" for s in range(1, 13))
    for last in ("chr1:25281-25281", "chr1:77215-77215"):
        _extract("reads extract", bam, tmp_path, "-r", f"{head},{last}")
    assert len(list(tmp_path.glob("source_*regions-*.bam"))) == 2


def test_custom_extracts_bed_regions(genome, tmp_path):
    bed = tmp_path / "targets.bed"
    bed.write_text("chrX\t200\t260\n", encoding="utf-8")
    _extract("reads extract", genome["male"], tmp_path, "-r", str(bed))
    assert _names(tmp_path / "male_targets.bed.bam") == {
        f"chrX_{s}" for s in READ_STARTS if s <= 260
    }


def test_custom_warns_when_the_region_has_no_reads(genome, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        _extract("reads extract", genome["male"], tmp_path, "-r", "chr1:900-950")
    assert _names(tmp_path / "male_chr1_900-950.bam") == set()
    assert "has no reads: the input has no reads in chr1:900-950" in caplog.text


@pytest.mark.parametrize(
    ("region", "pool"), [([], _on(*CONTIGS)), (["-r", "chrM"], _on("chrM"))]
)
def test_bam_subset_keeps_a_fraction_of_the_reads(genome, tmp_path, region, pool):
    _extract("reads subset", genome["male"], tmp_path, "--fraction", "0.5", *region)
    kept = _names(tmp_path / "male_subset.bam") - {"unmapped_1", "unmapped_2"}
    assert kept < pool and 0 < len(kept) < len(pool)


@pytest.mark.parametrize(
    ("cmd", "contig", "out"),
    [("call mt", "chrM", "male_MT.vcf.gz"), ("call y", "chrY", "male_Y.vcf.gz")],
)
def test_haploid_calling_finds_the_planted_snp(genome, tmp_path, cmd, contig, out):
    _extract(cmd, genome["male"], tmp_path, "--ref", genome["ref"])
    ref_base = genome["seqs"][contig][SNP_POS - 1]
    assert vcf_calls(tmp_path / out) == [
        (contig, str(SNP_POS), ref_base, _alt(ref_base), "1")
    ]
    # Only the indexed VCF is user-visible; no temporary contig BAM survives.
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith(".")) == [
        out,
        f"{out}.tbi",
    ]
    assert not list(tmp_path.rglob("*.bam"))


def test_mito_call_preserves_existing_bam_and_index(genome, tmp_path):
    bam = tmp_path / "male_MT_temp.bam"
    index = tmp_path / "male_MT_temp.bam.bai"
    bam.write_bytes(b"unrelated alignment")
    index.write_bytes(b"unrelated index")

    _extract("call mt", genome["male"], tmp_path, "--ref", genome["ref"])

    assert bam.read_bytes() == b"unrelated alignment"
    assert index.read_bytes() == b"unrelated index"


def test_mito_fasta_is_the_reference_with_the_planted_snp(genome, tmp_path):
    _extract("consensus mt", genome["male"], tmp_path, "--ref", genome["ref"])
    lines = (tmp_path / "male_MT.fasta").read_text(encoding="utf-8").split()
    seq = genome["seqs"]["chrM"]
    assert lines[0] == ">chrM"
    assert "".join(lines[1:]) == (
        seq[: SNP_POS - 1] + _alt(seq[SNP_POS - 1]) + seq[SNP_POS:]
    )
    assert [p.name for p in tmp_path.iterdir()] == ["male_MT.fasta"]


@pytest.mark.parametrize("cmd", ["consensus mt", "call mt", "call y"])
def test_calling_requires_a_reference(genome, tmp_path, cmd):
    with pytest.raises(WGSExtractError, match="--ref is required"):
        _extract(cmd, genome["male"], tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("cmd", "extra", "error"),
    [
        ("reads extract --region mt", [], "mtDNA extraction failed"),
        ("reads extract --region y", [], "Y BAM extraction failed"),
        ("reads extract --region ymt", [], "Y\\+MT extraction failed"),
        ("reads extract", ["-r", "chr1:1-100"], "Custom extraction failed"),
        ("reads subset", ["-f", "0.5", "-r", "chr1"], "BAM subsetting failed"),
        ("call mt", ["--ref", None], "Mito VCF extraction failed"),
        ("consensus mt", ["--ref", None], "Mito FASTA extraction failed"),
        ("call y", ["--ref", None], "Y VCF extraction failed"),
    ],
)
def test_failed_extraction_leaves_no_partial_output(
    genome, tmp_path, cmd, extra, error
):
    # Region queries need the index, so samtools fails after opening its output.
    unindexed = tmp_path / "in" / "male.bam"
    unindexed.parent.mkdir()
    unindexed.write_bytes(Path(genome["male"]).read_bytes())
    outdir = tmp_path / "out"
    extra = [genome["ref"] if arg is None else arg for arg in extra]
    with pytest.raises(WGSExtractError, match=error):
        _extract(cmd, str(unindexed), outdir, *extra)
    assert list(outdir.iterdir()) == []


@pytest.mark.parametrize(
    ("cmd", "tool"),
    [("reads extract --region mt", "samtools"), ("call mt", "bcftools")],
)
def test_extraction_checks_its_tools_before_starting(
    genome, tmp_path, monkeypatch, cmd, tool
):
    monkeypatch.setattr(
        dependency_checks,
        "check_dependencies",
        lambda tools, *_a: [t for t in tools if t == tool],
    )
    with pytest.raises(WGSExtractError, match=f"Missing required core tool.*{tool}"):
        _extract(cmd, genome["male"], tmp_path, "--ref", genome["ref"])
    assert list(tmp_path.iterdir()) == []


def test_api_extracts_without_the_cli_and_reports_its_outputs(genome, tmp_path):
    events: list[api.ProgressEvent] = []
    result = api.reads.extract(
        api.ReadsExtractParams(region="ymt", input=genome["male"], outdir=tmp_path),
        progress=events.append,
    )
    assert (result.status, result.exit_code) == ("ok", 0)
    [output] = result.outputs
    assert (output.role, Path(output.path)) == ("y_mt_bam", tmp_path / "male_Y_MT.bam")
    assert _names(output.path) == _on("chrY", "chrM")
    assert events[0].stage == "start" and events[-1].stage == "finish"


def test_api_unmapped_fastq_reports_each_fastq_role(genome, tmp_path):
    result = api.reads.extract(
        api.ReadsExtractParams(
            region="unmapped", input=genome["male"], outdir=tmp_path, fastq=True
        )
    )
    roles = {o.role: Path(o.path).name for o in result.outputs}
    assert roles["unmapped_bam"] == "male_unmapped.bam"
    assert roles["fastq_other"] == "male_unmapped_SE.fastq.gz"
    assert all((tmp_path / name).is_file() for name in roles.values())


def test_api_reads_extract_requires_a_region_or_gene(genome, tmp_path):
    with pytest.raises(api.UsageError, match="--region, --literal-region or --gene"):
        api.ReadsExtractParams(input=genome["male"], outdir=tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("region", "locus", "names"),
    [
        ("chr1:201-210", "chr1:201-210", {"chr1_201", "chr1_209"}),
        ("chrM", "chrM:1-1000", _on("chrM")),
        ("chr1:300-", "chr1:300-1000", _on("chr1")),
        (
            "chr1:201-210,chrM:380-388",
            None,
            {"chr1_201", "chr1_209", "chrM_281", "chrM_289"},
        ),
        ("bed", None, {"chr1_201", "chr1_209"}),
    ],
)
def test_custom_result_preserves_single_locus_for_viewer_1149(
    genome, tmp_path, region, locus, names
):
    if region == "bed":
        bed = tmp_path / "regions.bed"
        bed.write_text("chr1\t200\t210\n", encoding="utf-8")
        region = str(bed)
    result = api.reads.extract(
        api.ReadsExtractParams(input=genome["male"], outdir=tmp_path, region=region)
    )
    output = next(o for o in result.outputs if o.role == "region_bam")
    if locus is None:
        assert "locus" not in output.metrics
    else:
        assert output.metrics["locus"] == locus
    assert _names(output.path) == names


@pytest.mark.parametrize(
    ("region", "locus", "names"),
    [
        ("chr1:500-", "chr1:500-1000", {"late"}),
        ("chr1:500", "chr1:500-500", set()),
    ],
)
def test_viewer_locus_matches_samtools_open_ended_region_1149(
    tmp_path, region, locus, names
):
    bam = _write_bam(
        [
            "@SQ\tSN:chr1\tLN:1000",
            "early\t0\tchr1\t100\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII",
            "late\t0\tchr1\t900\t60\t10M\t*\t0\t0\tAAAAAAAAAA\tIIIIIIIIII",
        ],
        tmp_path / "source.bam",
    )
    result = api.reads.extract(
        api.ReadsExtractParams(input=bam, outdir=tmp_path, region=region)
    )
    output = next(o for o in result.outputs if o.role == "region_bam")
    assert output.metrics["locus"] == locus
    assert _names(output.path) == names


def test_bed_only_extract_uses_indexed_multiregion_and_matches_linear_2653(
    genome, tmp_path, monkeypatch
):
    from wgsextract_cli.commands import _extract_common as extract_mod
    from wgsextract_cli.commands.reads import extract as reads_extract

    seen_views: list[list[str]] = []
    real_run = extract_mod.run_command

    def spy_run(cmd, *args, **kwargs):
        args_list = [str(part) for part in cmd]
        if (
            len(args_list) >= 2
            and args_list[0] == "samtools"
            and args_list[1] == "view"
        ):
            seen_views.append(args_list)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(extract_mod, "run_command", spy_run)
    monkeypatch.setattr(reads_extract, "run_command", spy_run)

    bed = tmp_path / "messy.bed"
    bed.write_text(
        "# unsorted and overlapping intervals\n"
        "chrM\t379\t388\n"
        "chr1\t204\t215\n"
        "chr1\t200\t210\n",
        encoding="utf-8",
    )
    linear = real_run(
        ["samtools", "view", "-L", str(bed), genome["male"]],
        capture_output=True,
    ).stdout

    indexed_out = tmp_path / "indexed"
    _extract("reads extract", genome["male"], indexed_out, "-r", str(bed))
    indexed_views = [cmd for cmd in seen_views if "-L" in cmd]
    assert len(indexed_views) == 1
    assert "-M" in indexed_views[0]
    indexed_bam = indexed_out / "male_messy.bed.bam"
    assert (indexed_out / "male_messy.bed.bam.bai").is_file()
    indexed_sam = real_run(
        ["samtools", "view", str(indexed_bam)], capture_output=True
    ).stdout
    assert indexed_sam == linear

    # Unindexed BAM falls back to linear -L without failing on a missing index.
    seen_views.clear()
    unindexed = tmp_path / "unindexed.bam"
    unindexed.write_bytes(Path(genome["male"]).read_bytes())
    unindexed_out = tmp_path / "unindexed_out"
    _extract("reads extract", str(unindexed), unindexed_out, "-r", str(bed))
    unindexed_views = [cmd for cmd in seen_views if "-L" in cmd]
    assert len(unindexed_views) == 1
    assert "-M" not in unindexed_views[0]
    assert (
        real_run(
            ["samtools", "view", str(unindexed_out / "unindexed_messy.bed.bam")],
            capture_output=True,
        ).stdout
        == linear
    )

    # Comment-only / empty BED avoids samtools view -M -L aborting on an empty list.
    seen_views.clear()
    empty_bed = tmp_path / "empty.bed"
    empty_bed.write_text("# no intervals\n", encoding="utf-8")
    empty_out = tmp_path / "empty_out"
    _extract("reads extract", genome["male"], empty_out, "-r", str(empty_bed))
    empty_views = [cmd for cmd in seen_views if "-L" in cmd]
    assert len(empty_views) == 1
    assert "-M" not in empty_views[0]
    assert _names(empty_out / "male_empty.bed.bam") == set()

    # reads subset with -r BED on an unindexed BAM also omits -M safely.
    seen_views.clear()
    subset_out = tmp_path / "subset_unindexed"
    _extract(
        "reads subset", str(unindexed), subset_out, "--fraction", "0.5", "-r", str(bed)
    )
    subset_views = [cmd for cmd in seen_views if "-L" in cmd]
    assert len(subset_views) == 1
    assert "-M" not in subset_views[0]
    assert _names(subset_out / "unindexed_subset.bam") <= {
        line.split("\t")[0] for line in linear.splitlines()
    }
