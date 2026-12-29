"""Lineage and microarray helpers: tool resolution, chromosome aliases,
CombinedKit writing, sex checks and partial-output cleanup."""

import gzip
import json
import logging
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, needs_tools
from tests.microarray_helpers import microarray_params
from wgsextract_cli.commands import lineage
from wgsextract_cli.commands._lineage import ydna as _lineage_ydna
from wgsextract_cli.commands.dev.fake_data import fake_contig_name
from wgsextract_cli.commands.inspect import cache as info_cache
from wgsextract_cli.commands.inspect import metrics
from wgsextract_cli.commands.microarray import combined as _microarray_combined
from wgsextract_cli.commands.microarray import make as microarray
from wgsextract_cli.commands.microarray import vcf as _microarray_vcf
from wgsextract_cli.commands.qc.targets import read_bed
from wgsextract_cli.core import variant_files
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.lookup.identifiers import local_contig
from wgsextract_cli.core.panel import Annotations, reference_contigs
from wgsextract_cli.core.pixi_tools import _join_command
from wgsextract_cli.core.temp_directory import input_scratch_directory
from wgsextract_cli.core.tool_catalog import JAVA_JAR
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5


def test_tool_command_keeps_windows_paths_and_uses_current_python():
    win_path = r"C:\Program Files\haplogrep\haplogrep.exe"
    assert _lineage_ydna.tool_command(win_path) == [win_path]
    assert _lineage_ydna.tool_command("/opt/yleaf/Yleaf.py") == [
        sys.executable,
        "/opt/yleaf/Yleaf.py",
    ]


@needs_tools("samtools")
def test_resolve_lineage_tool_resolves_bare_names_only(tmp_path):
    tool = tmp_path / "haplogrep"
    tool.touch()
    assert _lineage_ydna.resolve_lineage_tool(str(tool), "haplogrep", "--x") == str(
        tool
    )
    # A bare command name is looked up like any installed tool.
    assert _lineage_ydna.resolve_lineage_tool("samtools", "haplogrep", "--x") == (
        get_tool_path("samtools")
    )


def test_resolve_lineage_tool_accepts_resolved_wrapper_commands(tmp_path):
    """On Windows Haplogrep resolves to a `pixi run ... java -jar` command, which
    isn't a file; only a path the user passed is checked for existence."""
    wrapper = (
        '"C:\\Users\\lab user\\.pixi\\bin\\pixi.exe" run -e default java -jar "h.jar"'
    )
    with (
        patch.object(_lineage_ydna, "verify_dependencies"),
        patch.object(_lineage_ydna, "get_tool_path", return_value=wrapper),
    ):
        assert _lineage_ydna.resolve_lineage_tool(None, "haplogrep", "--x") == wrapper
    with pytest.raises(WGSExtractError):
        _lineage_ydna.resolve_lineage_tool(
            str(tmp_path / "missing" / "haplogrep"), "haplogrep", "--x"
        )


def test_match_chromosome_name_handles_aliases():
    assert variant_files.match_chromosome_name("MT", ["chr1", "chrM"]) == "chrM"
    assert variant_files.match_chromosome_name("Y", ["1", "Y"]) == "Y"
    assert variant_files.match_chromosome_name("chrY", ["chr1"]) is None


@pytest.mark.parametrize(
    ("query", "available", "expected"),
    [
        ("MT", ("chrM", "MT"), "MT"),
        ("chrM", ("chrMT", "MT"), "MT"),
        ("MT", ("chrM", "chrMT"), "chrMT"),
        ("chrm", ("chrM", "m"), "m"),
        ("chrX", ("X",), "X"),
        ("chrUn_KI270442v1", ("Un_KI270442v1",), "Un_KI270442v1"),
    ],
)
def test_1925_bed_lookup_and_vcf_renaming_agree(
    tmp_path, caplog, query, available, expected
):
    bed = tmp_path / "targets.bed"
    bed.write_text(f"{query}\t10\t20\n", encoding="utf-8")
    lengths = dict.fromkeys(available, 100)
    with caplog.at_level(logging.INFO):
        assert read_bed(bed, lengths)[0].chrom == expected
    assert (f"{query} is {expected}" in caplog.text) == (query != expected)
    notes = Annotations("hg38", "test", {query: 100}, {}, {}, {}, {})
    assert reference_contigs(lengths, notes) == ({query: expected}, [])
    assert local_contig(query, available) == expected
    assert variant_files.match_chromosome_name(query, available) == expected
    assert variant_files.chromosome_rename_mapping([query], available) == (
        [] if expected == query else [(query, expected)]
    )


@pytest.mark.parametrize(("build", "mt"), [("hg19", "MT"), ("hg38", "chrM")])
def test_1925_fake_reference_mitochondria_match_bed_targets(tmp_path, build, mt):
    lengths = {fake_contig_name("chrMT", build): 100}
    bed = tmp_path / "targets.bed"
    bed.write_text("M\t10\t20\n", encoding="utf-8")
    assert read_bed(bed, lengths)[0].chrom == mt


PLAIN_VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000>\n##contig=<ID=chrM,length=16569>\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "chr1\t10\t.\tA\tG\t50\tPASS\t.\nchrM\t73\t.\tA\tG\t50\tPASS\t.\n"
)


def _bgzip_vcf(plain: Path, gz: Path, text: str) -> None:
    plain.write_bytes(text.encode("utf-8"))
    try:
        import pysam
    except ImportError:
        with open(gz, "wb") as handle:
            run_command([get_tool_path("bgzip"), "-c", str(plain)], stdout=handle)
        return
    pysam.tabix_compress(str(plain), str(gz), force=True)


def _vcf_chrom_pos(vcf_path: Path) -> list[list[str]]:
    try:
        import pysam
    except ImportError:
        records = run_command(
            ["bcftools", "view", "-H", str(vcf_path)], capture_output=True
        )
        return [line.split("\t")[:2] for line in records.stdout.splitlines()]
    with pysam.VariantFile(str(vcf_path)) as vf:
        return [[rec.chrom, str(rec.pos)] for rec in vf]


def _tabix_fetch(vcf_path: str, chrom: str, start: int, end: int) -> list[str]:
    try:
        import pysam
    except ImportError:
        return run_command(
            ["tabix", vcf_path, f"{chrom}:{start}-{end}"], capture_output=True
        ).stdout.splitlines()
    with pysam.TabixFile(vcf_path) as tbx:
        return list(tbx.fetch(chrom, start - 1, end))


@needs_tools("bcftools")
def test_extract_vcf_chromosome_plain_vcf_matches_any_contig_alias(tmp_path):
    vcf = tmp_path / "in.vcf"
    vcf.write_bytes(PLAIN_VCF.encode("utf-8"))
    out = tmp_path / "mt.vcf.gz"

    _lineage_ydna.extract_vcf_chromosome(str(vcf), "MT", str(out))

    assert [chrom for chrom, _ in _vcf_chrom_pos(out)] == ["chrM"]


@needs_tools("bcftools", "bgzip", "tabix")
def test_extract_vcf_chromosome_indexes_a_bgzipped_vcf_for_its_region(tmp_path):
    plain = tmp_path / "in.vcf"
    vcf = tmp_path / "in.vcf.gz"
    _bgzip_vcf(plain, vcf, PLAIN_VCF)
    out = tmp_path / "mt.vcf.gz"

    assert _lineage_ydna.extract_vcf_chromosome(str(vcf), "MT", str(out)) == "chrM"

    assert Path(f"{vcf}.tbi").exists() or Path(f"{vcf}.csi").exists()
    assert _vcf_chrom_pos(out) == [["chrM", "73"]]


@needs_tools("bcftools")
def test_extract_vcf_chromosome_raises_when_chromosome_absent(tmp_path):
    vcf = tmp_path / "in.vcf"
    vcf.write_text(PLAIN_VCF, encoding="utf-8")

    with pytest.raises(WGSExtractError, match="no variants on chromosome Y"):
        _lineage_ydna.extract_vcf_chromosome(str(vcf), "Y", str(tmp_path / "y.vcf.gz"))


def test_microarray_requires_input():
    args = SimpleNamespace(input=None)
    with pytest.raises(WGSExtractError):
        microarray.run(args)


@needs_tools("bcftools")
def test_combined_kit_alignment_mode_doubles_haploid_calls(tmp_path):
    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1>\n##contig=<ID=chrY>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chrY\t5\trsY\tA\t.\t50\tPASS\t.\tGT:DP:GQ\t0:30:60\n"
        "chr1\t6\trsMiss\tA\t.\t50\tPASS\t.\tGT:DP:GQ\t./.:30:60\n"
        "chr1\t7\trsHet\tA\tG\t50\tPASS\t.\tGT:DP:GQ\t0/1:30:60\n",
        encoding="utf-8",
    )
    kit = _microarray_combined._write_microarray_combined_kit(
        params=microarray_params(region=None),
        outdir=str(tmp_path),
        base_name="sample",
        is_vcf=False,
        out_vcf=str(vcf),
        ref_fasta="ref.fa",
        ref_vcf_tab="t.tab",
    )
    rows = Path(kit).read_text(encoding="utf-8").splitlines()
    assert rows[1:] == ["rsY\tY\t5\tAA", "rsMiss\t1\t6\t--", "rsHet\t1\t7\tAG"]


@needs_tools("bcftools")
def test_combined_kit_failure_leaves_no_partial_file(tmp_path):
    outdir = tmp_path / "out"
    outdir.mkdir()
    with pytest.raises(WGSExtractError):
        _microarray_combined._write_microarray_combined_kit(
            params=microarray_params(region=None),
            outdir=str(outdir),
            base_name="sample",
            is_vcf=False,
            out_vcf=str(tmp_path / "missing.vcf.gz"),
            ref_fasta="ref.fa",
            ref_vcf_tab="t.tab",
        )
    assert list(outdir.iterdir()) == []


@needs_tools("tabix")
def test_split_snps_fallback_writes_each_chromosome_once(tmp_path):
    tab = tmp_path / "targets.tab.gz"
    with gzip.open(tab, "wt", encoding="utf-8") as handle:
        handle.write("#CHROM\tPOS\tID\n1\t10\trs1\n2\t20\trs2\n1\t30\trs3\n")
    out = tmp_path / "chunks"
    out.mkdir()

    # Plain gzip, which tabix can't read, forces the linear scan.
    for _ in range(2):  # re-running must not duplicate rows
        files = _microarray_vcf.split_snps_by_chrom(str(tab), str(out))

    assert Path(files["1"]).read_text(encoding="utf-8") == "1\t10\trs1\n1\t30\trs3\n"
    assert Path(files["2"]).read_text(encoding="utf-8") == "2\t20\trs2\n"


def test_ensure_vcf_prepared_never_leaves_truncated_gz(tmp_path):
    vcf = tmp_path / "in.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")

    def failing_bgzip(cmd, **_kwargs):
        raise OSError("disk full")

    with (
        patch("wgsextract_cli.core.dependencies.get_tool_path", return_value="bgzip"),
        patch.object(variant_files, "run_command", side_effect=failing_bgzip),
        pytest.raises(OSError),
    ):
        variant_files.ensure_vcf_prepared(str(vcf))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["in.vcf"]


def test_ensure_vcf_prepared_requires_bgzip(tmp_path):
    vcf = tmp_path / "in.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    with (
        patch("wgsextract_cli.core.dependencies.get_tool_path", return_value=None),
        pytest.raises(WGSExtractError, match="bgzip"),
    ):
        variant_files.ensure_vcf_prepared(str(vcf))


@needs_tools("bgzip", "tabix")
def test_1924_concurrent_vcf_preparation_produces_one_indexed_copy(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager
    from threading import Event, Lock

    vcf = tmp_path / "in.vcf"
    header = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=50000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    body = "chr1\t50000\t.\tA\tG\t.\tPASS\t.\n"
    vcf.write_bytes((header + body).encode("utf-8"))
    # Make both calls prepare the same output even if scratch allocation races.
    input_scratch_directory(tmp_path)
    original_lock = variant_files.build_lock
    original_run = variant_files.run_command
    bgzip_entered, second_attempt = Event(), Event()
    state_lock = Lock()
    attempts, compressions = [], []

    @contextmanager
    def observed_lock(path, *args, **kwargs):
        with state_lock:
            attempts.append(path)
            second = len(attempts) == 2
        if second:
            assert bgzip_entered.wait(30), (
                "first compressor did not reach its lock-held boundary"
            )
            assert Path(path).is_file(), "the first preparation must own the real lock"
            second_attempt.set()
        with original_lock(path, *args, **kwargs):
            yield

    def observed_run(command, *args, **kwargs):
        if Path(command[0]).stem == "bgzip":
            with state_lock:
                compressions.append(command)
            bgzip_entered.set()
            assert second_attempt.wait(30), (
                "second preparation did not reach lock acquisition"
            )
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(variant_files, "build_lock", observed_lock)
    monkeypatch.setattr(variant_files, "run_command", observed_run)
    start = Barrier(2, timeout=30)

    def prepare():
        start.wait()
        return variant_files.ensure_vcf_prepared(vcf, workdir=tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(prepare), pool.submit(prepare)
        path = first.result(timeout=60)
        assert path == second.result(timeout=60)
    assert len(compressions) == 1
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert _tabix_fetch(path, "chr1", 50000, 50000) == [
        "chr1\t50000\t.\tA\tG\t.\tPASS\t."
    ]


def test_haplogrep_wrapper_is_bypassed_for_its_jar(tmp_path):
    """Bioconda's haplogrep3 wrapper breaks on paths with spaces; use its jar."""

    env_bin = tmp_path / "Application Support" / "bin"
    env_bin.mkdir(parents=True)
    wrapper = env_bin / "haplogrep3"
    wrapper.write_text(
        '#!/bin/bash\njava -cp $CLASS_PATH genepi.App "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    jar = env_bin / "haplogrep3.jar"
    jar.write_bytes(b"")
    with patch.object(lineage, "verify_dependencies"):
        assert lineage._jar_command(str(wrapper), jar.name) == [*JAVA_JAR, str(jar)]
    jar.unlink()
    assert lineage._jar_command(str(wrapper), jar.name) == [str(wrapper)]


def test_a_resolved_haplogrep_command_runs_as_it_is(tmp_path):
    """The resolved tool may already be `java -jar <jar>`: no second `java -jar`.
    It is split, so haplocheck's mutserve.jar can run the same way."""

    jar = tmp_path / "bin" / "haplogrep3.jar"
    jar.parent.mkdir()
    jar.write_bytes(b"")
    command = _join_command([str(tmp_path / "java"), "-jar", str(jar)])
    with patch.object(lineage, "verify_dependencies"):
        assert lineage._jar_command(command, jar.name) == [
            str(tmp_path / "java"),
            "-jar",
            str(jar),
        ]
        assert lineage._jar_command(str(jar), jar.name) == [*JAVA_JAR, str(jar)]


def test_windows_wrapper_commands_keep_backslashes(monkeypatch):
    """Windows `pixi run` wrappers are list2cmdline-quoted; paths without spaces
    stay unquoted, so POSIX splitting would strip their backslashes."""
    from wgsextract_cli.core import runtime, windows_arm64
    from wgsextract_cli.core.utils import _normalize_subprocess_cmd

    monkeypatch.setattr(windows_arm64, "windows_native_machine", lambda: 0x8664)

    wrapper = (
        r"C:\Users\bob\.pixi\bin\pixi.exe run --manifest-path C:\Users\bob\w\pixi.toml"
        r" -e default java -jar C:\Users\bob\w\haplogrep3.jar"
    )
    with patch.object(runtime, "is_windows_host", return_value=True):
        argv = _normalize_subprocess_cmd([wrapper, "classify"])
    assert argv[0] == r"C:\Users\bob\.pixi\bin\pixi.exe"
    assert argv[3] == r"C:\Users\bob\w\pixi.toml"
    assert argv[-2:] == [r"C:\Users\bob\w\haplogrep3.jar", "classify"]


def _idx(x_reads, y_reads):
    return [
        {"name": "chrX", "length": 156_040_895, "mapped": x_reads, "unmapped": 0},
        {"name": "chrY", "length": 57_227_415, "mapped": y_reads, "unmapped": 0},
    ]


@pytest.mark.parametrize(
    ("x_reads", "y_reads", "sex"),
    [
        (33_392_449, 674_020, "Unknown"),
        (16_000_000, 6_000_000, "Unknown"),
        (0, 50, "Unknown"),
        (0, 0, "Unknown"),
    ],
)
def test_infer_sex_from_x_and_y_reads(x_reads, y_reads, sex):
    from wgsextract_cli.commands.inspect.metrics import infer_sex

    assert infer_sex(_idx(x_reads, y_reads)) == sex


def _write_sam_to_bam_lf(lines: list[str], bam_path: Path) -> str:
    sam_path = bam_path.with_suffix(".sam")
    sam_path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    samtools = get_tool_path("samtools")
    assert samtools is not None
    run_command([samtools, "sort", "-o", str(bam_path), str(sam_path)])
    run_command([samtools, "index", str(bam_path)])
    return str(bam_path)


def _xy_bam(path: Path, x_reads: int, y_reads: int) -> str:
    """A BAM with hg38's chrX/chrY lengths and this many reads on each."""
    try:
        import pysam
    except ImportError:
        read = "\t60\t50M\t*\t0\t0\t" + "A" * 50 + "\t" + "I" * 50
        return _write_sam_to_bam_lf(
            ["@SQ\tSN:chrX\tLN:156040895", "@SQ\tSN:chrY\tLN:57227415"]
            + [f"x{i}\t0\tchrX\t{100 + i}{read}" for i in range(x_reads)]
            + [f"y{i}\t0\tchrY\t{100 + i}{read}" for i in range(y_reads)],
            path,
        )

    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [
            {"SN": "chrX", "LN": 156040895},
            {"SN": "chrY", "LN": 57227415},
        ],
    }
    quals = pysam.qualitystring_to_array("I" * 50)
    seq = "A" * 50
    with pysam.AlignmentFile(str(path), "wb", header=header) as bam_file:
        for ref_id, prefix, count in ((0, "x", x_reads), (1, "y", y_reads)):
            for i in range(count):
                seg = pysam.AlignedSegment(bam_file.header)
                seg.query_name = f"{prefix}{i}"
                seg.flag = 0
                seg.reference_id = ref_id
                seg.reference_start = 99 + i
                seg.mapping_quality = 60
                seg.cigar = [(0, 50)]
                seg.query_sequence = seq
                seg.query_qualities = quals
                bam_file.write(seg)
    pysam.index(str(path))
    return str(path)


@needs_htslib
def test_y_haplogroup_refuses_a_female_sample_before_yleaf(tmp_path):
    """A female genome's mismapped chrY reads made Yleaf "predict" BT* with a full
    QC score; the command must say there is no Y instead."""
    bam = _xy_bam(tmp_path / "sample.bam", x_reads=30, y_reads=1)
    run_wgsextract("library", "facts", "set", "--input", bam, "--sex", "Female")

    with pytest.raises(WGSExtractError, match="female, declared"):
        run_wgsextract("lineage", "y", "--input", bam)
    assert not (tmp_path / "yleaf").exists()


def _info_cache(
    bam: str, call: str, size_delta: int = 0, md5: str | None = None
) -> None:
    signature = info_cache.input_signature(bam)
    assert signature is not None
    signature["size"] = Path(bam).stat().st_size + size_delta
    Path(f"{bam}.wgse_info.json").write_text(
        json.dumps({
            "md5_signature": md5 or calculate_bam_md5(bam, None), "gender": call,
            "sex_inference_version": metrics.SEX_INFERENCE_VERSION,
            "sex_call": [call, "non-PAR screening", "medium"],
            "input_signature": signature,
        }), encoding="utf-8"
    )  # fmt: skip


@needs_htslib
def test_sample_sex_trusts_only_this_files_info_cache(tmp_path):
    this_file = _xy_bam(tmp_path / "a.bam", x_reads=30, y_reads=10)
    _info_cache(this_file, "Female")
    assert metrics.sample_sex(this_file) == "Female"

    # A cache for another file of the same name is ignored.
    other_path = tmp_path / "b.bam"
    shutil.copy2(this_file, other_path)
    shutil.copy2(f"{this_file}.bai", f"{other_path}.bai")
    other_file = str(other_path)
    _info_cache(other_file, "Female", size_delta=1)
    assert metrics.sample_sex(other_file) == "Unknown"

    # So is one whose size and mtime match but whose header signature doesn't.
    _info_cache(other_file, "Female", md5="0" * 32)
    assert metrics.sample_sex(other_file) == "Unknown"
