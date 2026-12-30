"""Disposable call-to-annotation handoffs in the alignment microarray path."""

import logging
import shlex
import shutil
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from tests.cli_helpers import run_wgsextract
from tests.fake_tool_launchers import (
    expose_tool_fakes,
    require_bare_name_fakes,
)
from tests.htslib_helpers import needs_htslib
from tests.microarray_helpers import kit_text
from tests.test_microarray_simulation import _deep_bam, _records
from tests.test_microarray_simulation import (
    _synthetic_templates_only as _synthetic_templates_only,
)
from tests.test_microarray_simulation import library as library
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.execution_context import ContextThreadPoolExecutor
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

try:
    import pysam
except ImportError:
    pysam = None  # type: ignore[assignment]

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


@pytest.fixture(scope="module")
def _deep_bam_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "microarray-streaming-deep-bam")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _copy_deep_bam(cache_dir: Path, dest_dir: Path, seqs: dict[str, str]) -> str:
    """Build deep.bam once per run and copy it into an isolated test directory."""
    cached_bam = cache_dir / "deep.bam"
    cached_bai = cache_dir / "deep.bam.bai"
    cached_toml = cache_dir / "wgsextract.sample.toml"
    ready_marker = cache_dir / ".deep_bam.ready"
    if not ready_marker.is_file():
        with build_lock(str(cache_dir / ".deep_bam.lock")):
            if not ready_marker.is_file():
                stage = cache_dir / f".stage-{time.monotonic_ns()}"
                stage.mkdir(parents=True, exist_ok=True)
                try:
                    _deep_bam(stage / "deep.bam", seqs)
                    (stage / "deep.bam").replace(cached_bam)
                    (stage / "deep.bam.bai").replace(cached_bai)
                    (stage / "wgsextract.sample.toml").replace(cached_toml)
                    ready_marker.write_bytes(b"ok\n")
                finally:
                    shutil.rmtree(stage, ignore_errors=True)
    dest_bam = dest_dir / "deep.bam"
    shutil.copy2(cached_bam, dest_bam)
    shutil.copy2(cached_bai, dest_dir / "deep.bam.bai")
    shutil.copy2(cached_toml, dest_dir / "wgsextract.sample.toml")
    return str(dest_bam)


def _bgzip_and_tabix_sites(path: Path, body: bytes) -> str:
    path.write_bytes(body)
    gz = f"{path}.gz"
    if pysam is not None:
        pysam.tabix_compress(str(path), gz, force=True)
        pysam.tabix_index(gz, force=True, seq_col=0, start_col=1, end_col=1)
        return gz
    run_command(["bgzip", "-f", str(path)])
    run_command(["tabix", "-f", "-s", "1", "-b", "2", "-e", "2", gz])
    return gz


def _bgzip_file(plain: Path, dest_gz: str) -> None:
    if pysam is not None:
        pysam.tabix_compress(str(plain), dest_gz, force=True)
        return
    run_command(["bgzip", "-f", str(plain)])
    shutil.move(f"{plain}.gz", dest_gz)


def _faidx(fasta: Path) -> None:
    if pysam is not None:
        pysam.faidx(str(fasta))
        return
    run_command(["samtools", "faidx", str(fasta)])


def _write_boundary_bam(tmp_path: Path, long_seq: str) -> Path:
    bam = tmp_path / "boundary.bam"
    if pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [
                {"SN": "chr1", "LN": 25_000},
                {"SN": "chr2", "LN": 25_000},
            ],
        }
        q100 = pysam.qualitystring_to_array("I" * 100)
        q400 = pysam.qualitystring_to_array("I" * 400)
        qlong = pysam.qualitystring_to_array("I" * len(long_seq))
        a100 = "A" * 100
        a400 = "A" * 400
        with pysam.AlignmentFile(str(bam), "wb", header=header) as out_bam:

            def _write_read(
                qname: str, tid: int, pos0: int, read_seq: str, quals: object
            ) -> None:
                rec = pysam.AlignedSegment(out_bam.header)
                rec.query_name = qname
                rec.flag = 0
                rec.reference_id = tid
                rec.reference_start = pos0
                rec.mapping_quality = 60
                rec.cigar = [(0, len(read_seq))]
                rec.query_sequence = read_seq
                rec.query_qualities = quals  # type: ignore[assignment]
                out_bam.write(rec)

            for pos in range(950, 1000):
                for j in range(8):
                    _write_read(f"c1_{pos}_{j}", 0, pos - 1, a100, q100)
            for offset in range(50):
                pos0 = 9100 + offset - 1
                for k in range(10):
                    i = k * 50 + offset
                    _write_read(f"s_{i}", 1, pos0, a400, q400)
            for i in range(100):
                _write_read(f"l_{i}", 1, 9200 - 1, long_seq, qlong)
            for i in range(260):
                _write_read(f"t0_{i}", 1, 19_950 - 1, a100, q100)
            for pos in range(19_951, 19_970):
                for j in range(2):
                    _write_read(f"t1_{pos}_{j}", 1, pos - 1, a100, q100)
        pysam.index(str(bam))
        return bam

    long_qual = "I" * len(long_seq)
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
    sam.write_bytes("".join(sam_lines).encode("ascii"))
    run_command(["samtools", "sort", "-o", str(bam), str(sam)])
    run_command(["samtools", "index", str(bam)])
    return bam


@pytest.mark.parametrize("kind", ["bam", "cram"])
def test_1125_streamed_deep_calls_keep_text_quality_and_outputs(
    tmp_path, library, _deep_bam_cache, kind
):
    fasta, seqs = library
    source = _copy_deep_bam(_deep_bam_cache, tmp_path, seqs)
    if kind == "cram":
        cram = tmp_path / "deep.cram"
        run_command(["samtools", "view", "-C", "-T", fasta, "-o", cram, source])
        run_command(["samtools", "index", cram])
        source = str(cram)
        run_wgsextract("library", "facts", "set", "--input", source, "--sex", "Male")

    serial, parallel = tmp_path / "serial", tmp_path / "parallel"
    params = api.MicroarrayMakeParams(
        input=Path(source),
        ref=Path(fasta),
        outdir=parallel,
        formats="23andme_v3,ftdna_v2",
        threads=2,
        parallel=True,
        min_gq=1,
        call_reasons=True,
    )
    serial_params = replace(params, outdir=serial, parallel=False)
    with ContextThreadPoolExecutor(max_workers=2) as pool:
        f_serial = pool.submit(api.microarray.make, serial_params)
        f_parallel = pool.submit(api.microarray.make, params)
        f_serial.result()
        f_parallel.result()

    serial_records = _records(serial)
    assert _records(parallel) == serial_records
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
    assert indexed.strip() == serial_records[1]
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
    result = api.microarray.make(params)
    assert combined.stat().st_mtime_ns == before
    assert any(o.role == "combined_kit" and o.metrics["reused"] for o in result.outputs)


def test_short_ram_calls_fewer_microarray_contigs_at_once(
    tmp_path, library, _deep_bam_cache, ram, caplog
):
    caplog.set_level(logging.INFO)
    fasta, seqs = library
    source = _copy_deep_bam(_deep_bam_cache, tmp_path, seqs)

    def make(name: str) -> list[str]:
        params = api.MicroarrayMakeParams(
            input=Path(source), ref=Path(fasta), outdir=tmp_path / name,
            formats="23andme_v3", threads=2, parallel=True, min_gq=1,
        )  # fmt: skip
        api.microarray.make(params)
        return _records(tmp_path / name)

    ram(16 * 1024**3)
    roomy = make("roomy")
    assert "in parallel with 2 workers" in caplog.text
    caplog.clear()
    ram(16 * 1024**3, 700 * 1024**2)
    assert make("short") == roomy
    assert "in parallel with 1 workers" in caplog.text


def test_1125_cancel_while_annotating_reaps_the_call_and_annotation(
    tmp_path, library, _deep_bam_cache, monkeypatch
):
    require_bare_name_fakes()
    fasta, seqs = library
    source = _copy_deep_bam(_deep_bam_cache, tmp_path, seqs)
    bcftools = shutil.which("bcftools")
    assert bcftools is not None
    pids = tmp_path / "running"
    pids.mkdir()
    bindir = tmp_path / "slow-tools"
    bindir.mkdir(parents=True, exist_ok=True)
    fake_bcftools = bindir / "bcftools"
    fake_bcftools.write_bytes(
        (
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "$#" -lt 1 ]; then exit 2; fi\n'
            f"REAL={shlex.quote(bcftools)}\n"
            f"PIDS={shlex.quote(str(pids))}\n"
            'sub="$1"\n'
            'if [ "$sub" = "call" ]; then\n'
            '  : > "$PIDS/call-$$"\n'
            '  "$REAL" "$@"\n'
            "  exec sleep 120\n"
            "fi\n"
            'if [ "$sub" = "annotate" ]; then\n'
            '  ann_file=""\n'
            "  pos_count=0\n"
            "  stdin_pos=0\n"
            "  a_count=0\n"
            '  expect=""\n'
            "  first=1\n"
            '  for arg in "$@"; do\n'
            '    if [ "$first" -eq 1 ]; then first=0; continue; fi\n'
            '    if [ -n "$expect" ]; then\n'
            '      if [ -z "$arg" ]; then exit 2; fi\n'
            '      if [ "$expect" = "a" ]; then ann_file="$arg"; fi\n'
            '      expect=""\n'
            "      continue\n"
            "    fi\n"
            '    case "$arg" in\n'
            "      --threads|-@|-c|-o)\n"
            '        expect="val"\n'
            "        ;;\n"
            "      -a)\n"
            '        if [ "$a_count" -ne 0 ]; then exit 2; fi\n'
            "        a_count=1\n"
            '        expect="a"\n'
            "        ;;\n"
            "      -Oz|-Ov|-Ob|-Ou)\n"
            "        ;;\n"
            "      -)\n"
            '        if [ "$pos_count" -ge 1 ]; then exit 2; fi\n'
            "        pos_count=1\n"
            "        stdin_pos=1\n"
            "        ;;\n"
            "      -*)\n"
            "        exit 2\n"
            "        ;;\n"
            "      *)\n"
            '        if [ "$pos_count" -ge 1 ]; then exit 2; fi\n'
            "        pos_count=1\n"
            "        ;;\n"
            "    esac\n"
            "  done\n"
            '  if [ -n "$expect" ] || [ "$a_count" -ne 1 ] || [ ! -f "$ann_file" ]; then exit 2; fi\n'
            '  if [ "$pos_count" -eq 0 ] || [ "$stdin_pos" -eq 1 ]; then\n'
            '    if [ -n "$(dd bs=1 count=1 2>/dev/null | od -An -tx1 | tr -d " \\n")" ]; then\n'
            '      : > "$PIDS/annotate-$$"\n'
            "      exec sleep 120\n"
            "    fi\n"
            "  fi\n"
            "fi\n"
            'exec "$REAL" "$@"\n'
        ).encode()
    )
    fake_bcftools.chmod(fake_bcftools.stat().st_mode | stat.S_IXUSR)
    expose_tool_fakes(monkeypatch, bindir, "bcftools")
    clear_tool_caches()
    out = tmp_path / "kits"
    token = api.CancelToken()
    params = api.MicroarrayMakeParams(
        input=Path(source), ref=Path(fasta), outdir=out,
        formats="23andme_v3", threads=2, parallel=True,
    )  # fmt: skip
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api.microarray.make, params, cancel=token, check=False)
        try:
            deadline = time.monotonic() + 30
            while (
                not list(pids.glob("annotate-*"))
                and not future.done()
                and time.monotonic() < deadline
            ):
                time.sleep(0.005)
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


def test_2642_deep_recall_splices_all_deep_contigs_including_first(
    tmp_path, library, _deep_bam_cache
):
    import gzip

    from wgsextract_cli.commands.microarray import vcf as mv

    fasta, seqs = library
    source = _copy_deep_bam(_deep_bam_cache, tmp_path, seqs)
    work = tmp_path / "recall"
    work.mkdir()
    ref_tab_gz = _bgzip_and_tabix_sites(
        tmp_path / "targets.tab",
        b"chr1\t1000\trsHet\nchrX\t1000\trsX\nchrM\t1000\trsMT\n",
    )

    # Compare against a single-stream call using the same ploidy_args=[].
    serial_vcf = str(work / "serial.vcf.gz")
    mpileup_args = [*mv.MPILEUP_ARGS, "-a", "FORMAT/DP"]
    chunks: dict[str, str] = {}
    deep: dict[str, int] = {}
    with ContextThreadPoolExecutor(max_workers=4) as pool:
        serial_future = pool.submit(
            mv._call_annotated,
            ["-r", "chr1,chrX,chrM"],
            ref_tab_gz,
            serial_vcf,
            "Serial baseline for deep recall",
            ref_fasta=fasta,
            ref_vcf_tab=ref_tab_gz,
            ploidy_args=[],
            input_path=source,
            mpileup_args=mpileup_args,
            call_format_args=["-f", "GQ"],
        )
        chrom_futures = {
            chrom: pool.submit(
                mv.process_chrom,
                chrom,
                ref_tab_gz,
                str(work),
                fasta,
                ref_tab_gz,
                [],
                source,
                mpileup_args,
                ["-f", "GQ"],
            )
            for chrom in ("chr1", "chrX", "chrM")
        }
        serial_future.result()
        for chrom, fut in chrom_futures.items():
            path, last_pos = fut.result()
            chunks[chrom] = path
            deep[chrom] = last_pos
    with gzip.open(serial_vcf, "rt", encoding="utf-8") as fh:
        serial_records = [line.rstrip("\n") for line in fh if not line.startswith("#")]

    # Corrupt chr1's deep record DP in the worker chunk: full replay must
    # splice ALL deep contigs, including the first deep contig (chr1).
    with gzip.open(chunks["chr1"], "rt", encoding="utf-8") as fh:
        bad = fh.read().replace("DP=", "DP=99", 1)
    bad_plain = work / "chr1_bad.vcf"
    bad_plain.write_bytes(bad.encode())
    _bgzip_file(bad_plain, chunks["chr1"])

    mv._recall_deep_contigs(
        deep,
        chunks,
        str(work),
        ref_fasta=fasta,
        ref_vcf_tab=ref_tab_gz,
        ploidy_args=[],
        input_path=source,
        mpileup_args=mpileup_args,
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

    from wgsextract_cli.commands.microarray import vcf as mv

    seq = "A" * 25_000
    fasta = tmp_path / "boundary.fa"
    fasta.write_bytes(f">chr1\n{seq}\n>chr2\n{seq}\n".encode("ascii"))
    _faidx(fasta)

    # chr1 has a deep site at 1,000 so chr2 is the SECOND deep contig.
    # On chr2, short reads at 9,100..9,500 saturate mpileup's pileup cap before
    # a 10 kb lead-in boundary (10,000) and drop long G-bearing reads spanning
    # 9,200..20,100. Staggered A reads at 19,950..19,970 push DP > 255 at
    # target 20,000, yielding identical DP (269) with different bases/PLs if
    # replay started at 10,000 instead of base 1.
    long_seq = "A" * (20_000 - 9200) + "G" + "A" * 99
    bam = _write_boundary_bam(tmp_path, long_seq)

    ref_tab_gz = _bgzip_and_tabix_sites(
        tmp_path / "targets.tab",
        b"chr1\t1000\trs1\nchr2\t9300\trsEarly\nchr2\t20000\trsDeep\n",
    )

    work = tmp_path / "work"
    work.mkdir()
    serial_vcf = str(work / "serial.vcf.gz")
    window_vcf = str(work / "window.vcf.gz")
    chunks: dict[str, str] = {}
    deep: dict[str, int] = {}
    with ContextThreadPoolExecutor(max_workers=4) as pool:
        serial_future = pool.submit(
            mv._call_annotated,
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
        # Confirm the fixture actually produces a different call on a 10 kb window
        # despite matching INFO/DP at chr2:20000.
        window_future = pool.submit(
            mv._call_annotated,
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
        chrom_futures = {
            chrom: pool.submit(
                mv.process_chrom,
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
            for chrom in ("chr1", "chr2")
        }
        serial_future.result()
        window_future.result()
        for chrom, fut in chrom_futures.items():
            path, last_pos = fut.result()
            chunks[chrom] = path
            if last_pos:
                deep[chrom] = last_pos

    with gzip.open(serial_vcf, "rt", encoding="utf-8") as fh:
        serial_records = [line.rstrip("\n") for line in fh if not line.startswith("#")]
    with gzip.open(window_vcf, "rt", encoding="utf-8") as fh:
        window_deep = [line.rstrip("\n") for line in fh if not line.startswith("#")][-1]
    assert window_deep != serial_records[-1]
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
