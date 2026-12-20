"""Long reads' depth comes from their aligned bases, not records x read length.

#427: on ONT HG002, `inspect --detailed` reported chrY at 177x where samtools
coverage measured 28x. Each supplementary record carries the whole read,
soft-clipped, but aligns only part of it, and repetitive contigs hold many.
"""

import csv
import io
import json
import logging
import os
import random
import shutil
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache
from wgsextract_cli.core import sample_workspace
from wgsextract_cli.core.genotype_qc import AUTOSOMES, CHR_Y, warn_low_depth
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.main import main

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
_THIS_FILE = Path(__file__).resolve()

LENGTH = 200_000
READ = 2_000
# chr1: whole 2 kb reads every 100 bp, so 20x. chrY: a record every 125 bp
# aligning 250 bp of its 2 kb read (three in four supplementary), so 2x,
# though its records x read length make it 16x.
CHR1_STEP, CHRY_STEP, CHRY_ALIGNED = 100, 125, 250
# An unplaced contig with chrY's pattern, so also 2x.
UNPLACED, UNPLACED_LENGTH = "chrUn_KI270742v1", 50_000


def _write_indexed_fasta_direct(path: Path, seqs: dict[str, str]) -> Path:
    """Write a single-line-per-contig FASTA and exact matching .fai directly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    fai_lines: list[str] = []
    with path.open("wb") as stream:
        for name, seq in seqs.items():
            header = f">{name}\n".encode()
            body = seq.encode("ascii")
            stream.write(header)
            offset += len(header)
            fai_lines.append(
                f"{name}\t{len(body)}\t{offset}\t{len(body)}\t{len(body) + 1}\n"
            )
            stream.write(body)
            stream.write(b"\n")
            offset += len(body) + 1
    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8")
    return path


def _index_alignment(path: str | Path) -> None:
    if _pysam is not None:
        _pysam.index(str(path))
        return
    run_command(["samtools", "index", str(path)])


def _write_sorted_bam(
    bam_path: Path,
    lengths: dict[str, int],
    records: list[tuple[str, int, str, int, list[tuple[int, int]], str, str]],
    *,
    with_rg: bool = True,
) -> str:
    """Write coordinate-sorted records as an indexed BAM via pysam or samtools."""
    if _pysam is not None:
        header: dict[str, object] = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": c, "LN": n} for c, n in lengths.items()],
        }
        if with_rg:
            header["RG"] = [{"ID": "ont", "SM": "HG002", "PL": "ONT"}]
        contig_ids = {c: idx for idx, c in enumerate(lengths)}
        with _pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            for qname, flag, contig, pos0, cigar, seq, qual in records:
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = qname
                seg.flag = flag
                seg.reference_id = contig_ids[contig]
                seg.reference_start = pos0
                seg.mapping_quality = 60
                seg.cigartuples = cigar
                seg.query_sequence = seq
                seg.query_qualities = _pysam.qualitystring_to_array(qual)
                if with_rg:
                    seg.set_tag("RG", "ont")
                out.write(seg)
        _pysam.index(str(bam_path))
        return str(bam_path)
    sam_header = [
        "@HD\tVN:1.6\tSO:coordinate",
        *(f"@SQ\tSN:{c}\tLN:{n}" for c, n in lengths.items()),
    ]
    if with_rg:
        sam_header.append("@RG\tID:ont\tSM:HG002\tPL:ONT")
    op_map = {0: "M", 4: "S"}
    rg_suffix = "\tRG:Z:ont" if with_rg else ""
    sam_records = [
        f"{qname}\t{flag}\t{contig}\t{pos0 + 1}\t60\t"
        f"{''.join(f'{n}{op_map[op]}' for op, n in cigar)}\t*\t0\t0\t"
        f"{seq}\t{qual}{rg_suffix}"
        for qname, flag, contig, pos0, cigar, seq, qual in records
    ]
    return sam_to_bam(sam_header + sam_records, bam_path)


@pytest.fixture(scope="session")
def long_reads(tmp_path_factory):
    names = (
        "ref.fa",
        "ref.fa.fai",
        "ont.bam",
        "ont.bam.bai",
        "ont.cram",
        "ont.cram.crai",
    )

    def build(root: Path) -> None:
        rng = random.Random(427)
        lengths = {"chr1": LENGTH, "chrY": LENGTH, UNPLACED: UNPLACED_LENGTH}
        seqs = {c: "".join(rng.choices("ACGT", k=n)) for c, n in lengths.items()}
        ref = _write_indexed_fasta_direct(root / "ref.fa", seqs)
        qual = "5" * READ
        records: list[tuple[str, int, str, int, list[tuple[int, int]], str, str]] = []
        chr1_cigar = [(0, READ)]
        for i, pos in enumerate(range(1, LENGTH - READ + 2, CHR1_STEP)):
            seq = seqs["chr1"][pos - 1 : pos - 1 + READ]
            records.append((f"a{i}", 0, "chr1", pos - 1, chr1_cigar, seq, qual))
        clip = READ - CHRY_ALIGNED
        clip_pool = "".join(rng.choices("ACGT", k=clip * 8))
        clip_span = len(clip_pool) - clip
        chry_cigar = [(0, CHRY_ALIGNED), (4, clip)]
        for contig in ("chrY", UNPLACED):
            last = lengths[contig] - CHRY_ALIGNED + 2
            for i, pos in enumerate(range(1, last, CHRY_STEP)):
                aligned = seqs[contig][pos - 1 : pos - 1 + CHRY_ALIGNED]
                off = (i * 137) % clip_span
                seq = aligned + clip_pool[off : off + clip]
                flag = 0 if i % 4 == 0 else 2048
                records.append(
                    (f"{contig}.{i // 4}", flag, contig, pos - 1, chry_cigar, seq, qual)
                )
        bam = _write_sorted_bam(root / "ont.bam", lengths, records, with_rg=True)
        cram = str(root / "ont.cram")
        run_command(
            [
                "samtools",
                "view",
                "-C",
                "-T",
                str(ref),
                "--output-fmt-option",
                "seqs_per_slice=100",
                "-o",
                cram,
                bam,
            ]
        )
        _index_alignment(cram)

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "long-read-depth"),
        b"long-reads-ont-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=names,
        build=build,
    )
    return {
        "root": cached,
        "ref": str(cached / "ref.fa"),
        "bam": str(cached / "ont.bam"),
        "cram": str(cached / "ont.cram"),
    }


def _info_table(alignment: str, ref: str, outdir) -> dict[str, dict[str, str]]:
    out = io.StringIO()
    with redirect_stdout(out):
        main(
            [
                "inspect",
                "--detailed",
                "--csv",
                "--input",
                alignment,
                "--ref",
                ref,
                "--outdir",
                str(outdir),
            ]
        )
    rows = csv.DictReader(io.StringIO(out.getvalue()))
    return {row["Seq Name"]: row for row in rows}


@pytest.fixture(scope="session")
def _long_reads_info_cache(
    tmp_path_factory: pytest.TempPathFactory, long_reads: dict[str, object]
) -> tuple[dict[str, dict[str, str]], dict[str, object]]:
    """Run ``inspect --detailed --csv`` once on the read-only ``long_reads`` BAM."""

    def build(root: Path) -> None:
        table = _info_table(str(long_reads["bam"]), str(long_reads["ref"]), root)
        (root / "table.json").write_text(json.dumps(table), encoding="utf-8")

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "long-read-depth"),
        b"long-reads-info-v1",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=("table.json", "manifests/ont.bam.wgse_info.json"),
        build=build,
    )
    table = json.loads((cached / "table.json").read_text(encoding="utf-8"))
    manifest = json.loads(
        (cached / "manifests" / "ont.bam.wgse_info.json").read_text(encoding="utf-8")
    )
    return table, manifest


@needs_htslib
def test_info_reports_long_reads_aligned_depth_not_record_count(
    _long_reads_info_cache,
):
    table, cache = _long_reads_info_cache
    assert float(table["chrY"]["Map ARD"]) == pytest.approx(2, abs=0.5)
    assert float(table["chr1"]["Map ARD"]) == pytest.approx(20, rel=0.05)
    # The cached table is what the callers' low-coverage check reads.
    assert str(cache["depth_method"]).startswith("depth of sampled")


@needs_htslib
def test_unplaced_contigs_are_sampled_too(_long_reads_info_cache):
    # #440 review: unplaced contigs kept records x read length in Other.
    table, _ = _long_reads_info_cache
    assert float(table["Other"]["Map ARD"]) == pytest.approx(2, abs=0.5)


@needs_htslib
def test_depth_unsampled_without_an_index_is_measured_once_indexed(
    long_reads, tmp_path
):
    # #440 review: an unindexed BAM's inflated chrY depth was cached as
    # current, so adding the index didn't correct it.
    bam = tmp_path / "noindex.bam"
    shutil.copyfile(long_reads["bam"], bam)
    table = _info_table(str(bam), long_reads["ref"], tmp_path)
    assert float(table["chrY"]["Map ARD"]) > 10
    _index_alignment(bam)
    table = _info_table(str(bam), long_reads["ref"], tmp_path)
    assert float(table["chrY"]["Map ARD"]) == pytest.approx(2, abs=0.5)


def _cache_reused(alignment: str, ref: str, outdir) -> bool:
    """Whether `inspect --detailed` reused the cache an earlier run saved,
    rather than reading the alignment again."""
    cache = outdir / "manifests" / f"{os.path.basename(alignment)}.wgse_info.json"
    # In 2001, and a whole second, which every filesystem's clock can hold.
    old = 1_000_000_000 * 10**9
    os.utime(cache, ns=(old, old))
    _info_table(alignment, ref, outdir)
    return cache.stat().st_mtime_ns == old


@needs_htslib
def test_unaligned_long_reads_detailed_info_is_reused(tmp_path):
    # #440 review: a basecaller's unaligned BAM has no contigs to sample, so
    # its depth was never cached and every `inspect --detailed` reread the file.
    rng = random.Random(1)
    qual = "5" * READ
    bam = str(tmp_path / "unaligned.bam")
    if _pysam is not None:
        header = {
            "HD": {"VN": "1.6"},
            "RG": [{"ID": "ont", "SM": "HG002", "PL": "ONT"}],
        }
        quals = _pysam.qualitystring_to_array(qual)
        with _pysam.AlignmentFile(bam, "wb", header=header) as out:
            for i in range(50):
                seg = _pysam.AlignedSegment(out.header)
                seg.query_name = f"r{i}"
                seg.flag = 4
                seg.query_sequence = "".join(rng.choices("ACGT", k=READ))
                seg.query_qualities = quals
                seg.set_tag("RG", "ont")
                out.write(seg)
    else:
        records = [
            f"r{i}\t4\t*\t0\t0\t*\t*\t0\t0\t"
            f"{''.join(rng.choices('ACGT', k=READ))}\t{qual}\tRG:Z:ont"
            for i in range(50)
        ]
        sam = tmp_path / "unaligned.sam"
        sam.write_text(
            "\n".join(["@HD\tVN:1.6", "@RG\tID:ont\tSM:HG002\tPL:ONT"] + records)
            + "\n",
            encoding="utf-8",
        )
        run_command(["samtools", "view", "-b", "-o", bam, str(sam)])
    ref = _write_indexed_fasta_direct(tmp_path / "ref.fa", {"chr1": "ACGT" * 1000})
    _info_table(bam, str(ref), tmp_path)
    assert _cache_reused(bam, str(ref), tmp_path)


@needs_htslib
def test_unindexed_long_reads_detailed_info_is_reused_until_indexed(
    long_reads, tmp_path
):
    # #440 review: without an index the depth can't be sampled, so it was never
    # cached and every `inspect --detailed` reread the whole file for idxstats.
    bam = tmp_path / "noindex.bam"
    shutil.copyfile(long_reads["bam"], bam)
    _info_table(str(bam), long_reads["ref"], tmp_path)
    assert _cache_reused(str(bam), long_reads["ref"], tmp_path)
    _index_alignment(bam)
    assert not _cache_reused(str(bam), long_reads["ref"], tmp_path)


@needs_htslib
@pytest.mark.parametrize("fmt", ["bam", "cram"])
def test_low_coverage_check_catches_shallow_long_read_chrY(
    long_reads, tmp_path, caplog, fmt
):
    alignment = long_reads["bam"] if fmt == "bam" else long_reads["cram"]
    caplog.set_level(logging.INFO)
    depths = warn_low_depth(
        alignment, {AUTOSOMES, CHR_Y}, outdir=str(tmp_path), ref=long_reads["ref"]
    )
    assert depths is not None
    assert depths[CHR_Y] == pytest.approx(2, abs=0.5)
    assert depths[AUTOSOMES] == pytest.approx(20, rel=0.05)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert [r.getMessage().split(" depth")[0].split()[-1] for r in warnings] == [CHR_Y]


@needs_htslib
def test_multi_reference_cram_samples_only_the_contigs_its_index_lists(tmp_path):
    # #339: a merged ONT chr20 CRAM, written in multi-reference containers,
    # was sampled across every autosome, leaving chr20 about 20 of the 1,000
    # windows; its combined depth came out 45x where its two runs summed 51x.
    # Here chr2's reads cover the middle half of every 20 kb, so its few
    # windows on a mostly unread genome land where coverage is twice the mean.
    rng = random.Random(339)
    lengths = {"chr1": 20_000_000, "chr2": LENGTH}
    # chr1 has no reads; only its 20 Mb length matters for window allocation.
    seqs = {
        "chr1": "ACGT" * (lengths["chr1"] // 4),
        "chr2": "".join(rng.choices("ACGT", k=LENGTH)),
    }
    ref = str(_write_indexed_fasta_direct(tmp_path / "ref.fa", seqs))
    starts = [
        block + offset
        for block in range(0, LENGTH, 20_000)
        for offset in range(5_000, 13_001, 50)
    ]
    qual = "5" * READ
    cigar = [(0, READ)]
    records = [
        (f"a{i}", 0, "chr2", pos, cigar, seqs["chr2"][pos : pos + READ], qual)
        for i, pos in enumerate(starts)
    ]
    bam = _write_sorted_bam(tmp_path / "chr2.bam", lengths, records, with_rg=False)
    cram = str(tmp_path / "chr2.cram")
    run_command(
        [
            "samtools",
            "view",
            "-C",
            "-T",
            ref,
            "-o",
            cram,
            "--output-fmt-option",
            "multi_seq_per_slice=1",
            bam,
        ]
    )
    _index_alignment(cram)
    # The depth an earlier version measured and recorded is measured again.
    fact = '[detected."chr2.cram".target_depths'
    (tmp_path / sample_workspace.WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n'
        f'[detected."chr2.cram"]\n'
        f'fingerprint = "{sample_workspace.file_fingerprint(cram)}"\n'
        f'{fact}]\nmethod = "sampled read depth"\nconfidence = "high"\n'
        'version = 2\nby = "wgsextract 0.1"\nat = "2020-01-01T00:00:00+00:00"\n'
        f"{fact}.value]\nautosomes = 40.0\nchrX = 0.0\nchrY = 0.0\nmtDNA = 0.0\n",
        encoding="utf-8",
        newline="\n",
    )
    depths = warn_low_depth(cram, {AUTOSOMES}, outdir=str(tmp_path), ref=ref)
    assert depths is not None
    assert depths[AUTOSOMES] == pytest.approx(len(starts) * READ / LENGTH, rel=0.05)
