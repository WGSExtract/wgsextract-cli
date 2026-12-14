"""Disposable call-to-annotation handoffs in the alignment microarray path."""

import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import (
    expose_tool_fakes,
    python_tool,
    require_bare_name_fakes,
)
from tests.htslib_helpers import needs_htslib
from tests.microarray_helpers import kit_text
from tests.test_microarray_simulation import _deep_bam, _records
from tests.test_microarray_simulation import (
    _synthetic_templates_only as _synthetic_templates_only,
)
from tests.test_microarray_simulation import library as library
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import run_command

pytestmark = needs_htslib


@pytest.mark.parametrize("kind", ["bam", "cram"])
def test_1125_streamed_deep_calls_keep_text_quality_and_outputs(
    tmp_path, library, kind
):
    fasta, seqs = library
    source = _deep_bam(tmp_path / "deep.bam", seqs)
    if kind == "cram":
        cram = tmp_path / "deep.cram"
        run_command(["samtools", "view", "-C", "-T", fasta, "-o", cram, source])
        run_command(["samtools", "index", cram])
        source = str(cram)
        run_wgsextract("sample", "set", "--input", source, "--sex", "Male")

    serial, parallel = tmp_path / "serial", tmp_path / "parallel"
    params = api.MicroarrayParams(
        input=Path(source),
        ref=Path(fasta),
        outdir=parallel,
        formats="23andme_v3,ftdna_v2",
        threads=2,
        parallel=True,
        min_gq=1,
        call_reasons=True,
    )
    api.microarray.generate(replace(params, outdir=serial, parallel=False))
    api.microarray.generate(params)

    assert _records(parallel) == _records(serial)
    # Serial has a separately retained annotated VCF; the parallel combined
    # VCF is annotated already, and it must still be kept and indexed.
    combined = parallel / "deep_combined.vcf.gz"
    assert {path.name for path in parallel.glob("*.vcf.gz*")} == {
        combined.name,
        combined.name + ".tbi",
    }
    indexed = run_command(
        ["bcftools", "view", "-H", "-r", "chrX:1000", combined], capture_output=True
    ).stdout
    assert indexed.strip() == _records(serial)[1]
    for suffix in (
        "CombinedKit.txt",
        "23andMe_V3.zip",
        "FTDNA_V2.zip",
        "CombinedKit_reasons.tsv",
    ):
        name = f"deep_{suffix}"
        assert kit_text(parallel / name) == kit_text(serial / name)
    receipt = parallel / "deep_CombinedKit.txt.inputs.json"
    assert receipt.is_file()
    before = combined.stat().st_mtime_ns
    result = api.microarray.generate(params)
    assert combined.stat().st_mtime_ns == before
    assert any(o.role == "combined_kit" and o.metrics["reused"] for o in result.outputs)


def test_1125_cancel_while_annotating_reaps_the_call_and_annotation(
    tmp_path, library, monkeypatch
):
    require_bare_name_fakes()
    fasta, seqs = library
    source = _deep_bam(tmp_path / "deep.bam", seqs)
    bcftools = shutil.which("bcftools")
    pids = tmp_path / "running"
    pids.mkdir()
    bindir = tmp_path / "slow-tools"
    python_tool(
        bindir, "bcftools",
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        f"pids = Path({str(pids)!r})\n"
        "if args[0] == 'call':\n"
        "    (pids / f'call-{os.getpid()}').touch()\n"
        f"    subprocess.run([{bcftools!r}, *args], check=True)\n"
        "    time.sleep(120)\n"  # keep the writer end open after the real call
        "if args[0] == 'annotate' and '-a' in args and sys.stdin.buffer.read(1):\n"
        "    (pids / f'annotate-{os.getpid()}').touch()\n"
        "    time.sleep(120)\n"
        f"os.execv({bcftools!r}, [{bcftools!r}, *args])\n",
    )  # fmt: skip
    expose_tool_fakes(monkeypatch, bindir, "bcftools")
    clear_tool_caches()
    out = tmp_path / "kits"
    token = api.CancelToken()
    params = api.MicroarrayParams(
        input=Path(source), ref=Path(fasta), outdir=out,
        formats="23andme_v3", threads=2, parallel=True,
    )  # fmt: skip
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api.microarray.generate, params, cancel=token, check=False)
        try:
            deadline = time.monotonic() + 30
            while (
                not list(pids.glob("annotate-*"))
                and not future.done()
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            started = list(pids.glob("annotate-*"))
            assert started, (
                future.result(timeout=0)
                if future.done()
                else "annotation did not start"
            )
            writers = [int(path.name.split("-")[-1]) for path in pids.glob("call-*")]
            assert writers and all(psutil.pid_exists(pid) for pid in writers)
        finally:
            token.cancel()
        result = future.result(timeout=15)
    assert (result.status, result.exit_code) == ("cancelled", 130)
    annotators = [int(path.name.split("-")[-1]) for path in pids.glob("annotate-*")]
    assert all(not psutil.pid_exists(pid) for pid in writers + annotators)
    assert not list(out.glob("*_combined.vcf.gz*"))
    assert not list(out.glob("*_CombinedKit.txt"))


def test_2642_deep_recall_splices_all_deep_contigs_including_first(tmp_path, library):
    import gzip

    from wgsextract_cli.commands._microarray import vcf as mv

    fasta, seqs = library
    source = _deep_bam(tmp_path / "deep.bam", seqs)
    work = tmp_path / "recall"
    work.mkdir()
    ref_tab = tmp_path / "targets.tab"
    ref_tab.write_text(
        "chr1\t1000\trsHet\nchrX\t1000\trsX\nchrM\t1000\trsMT\n",
        encoding="utf-8",
        newline="\n",
    )
    run_command(["bgzip", "-f", str(ref_tab)])
    ref_tab_gz = f"{ref_tab}.gz"
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", ref_tab_gz])

    # Compare against a single-stream call using the same ploidy_args=[].
    serial_vcf = str(work / "serial.vcf.gz")
    mv._call_annotated(
        ["-r", "chr1,chrX,chrM"],
        ref_tab_gz,
        serial_vcf,
        "Serial baseline for deep recall",
        ref_fasta=fasta,
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=source,
        mpileup_args=[*mv.MPILEUP_ARGS, "-a", "FORMAT/DP"],
        call_format_args=["-f", "GQ"],
    )
    with gzip.open(serial_vcf, "rt", encoding="utf-8") as fh:
        serial_records = [line.rstrip("\n") for line in fh if not line.startswith("#")]

    chunks: dict[str, str] = {}
    deep: dict[str, int] = {}
    for chrom in ("chr1", "chrX", "chrM"):
        path, last_pos = mv.process_chrom(
            chrom,
            ref_tab_gz,
            str(work),
            fasta,
            ref_tab_gz,
            [],
            source,
            [*mv.MPILEUP_ARGS, "-a", "FORMAT/DP"],
            ["-f", "GQ"],
        )
        chunks[chrom] = path
        deep[chrom] = last_pos

    # Corrupt chr1's deep record DP in the worker chunk: full replay must
    # splice ALL deep contigs, including the first deep contig (chr1).
    with gzip.open(chunks["chr1"], "rt", encoding="utf-8") as fh:
        bad = fh.read().replace("DP=", "DP=99", 1)
    bad_plain = work / "chr1_bad.vcf"
    bad_plain.write_text(bad, encoding="utf-8", newline="\n")
    run_command(["bgzip", "-f", str(bad_plain)])
    shutil.move(f"{bad_plain}.gz", chunks["chr1"])

    mv._recall_deep_contigs(
        deep,
        chunks,
        str(work),
        ref_fasta=fasta,
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=source,
        mpileup_args=[*mv.MPILEUP_ARGS, "-a", "FORMAT/DP"],
        call_format_args=["-f", "GQ"],
        workers=2,
        threads="4",
    )
    # Assert exact record equality for EVERY contig, including chr1.
    for chrom, expected in zip(("chr1", "chrX", "chrM"), serial_records, strict=True):
        with gzip.open(chunks[chrom], "rt", encoding="utf-8") as fh:
            body = [line.rstrip("\n") for line in fh if not line.startswith("#")]
        assert body == [expected]


def test_2642_deep_recall_matches_serial_across_capped_boundary_pileup(tmp_path):
    import gzip

    from wgsextract_cli.commands._microarray import vcf as mv

    seq = "A" * 25_000
    fasta = tmp_path / "boundary.fa"
    fasta.write_text(f">chr1\n{seq}\n>chr2\n{seq}\n", encoding="utf-8", newline="\n")
    run_command(["samtools", "faidx", str(fasta)])

    # chr1 has a deep site at 1,000 so chr2 is the SECOND deep contig.
    # On chr2, short reads at 9,100..9,500 saturate mpileup's pileup cap before
    # a 10 kb lead-in boundary (10,000) and drop long G-bearing reads spanning
    # 9,200..20,100. Staggered A reads at 19,950..19,970 push DP > 255 at
    # target 20,000, yielding identical DP (269) with different bases/PLs if
    # replay started at 10,000 instead of base 1.
    sam_lines = [
        "@HD\tVN:1.6\tSO:coordinate\n",
        "@SQ\tSN:chr1\tLN:25000\n",
        "@SQ\tSN:chr2\tLN:25000\n",
    ]
    for pos in range(950, 1000):
        for j in range(8):
            sam_lines.append(
                f"c1_{pos}_{j}\t0\tchr1\t{pos}\t60\t100M\t*\t0\t0\t"
                + "A" * 100
                + "\t"
                + "I" * 100
                + "\n"
            )
    for i in range(500):
        sam_lines.append(
            f"s_{i}\t0\tchr2\t{9100 + i % 50}\t60\t400M\t*\t0\t0\t"
            + "A" * 400
            + "\t"
            + "I" * 400
            + "\n"
        )
    long_seq = "A" * (20_000 - 9200) + "G" + "A" * 99
    long_qual = "I" * len(long_seq)
    for i in range(100):
        sam_lines.append(
            f"l_{i}\t0\tchr2\t9200\t60\t{len(long_seq)}M\t*\t0\t0\t"
            f"{long_seq}\t{long_qual}\n"
        )
    for i in range(260):
        sam_lines.append(
            f"t0_{i}\t0\tchr2\t19950\t60\t100M\t*\t0\t0\t"
            + "A" * 100
            + "\t"
            + "I" * 100
            + "\n"
        )
    for pos in range(19_951, 19_970):
        for j in range(2):
            sam_lines.append(
                f"t1_{pos}_{j}\t0\tchr2\t{pos}\t60\t100M\t*\t0\t0\t"
                + "A" * 100
                + "\t"
                + "I" * 100
                + "\n"
            )
    sam = tmp_path / "boundary.sam"
    sam.write_text("".join(sam_lines), encoding="utf-8", newline="\n")
    bam = tmp_path / "boundary.bam"
    run_command(["samtools", "sort", "-o", str(bam), str(sam)])
    run_command(["samtools", "index", str(bam)])

    ref_tab = tmp_path / "targets.tab"
    ref_tab.write_text(
        "chr1\t1000\trs1\nchr2\t9300\trsEarly\nchr2\t20000\trsDeep\n",
        encoding="utf-8",
        newline="\n",
    )
    run_command(["bgzip", "-f", str(ref_tab)])
    ref_tab_gz = f"{ref_tab}.gz"
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", ref_tab_gz])

    work = tmp_path / "work"
    work.mkdir()
    serial_vcf = str(work / "serial.vcf.gz")
    mv._call_annotated(
        ["-r", "chr1,chr2"],
        ref_tab_gz,
        serial_vcf,
        "Serial baseline for boundary-spanning pileup",
        ref_fasta=str(fasta),
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=str(bam),
        mpileup_args=mv.MPILEUP_ARGS,
        call_format_args=[],
    )
    with gzip.open(serial_vcf, "rt", encoding="utf-8") as fh:
        serial_records = [line.rstrip("\n") for line in fh if not line.startswith("#")]

    # Confirm the fixture actually produces a different call on a 10 kb window
    # despite matching INFO/DP at chr2:20000.
    window_vcf = str(work / "window.vcf.gz")
    mv._call_annotated(
        ["-r", "chr1:1-1000,chr2:10000-20000"],
        ref_tab_gz,
        window_vcf,
        "Windowed check",
        ref_fasta=str(fasta),
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=str(bam),
        mpileup_args=mv.MPILEUP_ARGS,
        call_format_args=[],
    )
    with gzip.open(window_vcf, "rt", encoding="utf-8") as fh:
        window_deep = [line.rstrip("\n") for line in fh if not line.startswith("#")][-1]
    assert window_deep != serial_records[-1]

    # Parallel per-contig call + _recall_deep_contigs must match serial exactly.
    chunks: dict[str, str] = {}
    deep: dict[str, int] = {}
    for chrom in ("chr1", "chr2"):
        path, last_pos = mv.process_chrom(
            chrom,
            ref_tab_gz,
            str(work),
            str(fasta),
            ref_tab_gz,
            [],
            str(bam),
            mv.MPILEUP_ARGS,
            [],
        )
        chunks[chrom] = path
        if last_pos:
            deep[chrom] = last_pos
    assert set(deep) == {"chr1", "chr2"}

    mv._recall_deep_contigs(
        deep,
        chunks,
        str(work),
        ref_fasta=str(fasta),
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=str(bam),
        mpileup_args=mv.MPILEUP_ARGS,
        call_format_args=[],
        workers=2,
        threads="4",
    )
    parallel_records: list[str] = []
    for chrom in ("chr1", "chr2"):
        with gzip.open(chunks[chrom], "rt", encoding="utf-8") as fh:
            parallel_records.extend(
                line.rstrip("\n") for line in fh if not line.startswith("#")
            )
    assert parallel_records == serial_records
