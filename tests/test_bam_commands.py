"""`reads` sort/index/unindex/unsort/convert/merge and `inspect build` on a
tiny BAM: the exact reads, flags and headers each one writes, the reference a CRAM
is made with, and what is left behind when a step fails."""

import gzip
import hashlib
import logging
import os
import random
import shlex
import shutil
import struct
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_run_wgsextract
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.commands.reads import files as bam_module
from wgsextract_cli.core import results
from wgsextract_cli.core.alignment import samtools_commands as samtools_commands
from wgsextract_cli.core.alignment.samtools_commands import _use_sambamba
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import calculate_bam_md5, get_file_version

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]
# sambamba sorts and indexes BAMs where installed (Linux); samtools elsewhere.
with_sambamba = pytest.mark.skipif(not _use_sambamba(), reason="samtools sorts here")

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_THIS_FILE = Path(__file__).resolve()

LENGTHS = {"chr1": 5000, "chr2": 3000}
QUAL = "I" * 50
COMP = str.maketrans("ACGT", "TGCA")

_RECORDS_CACHE: dict[tuple[str, int, int, str | None], list[tuple[str, ...]]] = {}
_HEADER_CACHE: dict[tuple[str, int, int], list[str]] = {}
_CHR2_VIEW_CACHE: dict[tuple[str, int, int], str] = {}


def _revcomp(seq: str) -> str:
    return seq.translate(COMP)[::-1]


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


def _write_ref(path: Path, seqs: dict[str, str]) -> Path:
    if _pysam is not None:
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for contig, seq in seqs.items():
                handle.write(f">{contig}\n{seq}\n")
        _pysam.faidx(str(path))
        return path
    return write_fasta(path, seqs)


def _genome_seqs() -> dict[str, str]:
    rng = random.Random(11)
    return {
        c: "".join(rng.choice("ACGT") for _ in range(n)) for c, n in LENGTHS.items()
    }


def _build_split_pair(bam: str, dst: Path, *, rg: bool) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for name, region in (("a", ["chr1"]), ("b", ["chr2", "*"])):
        out = str(dst / f"{name}.bam")
        strip = [] if rg else ["--remove-tag", "RG"]
        run_command(["samtools", "view", "-b", *strip, "-o", out, bam, *region])
        if rg:
            _reheader(
                out,
                lambda h: [x + "\tPU:F1.1" if x.startswith("@RG") else x for x in h],
            )
        else:
            _reheader(out, lambda h: [x for x in h if not x.startswith("@RG")])


def _sh_fake_sambamba(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finish_sh: str,
    *,
    subcommand: str = "sort",
) -> None:
    """POSIX /bin/sh shim matching tests.fake_sambamba without Python startup."""
    fake = tmp_path / "sambamba"
    script = (
        "#!/bin/sh\n"
        "ulimit -c 0 2>/dev/null || true\n"
        'cmd="$1"\n'
        f'if [ {shlex.quote(subcommand)} = view ] && [ "$cmd" = index ]; then\n'
        "    shift 2\n"
        '    exec samtools index -@ "$@"\n'
        "fi\n"
        f'if [ "$cmd" != {shlex.quote(subcommand)} ]; then\n'
        '    echo "unexpected subcommand: $cmd" >&2\n'
        "    exit 99\n"
        "fi\n"
        'if [ "$cmd" = index ]; then\n'
        '    if [ "$#" -eq 5 ]; then out="$5"; else out="$4.bai"; fi\n'
        '    printf "partial index" > "$out"\n'
        "else\n"
        '    if [ "$cmd" = sort ]; then cat >/dev/null; fi\n'
        '    out=""\n'
        '    prev=""\n'
        '    for arg in "$@"; do\n'
        '        if [ "$prev" = "-o" ]; then out="$arg"; break; fi\n'
        '        prev="$arg"\n'
        "    done\n"
        '    printf "partial BAM" > "$out"\n'
        '    if [ "$cmd" = sort ]; then printf "partial index" > "$out.bai"; fi\n'
        "fi\n"
        f"{finish_sh}\n"
    )
    fake.write_text(script, encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)


@pytest.fixture(scope="module")
def genome(tmp_path_factory):
    """A reference and a coordinate-sorted, indexed BAM (read group L1) holding
    proper pairs p0-p2, p3 whose second mate is unmapped, an unmapped pair u0, a
    single-end read s0, and a secondary and a supplementary copy of p0/1."""
    seqs = _genome_seqs()
    cache_dir = shared_basetemp_cache(tmp_path_factory, "bam-commands-genome")

    def _build(root: Path) -> None:
        _write_ref(root / "ref.fa", seqs)

        def at(contig: str, pos: int) -> str:
            return seqs[contig][pos - 1 : pos + 49]

        rg = "RG:Z:L1"
        lines = [
            "@HD\tVN:1.6\tSO:coordinate",
            *(f"@SQ\tSN:{c}\tLN:{n}" for c, n in LENGTHS.items()),
            "@RG\tID:L1\tSM:S1\tPL:ILLUMINA",
        ]
        for name, contig, pos in (
            ("p0", "chr1", 100),
            ("p1", "chr1", 1000),
            ("p2", "chr2", 500),
        ):
            mate = pos + 200
            lines += [
                f"{name}\t99\t{contig}\t{pos}\t60\t50M\t=\t{mate}\t250\t{at(contig, pos)}\t{QUAL}\t{rg}",
                f"{name}\t147\t{contig}\t{mate}\t60\t50M\t=\t{pos}\t-250\t{at(contig, mate)}\t{QUAL}\t{rg}",
            ]  # fmt: skip
        lines += [
            f"p0\t355\tchr2\t100\t0\t50M\t=\t700\t0\t{at('chr2', 100)}\t{QUAL}\t{rg}",
            f"p0\t2147\tchr2\t900\t20\t20M30H\tchr1\t300\t0\t{at('chr2', 900)[:20]}\t{QUAL[:20]}\t{rg}",
            f"p3\t73\tchr2\t2000\t60\t50M\t=\t2000\t0\t{at('chr2', 2000)}\t{QUAL}\t{rg}",
            f"p3\t133\tchr2\t2000\t0\t*\t=\t2000\t0\t{'A' * 50}\t{QUAL}\t{rg}",
            f"s0\t0\tchr1\t3000\t60\t50M\t*\t0\t0\t{at('chr1', 3000)}\t{QUAL}\t{rg}",
            f"u0\t77\t*\t0\t0\t*\t*\t0\t0\t{'C' * 50}\t{QUAL}\t{rg}",
            f"u0\t141\t*\t0\t0\t*\t*\t0\t0\t{'G' * 50}\t{QUAL}\t{rg}",
        ]  # fmt: skip
        bam = _write_bam(lines, root / "s.bam")
        run_command(["samtools", "sort", "-n", "-o", str(root / "n.bam"), bam])
        broken = root / "broken.bam"
        shutil.copy2(bam, broken)
        _truncate_alignment_block(broken)
        _build_split_pair(bam, root / "split_rg", rg=True)
        _build_split_pair(bam, root / "split_norg", rg=False)

    root = atomic_fixture_cache(
        cache_dir,
        b"bam-commands-genome-v2",
        source_files=(_THIS_FILE,),
        tools=("samtools",),
        names=(
            "ref.fa",
            "ref.fa.fai",
            "s.bam",
            "s.bam.bai",
            "n.bam",
            "broken.bam",
            "split_rg/a.bam",
            "split_rg/b.bam",
            "split_norg/a.bam",
            "split_norg/b.bam",
        ),
        build=_build,
    )
    return {
        "ref": str(root / "ref.fa"),
        "seqs": dict(seqs),
        "bam": str(root / "s.bam"),
        "root": root,
    }


def _samtools(*args: str) -> str:
    return run_command(["samtools", *args], capture_output=True).stdout


def _chr2_sam(genome: dict[str, Any]) -> str:
    bam = str(Path(genome["bam"]).resolve())
    st = os.stat(bam)
    key = (bam, st.st_mtime_ns, st.st_size)
    cached = _CHR2_VIEW_CACHE.get(key)
    if cached is None:
        cached = _samtools("view", genome["bam"], "chr2")
        _CHR2_VIEW_CACHE[key] = cached
    return cached


def _records(path, ref: str | None = None) -> list[tuple[str, ...]]:
    """QNAME, FLAG, RNAME, POS, CIGAR, SEQ and RG of each record, in file order."""
    resolved = str(Path(path).resolve())
    st = os.stat(resolved)
    key = (resolved, st.st_mtime_ns, st.st_size, ref)
    cached = _RECORDS_CACHE.get(key)
    if cached is not None:
        return list(cached)
    if _pysam is not None:
        mode = "rc" if str(path).endswith(".cram") else "rb"
        kwargs: dict[str, Any] = {}
        if ref is not None:
            kwargs["reference_filename"] = ref
        rows: list[tuple[str, ...]] = []
        with _pysam.AlignmentFile(str(path), mode, **kwargs) as aln:
            for read in aln.fetch(until_eof=True):
                rg = next(
                    (
                        f"{tag}:{vtype}:{val}"
                        for tag, val, vtype in read.get_tags(with_value_type=True)
                        if tag == "RG"
                    ),
                    "",
                )
                pos = (
                    str(read.reference_start + 1) if read.reference_start >= 0 else "0"
                )
                rows.append(
                    (
                        read.query_name or "*",
                        str(read.flag),
                        read.reference_name or "*",
                        pos,
                        read.cigarstring or "*",
                        read.query_sequence or "*",
                        rg,
                    )
                )
        if resolved.endswith("s.bam"):
            _RECORDS_CACHE[key] = list(rows)
        return rows
    out = _samtools("view", *(["-T", ref] if ref else []), str(path))
    rows = []
    for line in out.splitlines():
        f = line.split("\t")
        rg = next((t for t in f[11:] if t.startswith("RG:")), "")
        rows.append((f[0], f[1], f[2], f[3], f[5], f[9], rg))
    if resolved.endswith("s.bam"):
        _RECORDS_CACHE[key] = list(rows)
    return rows


def test_968_sort_and_standalone_cram_use_their_own_auto_budgets(
    genome, tmp_path, monkeypatch
):
    from tests.test_alignment_commands import _m1_core_levels

    _m1_core_levels(monkeypatch)
    monkeypatch.setitem(settings, "cpu_threads", "auto")
    sorted_result = api.reads.sort(
        api.ReadsSortParams(
            input=genome["bam"],
            ref=genome["ref"],
            outdir=tmp_path / "sort",
            memory="16M",
        )
    )
    assert sorted_result.provenance.params["thread_plan"]["sort"] == 4
    (sorted_bam,) = (tmp_path / "sort").glob("*_sorted.bam")
    converted = api.reads.convert(
        api.ReadsConvertParams(
            to="cram",
            input=sorted_bam,
            ref=genome["ref"],
            outdir=tmp_path / "cram",
        )
    )
    assert converted.provenance.params["thread_plan"]["compression"] == 8
    (cram,) = (tmp_path / "cram").glob("*.cram")
    assert _records(cram, genome["ref"]) == _records(genome["bam"])


def _header(path) -> list[str]:
    """Header lines other than @PG, which every samtools step appends to."""
    resolved = str(Path(path).resolve())
    st = os.stat(resolved)
    key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _HEADER_CACHE.get(key)
    if cached is not None:
        return list(cached)
    if _pysam is not None:
        mode = "rc" if str(path).endswith(".cram") else "rb"
        with _pysam.AlignmentFile(str(path), mode, check_sq=False) as aln:
            lines = [h for h in str(aln.header).splitlines() if h[:3] != "@PG"]
    else:
        lines = [
            h for h in _samtools("view", "-H", str(path)).splitlines() if h[:3] != "@PG"
        ]
    if resolved.endswith("s.bam"):
        _HEADER_CACHE[key] = list(lines)
    return lines


def _truncate_alignment_block(path: Path) -> None:
    """Keep the BAM header intact and cut a nonempty BGZF alignment block."""
    header = _header(path)
    compressed = path.read_bytes()
    payload = gzip.decompress(compressed)
    assert payload[:4] == b"BAM\x01"
    header_end = 8 + struct.unpack_from("<i", payload, 4)[0]
    reference_count = struct.unpack_from("<i", payload, header_end)[0]
    header_end += 4
    for _ in range(reference_count):
        header_end += 8 + struct.unpack_from("<i", payload, header_end)[0]
    assert header_end < len(payload), "The corruption fixture needs alignments"

    offset = decoded = 0
    while offset < len(compressed):
        assert compressed[offset : offset + 4] == b"\x1f\x8b\x08\x04"
        assert compressed[offset + 10 : offset + 16] == b"\x06\x00BC\x02\x00"
        block_size = struct.unpack_from("<H", compressed, offset + 16)[0] + 1
        end = offset + block_size
        assert end <= len(compressed)
        block_payload = gzip.decompress(compressed[offset:end])
        if decoded >= header_end and block_payload:
            # BGZF has an 18-byte header and an 8-byte trailer.
            cut = offset + 18 + max(1, (block_size - 26) // 2)
            assert offset + 18 < cut < end - 8
            truncated = compressed[:cut]
            with pytest.raises((EOFError, zlib.error)):
                gzip.decompress(truncated)
            path.write_bytes(truncated)
            assert [
                h
                for h in _samtools("view", "-H", str(path)).splitlines()
                if h[:3] != "@PG"
            ] == header
            result = run_command(
                ["samtools", "view", "-c", str(path)],
                capture_output=True,
                check=False,
            )
            assert result.returncode != 0, "Alignment decoding must fail"
            return
        decoded += len(block_payload)
        offset = end
    raise AssertionError("The fixture needs an alignment block after its header")


def _copy(genome, tmp_path: Path, *with_index: str) -> Path:
    """The fixture BAM (and the named index suffixes) copied into tmp_path."""
    dst = tmp_path / "s.bam"
    shutil.copy2(genome["bam"], dst)
    for suffix in with_index:
        shutil.copy2(genome["bam"] + suffix, str(dst) + suffix)
    return dst


def _cram(genome, tmp_path: Path) -> Path:
    cram = tmp_path / "s.cram"
    run_command(
        ["samtools", "view", "-C", "-T", genome["ref"], "-o", str(cram), genome["bam"]]
    )
    run_command(["samtools", "index", str(cram)])
    return cram


@pytest.fixture
def no_remote_refs(tmp_path, monkeypatch):
    """Keep htslib from fetching a CRAM's reference by its M5 from the EBI server."""
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no-ref-cache"))
    monkeypatch.setenv("REF_CACHE", str(tmp_path / "no-ref-cache"))


_READS_CMDS = frozenset({"convert", "sort", "unsort", "index", "unindex", "merge"})


def _bam(*argv: str) -> None:
    if argv and argv[0] in _READS_CMDS:
        group = "reads"
    elif argv and argv[0] == "build":
        group = "inspect"
    else:
        group = "bam"
    extra = (
        []
        if argv[:3] in {("convert", "--to", "cram"), ("convert", "--to", "bam")}
        else ["--memory", "100M"]
    )
    fast_run_wgsextract(group, *argv, "--threads", "1", *extra)


# --- sort -----------------------------------------------------------------


@pytest.mark.parametrize(
    "sambamba",
    [False, pytest.param(True, marks=with_sambamba)],
    ids=["samtools", "sambamba"],
)
def test_sort_coordinate_sorts_a_name_sorted_bam(
    genome, tmp_path, monkeypatch, sambamba
):
    monkeypatch.setattr(samtools_commands, "_use_sambamba", lambda: sambamba)
    unsorted = tmp_path / "n.bam"
    shutil.copy2(genome["root"] / "n.bam", unsorted)
    before = unsorted.read_bytes()
    _bam("sort", "--input", str(unsorted), "--outdir", str(tmp_path / "out"))

    out = tmp_path / "out" / "n_sorted.bam"
    assert _records(out) == _records(genome["bam"])
    assert "@HD\tVN:1.6\tSO:coordinate" in _header(out)
    assert unsorted.read_bytes() == before
    # No partial output or sort temp directory is left behind. The persistent
    # publication guard coordinates later replacements.
    assert sorted(
        p.name for p in out.parent.iterdir() if not p.match(".wgse_publish-*.guard")
    ) == [
        "n_sorted.bam",
        "n_sorted.bam.bai",
    ]


def test_sort_region_keeps_only_that_contig(genome, tmp_path):
    _bam("sort", "--input", genome["bam"], "--outdir", str(tmp_path), "-r", "chr2")
    records = _records(tmp_path / "s_sorted.bam")
    assert {r[2] for r in records} == {"chr2"}
    assert [r[0] for r in records] == ["p0", "p2", "p2", "p0", "p3", "p3"]


@pytest.mark.parametrize(
    "sambamba",
    [False, pytest.param(True, marks=with_sambamba)],
    ids=["samtools", "sambamba"],
)
def test_sort_rerun_replaces_the_index_of_the_previous_output(
    genome, tmp_path, monkeypatch, sambamba
):
    monkeypatch.setattr(samtools_commands, "_use_sambamba", lambda: sambamba)
    _bam("sort", "--input", genome["bam"], "--outdir", str(tmp_path))
    result = results.CommandResult("reads sort")
    with results.collecting(result):
        _bam("sort", "--input", genome["bam"], "--outdir", str(tmp_path), "-r", "chr2")

    out = tmp_path / "s_sorted.bam"
    out_records = _records(out)
    chr2 = len(out_records)
    assert {r[2] for r in out_records} == {"chr2"}
    # The index describes the new file: region queries and its totals agree.
    assert len(_records_region(out, "chr2")) == chr2
    (output,) = result.outputs
    assert output.metrics["records"] == chr2


def test_sort_cram_writes_cram_against_the_reference(genome, tmp_path):
    cram = _cram(genome, tmp_path)
    out_dir = tmp_path / "out"
    _bam("sort", "--input", str(cram), "--ref", genome["ref"], "--outdir", str(out_dir))

    out = out_dir / "s_sorted.cram"
    assert get_file_version(out).startswith("CRAM")
    assert _records(out, genome["ref"]) == _records(genome["bam"])


@pytest.mark.parametrize(
    "sambamba",
    [False, pytest.param(True, marks=with_sambamba)],
    ids=["samtools", "sambamba"],
)
def test_failed_sort_leaves_no_partial_output(genome, tmp_path, monkeypatch, sambamba):
    monkeypatch.setattr(samtools_commands, "_use_sambamba", lambda: sambamba)
    broken = tmp_path / "broken.bam"
    shutil.copy2(genome["root"] / "broken.bam", broken)
    out_dir = tmp_path / "out"
    with pytest.raises(WGSExtractError):
        _bam("sort", "--input", str(broken), "--outdir", str(out_dir))
    assert list(out_dir.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux uses sambamba sort")
@pytest.mark.parametrize("crash_signal", ["SIGSEGV", "SIGKILL"])
def test_sort_retries_sambamba_crash_and_records_fallback(
    genome, tmp_path, monkeypatch, caplog, crash_signal
):
    sig_name = crash_signal.removeprefix("SIG")
    _sh_fake_sambamba(tmp_path, monkeypatch, f"kill -{sig_name} $$")
    out_dir = tmp_path / "out"
    result = api.reads.sort(
        api.ReadsSortParams(
            input=genome["bam"], outdir=out_dir, region="chr2", threads=1, memory="100M"
        )
    )
    assert (
        caplog.text.count(f"crashed ({crash_signal}); retrying once with samtools sort")
        == 1
    )
    (fallback,) = [
        warning for warning in result.warnings if warning.code == "sort_fallback"
    ]
    assert fallback.details == {
        "sorter": "samtools",
        "failed_tool": "sambamba",
        "signal": crash_signal,
    }
    out = out_dir / "s_sorted.bam"
    expected = _chr2_sam(genome)
    assert _samtools("view", str(out)) == expected
    assert _samtools("view", str(out), "chr2") == expected
    assert out.with_name("s_sorted.bam.bai").is_file()
    assert not list(out_dir.glob("*.csi"))
    header = _samtools("view", "-H", "--no-PG", str(out))
    assert "SO:coordinate" in header
    assert any(
        line.startswith("@PG\t")
        and "\tPN:samtools" in line
        and "\tCL:samtools sort " in line
        for line in header.splitlines()
    )
    assert not list(out_dir.glob(".sort_*"))
    assert not list(out_dir.glob(".wgse_alignment_*"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux uses sambamba sort")
@pytest.mark.parametrize("subcommand", ["sort", "index"])
@pytest.mark.parametrize(
    ("finish", "code"),
    [
        ("exit 17", 17),
        ("kill -TERM $$", -15),
        ("trap - INT\nkill -INT $$", -2),
    ],
    ids=["nonzero-exit", "sigterm", "sigint"],
)
def test_sambamba_does_not_retry_non_crash_failure(
    genome, tmp_path, monkeypatch, caplog, subcommand, finish, code
):
    _sh_fake_sambamba(tmp_path, monkeypatch, finish, subcommand=subcommand)
    bam = _copy(genome, tmp_path)
    tool = "sambamba sort" if subcommand == "sort" else "sambamba failed"
    with pytest.raises(WGSExtractError, match=rf"{tool} \(exit {code}\)"):
        _bam(subcommand, "--input", str(bam), "--outdir", str(tmp_path))
    assert f"sambamba {subcommand} crashed" not in caplog.text
    assert not list(tmp_path.glob("s_sorted.*"))
    assert not list(tmp_path.glob("*.bai"))
    assert not list(tmp_path.glob(".wgse_index_*"))


@pytest.mark.skipif(sys.platform != "linux", reason="Uses sambamba on Linux")
@pytest.mark.parametrize("subcommand", ["sort", "index", "view"])
def test_sambamba_crash_retries_with_samtools_and_produces_indexed_reads(
    genome, tmp_path, monkeypatch, caplog, subcommand
):
    _sh_fake_sambamba(tmp_path, monkeypatch, "kill -SEGV $$", subcommand=subcommand)
    if subcommand == "view":
        fast_run_wgsextract(
            "dev", "fake-data", "--legacy-bam", "--coverage", "0.002",
            "--type", "bam", "--ref", genome["ref"], "--outdir", str(tmp_path),
        )  # fmt: skip
        bam = tmp_path / "fake.bam"
        region = "chrM"
        expected = "\n".join(
            row
            for row in _samtools("view", str(bam)).splitlines()
            if row.split("\t")[2] == region
        )
    else:
        bam = _copy(genome, tmp_path)
        region = "chr2"
        expected = _chr2_sam(genome).strip()
        _bam(subcommand, "--input", str(bam), "--outdir", str(tmp_path))
        if subcommand == "sort":
            bam = tmp_path / "s_sorted.bam"

    assert expected
    assert _samtools("view", str(bam), region).strip() == expected
    assert (
        caplog.text.count(
            f"sambamba {subcommand} crashed (SIGSEGV); retrying once with samtools {subcommand}"
        )
        == 1
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Uses sambamba on Linux")
@pytest.mark.parametrize("subcommand", ["sort", "index"])
def test_sambamba_api_cancel_does_not_retry_or_log_a_crash(
    genome, tmp_path, monkeypatch, caplog, subcommand
):
    started = tmp_path / "sambamba-started"
    _sh_fake_sambamba(
        tmp_path,
        monkeypatch,
        # Force the registry to escalate to SIGKILL, otherwise a retry would
        # also be ruled out by the child's SIGTERM exit alone.
        f"trap '' TERM\n: > {shlex.quote(str(started))}\nexec sleep 30",
        subcommand=subcommand,
    )
    token = api.CancelToken()
    bam = _copy(genome, tmp_path)
    out_dir = tmp_path / "out"

    def cancel_running_tool() -> None:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert started.exists(), f"sambamba never reached its blocking {subcommand}"
        token.cancel()

    with ThreadPoolExecutor(max_workers=1) as executor:
        cancellation = executor.submit(cancel_running_tool)
        if subcommand == "sort":
            result = api.reads.sort(
                api.ReadsSortParams(
                    input=bam, outdir=out_dir, threads=1, memory="100M"
                ),
                cancel=token,
                check=False,
            )
        else:
            result = api.reads.index(
                api.ReadsIndexParams(input=bam), cancel=token, check=False
            )
        cancellation.result()

    assert (result.status, result.exit_code) == ("cancelled", 130)
    assert f"sambamba {subcommand} crashed" not in caplog.text
    assert not any(warning.code.endswith("_fallback") for warning in result.warnings)
    assert not list(tmp_path.rglob("*.bai"))
    assert not list(out_dir.glob("*"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux uses sambamba sort")
def test_sort_does_not_retry_sambamba_crash_if_input_stream_failed(
    genome, tmp_path, monkeypatch, caplog
):
    broken = tmp_path / "s.bam"
    shutil.copy2(genome["root"] / "broken.bam", broken)
    _sh_fake_sambamba(tmp_path, monkeypatch, "kill -SEGV $$")
    out_dir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="samtools view") as failure:
        _bam("sort", "--input", str(broken), "--outdir", str(out_dir))
    assert "sambamba sort (exit -11)" in str(failure.value)
    assert "retrying" not in caplog.text
    assert list(out_dir.iterdir()) == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux uses sambamba sort")
def test_sort_failed_samtools_retry_leaves_no_partial_output(
    genome, tmp_path, monkeypatch, caplog
):
    samtools = shutil.which("samtools")
    assert samtools is not None
    fake = tmp_path / "samtools"
    fake.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sort ]; then\n'
        f'    {shlex.quote(samtools)} "$@" || exit $?\n'
        "    exit 23\n"
        "fi\n"
        f'exec {shlex.quote(samtools)} "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    fake.chmod(0o755)
    _sh_fake_sambamba(tmp_path, monkeypatch, "kill -SEGV $$")
    out_dir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match=r"samtools sort \(exit 23\)"):
        _bam("sort", "--input", genome["bam"], "--outdir", str(out_dir), "-r", "chr2")
    assert caplog.text.count("retrying once with samtools sort") == 1
    assert list(out_dir.iterdir()) == []


def test_sort_refuses_when_outdir_lacks_space(genome, tmp_path, monkeypatch):
    monkeypatch.setattr(bam_module, "check_free_space", lambda _dir, _gb: False)
    with pytest.raises(WGSExtractError, match="Insufficient free disk space"):
        _bam("sort", "--input", genome["bam"], "--outdir", str(tmp_path))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("cmd", ["index", "build", "unindex"])
def test_commands_need_an_input(cmd):
    with pytest.raises(WGSExtractError, match="input"):
        _bam(cmd)


# --- index / unindex ------------------------------------------------------


def test_index_writes_a_usable_bai(genome, tmp_path):
    bam = _copy(genome, tmp_path)
    _bam("index", "--input", str(bam))
    assert Path(f"{bam}.bai").is_file()
    # A region query needs the index.
    assert {r[0] for r in _records_region(bam, "chr1:900-1300")} == {"p1"}


def _records_region(path, region: str) -> list[list[str]]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(path), "rb") as aln:
            return [read.to_string().split("\t") for read in aln.fetch(region=region)]
    out = _samtools("view", str(path), region)
    return [line.split("\t") for line in out.splitlines()]


def test_index_writes_crai_for_cram(genome, tmp_path, no_remote_refs):
    cram = _cram(genome, tmp_path)
    Path(f"{cram}.crai").unlink()
    _bam("index", "--input", str(cram))
    assert Path(f"{cram}.crai").is_file()
    assert not Path(f"{cram}.bai").exists()


@with_sambamba
def test_index_of_unsorted_bam_fails_without_leaving_an_index(genome, tmp_path):
    unsorted = tmp_path / "n.bam"
    shutil.copy2(genome["root"] / "n.bam", unsorted)
    with pytest.raises(WGSExtractError, match="Indexing failed"):
        _bam("index", "--input", str(unsorted))
    assert not Path(f"{unsorted}.bai").exists()


def test_unindex_removes_bai_and_crai_only(genome, tmp_path):
    bam = _copy(genome, tmp_path, ".bai")
    Path(f"{bam}.crai").write_bytes(b"")
    before = bam.read_bytes()
    _bam("unindex", "--input", str(bam))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["s.bam"]
    assert bam.read_bytes() == before


@pytest.mark.parametrize("index_name", ["s.bai", "s.bam.csi"])
def test_unindex_removes_every_index_samtools_would_use(genome, tmp_path, index_name):
    bam = _copy(genome, tmp_path)
    if index_name.endswith(".csi"):
        run_command(["samtools", "index", "-c", str(bam)])
    else:
        run_command(["samtools", "index", str(bam), str(tmp_path / index_name)])
    _bam("unindex", "--input", str(bam))
    assert not (tmp_path / index_name).exists()


# --- unsort ---------------------------------------------------------------


def test_unsort_name_sorts_so_mates_sit_side_by_side(genome, tmp_path):
    _bam("unsort", "--input", genome["bam"], "--outdir", str(tmp_path))
    out = tmp_path / "s_unsorted.bam"
    assert sorted(_records(out)) == sorted(_records(genome["bam"]))
    # strcmp (Picard queryname) order, each name's records together.
    names = [r[0] for r in _records(out)]
    assert [n for i, n in enumerate(names) if names[i - 1 : i] != [n]] == sorted(
        set(names)
    )
    header = _header(out)
    assert "SO:queryname" in header[0]
    # Still aligned: the sequences and read groups stay.
    assert header[1:] == _header(genome["bam"])[1:]


def test_unsort_cram_keeps_it_readable_with_the_reference(
    genome, tmp_path, no_remote_refs
):
    cram, outdir = _cram(genome, tmp_path), str(tmp_path / "o")
    _bam("unsort", "--input", str(cram), "--ref", genome["ref"], "--outdir", outdir)
    out = tmp_path / "o" / "s_unsorted.cram"
    assert "SO:queryname" in _header(out)[0]
    assert sorted(_records(out, genome["ref"])) == sorted(_records(genome["bam"]))


# --- to-cram / to-bam -----------------------------------------------------


def test_to_cram_encodes_against_the_given_reference(genome, tmp_path, no_remote_refs):
    _bam(
        "convert",
        "--to",
        "cram",
        "--input",
        genome["bam"],
        "--ref",
        genome["ref"],
        "--outdir",
        str(tmp_path),
    )
    out = tmp_path / "s.cram"
    assert Path(f"{out}.crai").is_file()
    assert get_file_version(out).startswith("CRAM version 3.0")
    md5s = {
        line.split("\t")[1][3:]: next(t[3:] for t in line.split("\t") if t[:3] == "M5:")
        for line in _header(out)
        if line.startswith("@SQ")
    }
    assert md5s == {
        c: hashlib.md5(s.encode()).hexdigest() for c, s in genome["seqs"].items()
    }
    assert _records(out, genome["ref"]) == _records(genome["bam"])


def test_to_cram_version_and_region(genome, tmp_path, no_remote_refs):
    _bam(
        "convert", "--to", "cram", "--input", genome["bam"], "--ref", genome["ref"],
        "--outdir", str(tmp_path), "--cram-version", "3.1", "-r", "chr1",
    )  # fmt: skip
    out = tmp_path / "s.cram"
    assert get_file_version(out).startswith("CRAM version 3.1")
    assert {r[2] for r in _records(out, genome["ref"])} == {"chr1"}


def test_failed_to_cram_leaves_no_partial_output(genome, tmp_path, no_remote_refs):
    bam = _copy(genome, tmp_path)  # no index, so a region can't be read
    with pytest.raises(WGSExtractError, match="Conversion to CRAM failed"):
        _bam(
            "convert", "--to", "cram", "--input", str(bam), "--ref", genome["ref"],
            "--outdir", str(tmp_path / "o"), "-r", "chr1",
        )  # fmt: skip
    assert list((tmp_path / "o").iterdir()) == []


def test_region_naming_no_contig_in_the_file_is_not_silently_empty(
    genome, tmp_path, no_remote_refs
):
    cram = _cram(genome, tmp_path)
    out_dir = tmp_path / "o"
    try:
        _bam(
            "convert", "--to", "bam", "--input", str(cram), "--ref", genome["ref"],
            "--outdir", str(out_dir), "-r", "2",
        )  # fmt: skip
    except WGSExtractError:
        return  # refusing is fine
    assert {r[2] for r in _records(out_dir / "s.bam")} == {"chr2"}


def test_to_cram_without_a_reference_embeds_one(genome, tmp_path, no_remote_refs):
    # htslib falls back to embedding a consensus of the reads (embed_ref=2),
    # so the CRAM decodes on its own.
    _bam("convert", "--to", "cram", "--input", genome["bam"], "--outdir", str(tmp_path))
    assert _records(tmp_path / "s.cram") == _records(genome["bam"])


def test_to_cram_never_encodes_against_a_mismatched_library_genome(
    genome, tmp_path, no_remote_refs, monkeypatch
):
    # The library's only genome has a 6 kb chr1; the BAM's chr1 is 5 kb.
    lib = tmp_path / "lib" / "genomes"
    lib.mkdir(parents=True)
    rng = random.Random(3)
    plain = lib / "hs38.fa"
    plain.write_text(
        "".join(
            f">{c}\n{''.join(rng.choice('ACGT') for _ in range(n + 1000))}\n"
            for c, n in LENGTHS.items()
        ),
        encoding="utf-8",
        newline="\n",
    )
    if _pysam is not None:
        gz = Path(f"{plain}.gz")
        _pysam.tabix_compress(str(plain), str(gz), force=True)
        plain.unlink()
        _pysam.faidx(str(gz))
    else:
        run_command(["bgzip", str(plain)])
        run_command(["samtools", "faidx", f"{plain}.gz"])
    monkeypatch.setitem(settings, "reference_library", str(tmp_path / "lib"))

    try:
        _bam(
            "convert",
            "--to",
            "cram",
            "--input",
            genome["bam"],
            "--outdir",
            str(tmp_path / "o"),
        )
    except WGSExtractError:
        return  # refusing is fine
    assert _records(tmp_path / "o" / "s.cram", genome["ref"]) == _records(genome["bam"])


def test_to_cram_of_a_cram_refuses_to_overwrite_it(genome, tmp_path, no_remote_refs):
    cram = _cram(genome, tmp_path)
    before = cram.read_bytes()
    with pytest.raises(WGSExtractError, match="overwrite the input"):
        # Only an output folder the user points at the input's own folder could.
        _bam(
            "convert",
            "--to",
            "cram",
            "--input",
            str(cram),
            "--ref",
            genome["ref"],
            "-o",
            str(cram.parent),
        )
    assert cram.read_bytes() == before


def test_to_bam_of_a_bam_refuses_to_overwrite_it(genome, tmp_path):
    bam = _copy(genome, tmp_path, ".bai")
    before = bam.read_bytes()
    with pytest.raises(WGSExtractError, match="overwrite the input"):
        _bam("convert", "--to", "bam", "--input", str(bam), "-o", str(bam.parent))
    assert bam.read_bytes() == before


def test_to_bam_decodes_a_cram_with_its_reference(genome, tmp_path, no_remote_refs):
    cram = _cram(genome, tmp_path)
    out_dir = tmp_path / "out"
    _bam(
        "convert",
        "--to",
        "bam",
        "--input",
        str(cram),
        "--ref",
        genome["ref"],
        "--outdir",
        str(out_dir),
    )
    out = out_dir / "s.bam"
    assert Path(f"{out}.bai").is_file()
    assert _records(out) == _records(genome["bam"])
    assert _header(out)[-1] == "@RG\tID:L1\tSM:S1\tPL:ILLUMINA"


def test_to_bam_region(genome, tmp_path, no_remote_refs):
    cram = _cram(genome, tmp_path)
    _bam(
        "convert",
        "--to",
        "bam",
        "--input",
        str(cram),
        "--ref",
        genome["ref"],
        "--outdir",
        str(tmp_path / "o"),
        "-r",
        "chr2:400-800",
    )
    assert {r[0] for r in _records(tmp_path / "o" / "s.bam")} == {"p2"}


def test_to_bam_of_cram_without_its_reference_leaves_no_partial_bam(
    genome, tmp_path, no_remote_refs
):
    cram = _cram(genome, tmp_path)
    # The CRAM's @SQ UR: names the FASTA; move it so htslib can't find it.
    hidden = tmp_path / "elsewhere"
    hidden.mkdir()
    ref = Path(genome["ref"])
    for p in ref.parent.glob("ref.fa*"):
        shutil.copy(p, hidden / p.name)
    raw_header = _samtools("view", "-H", str(cram))
    assert str(ref) in raw_header
    header = raw_header.replace(str(ref), "/nonexistent/ref.fa")
    (tmp_path / "h.sam").write_text(header, encoding="utf-8")
    moved = tmp_path / "m.cram"
    with open(moved, "wb") as f:
        run_command(
            ["samtools", "reheader", str(tmp_path / "h.sam"), str(cram)], stdout=f
        )

    out_dir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="Conversion to BAM failed"):
        _bam("convert", "--to", "bam", "--input", str(moved), "--outdir", str(out_dir))
    assert list(out_dir.iterdir()) == []
    # With the reference named, the same file converts.
    _bam(
        "convert",
        "--to",
        "bam",
        "--input",
        str(moved),
        "--ref",
        str(hidden / "ref.fa"),
        "--outdir",
        str(out_dir),
    )
    assert _records(out_dir / "m.bam") == _records(genome["bam"])


# --- unalign --------------------------------------------------------------


def _fastq(path: Path) -> list[tuple[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(lines[i][1:], lines[i + 1]) for i in range(0, len(lines), 4)]


def test_unalign_writes_mates_in_step_in_sequenced_orientation(genome, tmp_path):
    _bam(
        "convert", "--to", "fastq", "--input", genome["bam"], "--outdir", str(tmp_path),
        "--r1", "r1.fq", "--r2", "r2.fq", "--se", "se.fq",
    )  # fmt: skip
    r1, r2 = _fastq(tmp_path / "r1.fq"), _fastq(tmp_path / "r2.fq")
    assert [n for n, _ in r1] == [n for n, _ in r2]  # pairs stay together
    assert sorted(n for n, _ in r1) == ["p0", "p1", "p2", "p3", "u0"]
    s = genome["seqs"]
    reads1, reads2 = dict(r1), dict(r2)
    # Secondary/supplementary copies are dropped; reverse-strand mates are
    # restored to the strand they were sequenced from.
    assert reads1["p0"] == s["chr1"][99:149]
    assert reads2["p0"] == _revcomp(s["chr1"][299:349])
    assert reads2["p3"] == "A" * 50 and reads2["u0"] == "G" * 50
    assert _fastq(tmp_path / "se.fq") == [("s0", s["chr1"][2999:3049])]
    assert not list(tmp_path.glob(".collate_*"))


def test_unalign_names_the_fastqs_after_the_input_by_default(genome, tmp_path):
    """#825: the app's Unalign to FASTQ relied on a wrapper to name them."""
    bam = tmp_path / "sample.bam"
    shutil.copy(genome["bam"], bam)
    _bam(
        "convert", "--to", "fastq", "--input", str(bam), "--outdir", str(tmp_path / "o")
    )
    names = []
    for mate in (1, 2):
        with gzip.open(
            tmp_path / "o" / f"sample_R{mate}.fastq.gz", "rt", encoding="utf-8"
        ) as fastq:
            names.append([line[1:].split()[0] for line in fastq.readlines()[::4]])
    assert names[0] == names[1] and "p0" in names[0]


def test_unalign_region_drops_mates_outside_it(genome, tmp_path):
    _bam(
        "convert", "--to", "fastq", "--input", genome["bam"], "--outdir", str(tmp_path),
        "--r1", "r1.fq", "--r2", "r2.fq", "-r", "chr1:1-1500",
    )  # fmt: skip
    assert sorted(n for n, _ in _fastq(tmp_path / "r1.fq")) == ["p0", "p1"]
    assert sorted(n for n, _ in _fastq(tmp_path / "r2.fq")) == ["p0", "p1"]


def test_unalign_warns_that_read_groups_are_merged(genome, tmp_path, caplog):
    bam = str(tmp_path / "two_rg.bam")
    shutil.copy(genome["bam"], bam)
    _reheader(bam, lambda h: [*h, "@RG\tID:L2\tSM:S1\tPL:ILLUMINA"])
    _bam(
        "convert", "--to", "fastq", "--input", bam, "--outdir", str(tmp_path),
        "--r1", "r1.fq", "--r2", "r2.fq",
    )  # fmt: skip
    assert "2 read groups (L1, L2)" in caplog.text
    assert "reads convert --to ubam" in caplog.text


def test_unalign_failure_removes_partial_fastqs(genome, tmp_path):
    with pytest.raises(WGSExtractError):
        _bam(
            "convert", "--to", "fastq", "--input", genome["bam"], "--outdir", str(tmp_path),
            "--r1", "r1.fq", "--r2", str(tmp_path / "missing" / "r2.fq"),
        )  # fmt: skip
    assert not (tmp_path / "r1.fq").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="drive letters are Windows'")
@pytest.mark.parametrize("command", ["merge", "fastq"])
def test_a_drive_relative_output_name_is_refused(genome, tmp_path, command):
    # Review of PR #442: `D:evil.fq` wrote into drive D's working folder,
    # ignoring --outdir.
    name = f"{Path.cwd().drive}wgse_drive_relative_{command}.out"
    args = (
        [
            "convert",
            "--to",
            "fastq",
            "--input",
            genome["bam"],
            "--r1",
            name,
            "--r2",
            "r2.fq",
        ]
        if command == "fastq"
        else ["merge", *_split(genome, tmp_path), "--output", f"{name}.bam"]
    )
    with pytest.raises(WGSExtractError, match="full path"):
        _bam(*args, "--outdir", str(tmp_path / "out"))
    assert not list(Path.cwd().glob("wgse_drive_relative_*"))


# --- identify -------------------------------------------------------------


def _signature(lengths: dict[str, int]) -> str:
    body = "".join(f"SN:{c.upper()}\tLN:{n}\n" for c, n in sorted(lengths.items()))
    return hashlib.md5(body.encode()).hexdigest()


def test_identify_logs_the_sequence_dictionary_signature(
    genome, tmp_path, caplog, no_remote_refs
):
    cram = _cram(genome, tmp_path)
    with caplog.at_level(logging.INFO):
        _bam("build", "--input", genome["bam"])
        # A CRAM's header is readable without its reference.
        _bam("build", "--input", str(cram))
    assert caplog.text.count(_signature(LENGTHS)) == 2


def test_identify_signature_ignores_contig_name_case_and_order(tmp_path):
    a = _write_bam(
        ["@SQ\tSN:chr2\tLN:3000", "@SQ\tSN:chr1\tLN:5000"],
        tmp_path / "a.bam",
        index=False,
    )
    b = _write_bam(
        ["@SQ\tSN:CHR1\tLN:5000", "@SQ\tSN:CHR2\tLN:3000"],
        tmp_path / "b.bam",
        index=False,
    )
    assert calculate_bam_md5(a) == calculate_bam_md5(b) == _signature(LENGTHS)


# --- merge ----------------------------------------------------------------


def _reheader(path: str, edit) -> None:
    """Rewrite a BAM's header in place through ``edit(lines) -> lines``."""
    lines = edit(_samtools("view", "-H", path).splitlines())
    sam = Path(path).with_suffix(".h.sam")
    sam.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with open(f"{path}.tmp", "wb") as f:
        run_command(["samtools", "reheader", "-P", str(sam), path], stdout=f)
    Path(f"{path}.tmp").replace(path)


def _split(genome, tmp_path: Path, rg: bool = True) -> tuple[str, str]:
    """The fixture's chr1 reads in a.bam and its other reads in b.bam: one run
    split by region, so its read group names the run (PU)."""
    src = genome["root"] / ("split_rg" if rg else "split_norg")
    a = tmp_path / "a.bam"
    b = tmp_path / "b.bam"
    shutil.copy2(src / "a.bam", a)
    shutil.copy2(src / "b.bam", b)
    return str(a), str(b)


def test_merge_to_cram_uses_the_reference(genome, tmp_path, no_remote_refs):
    a, b = _split(genome, tmp_path)
    out_dir = tmp_path / "out"
    _bam("merge", a, b, "--cram", "--ref", genome["ref"], "--outdir", str(out_dir))
    out = out_dir / "merged.cram"
    assert Path(f"{out}.crai").is_file()
    assert _records(out, genome["ref"]) == _records(genome["bam"])


def test_merge_to_cram_needs_a_reference(genome, tmp_path):
    a, b = _split(genome, tmp_path)
    with pytest.raises(WGSExtractError, match="--ref is required"):
        _bam("merge", a, b, "--cram", "--outdir", str(tmp_path / "out"))


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--output", "x.cram"], "does not match the output format"),
        (["--output", "a.bam"], "would overwrite an input"),
    ],
)
def test_merge_rejects_bad_outputs(genome, tmp_path, extra, message):
    a, b = _split(genome, tmp_path)
    before = Path(a).read_bytes()
    with pytest.raises(WGSExtractError, match=message):
        _bam("merge", a, b, "--outdir", str(tmp_path), *extra)
    assert Path(a).read_bytes() == before


def test_merge_rejects_repeated_unsorted_or_single_inputs(genome, tmp_path):
    a, b = _split(genome, tmp_path)
    with pytest.raises(WGSExtractError, match="more than once"):
        _bam("merge", a, a)
    with pytest.raises(WGSExtractError, match="at least two"):
        _bam("merge", a)
    named = tmp_path / "n.bam"
    run_command(["samtools", "sort", "-n", "-o", str(named), b])
    with pytest.raises(WGSExtractError, match="not coordinate-sorted"):
        _bam("merge", a, str(named))


def test_merge_output_name_gets_the_extension(genome, tmp_path):
    a, b = _split(genome, tmp_path)
    _bam("merge", a, b, "--output", "lanes", "--outdir", str(tmp_path / "o"))
    assert (tmp_path / "o" / "lanes.bam.bai").is_file()


def test_merge_keeps_conflicting_read_groups_apart(genome, tmp_path, caplog):
    a, b = _split(genome, tmp_path)
    # Another flow cell of the same sample whose read group reuses the ID.
    _reheader(b, lambda h: [x + "\tPU:FC2" if x.startswith("@RG") else x for x in h])
    with caplog.at_level(logging.WARNING):
        _bam("merge", a, b, "--outdir", str(tmp_path / "o"))
    assert "defined differently" in caplog.text
    out = tmp_path / "o" / "merged.bam"
    assert len([h for h in _header(out) if h.startswith("@RG")]) == 2


@pytest.mark.parametrize("large_header", [False, True], ids=["compact", "multi-block"])
def test_merge_failure_leaves_no_partial_output(genome, tmp_path, large_header):
    a, b = _split(genome, tmp_path)
    if large_header:
        _reheader(b, lambda lines: [*lines, "@CO\t" + "x" * 70_000])
    _truncate_alignment_block(Path(b))
    # The pre-merge read check may find the damage before samtools merge does.
    with pytest.raises(WGSExtractError, match="Merging failed|alignments of .*b.bam"):
        _bam("merge", a, b, "--outdir", str(tmp_path / "o"))
    assert list((tmp_path / "o").iterdir()) == []


def test_merge_attach_rg_declares_the_read_groups_it_tags(genome, tmp_path):
    a, b = _split(genome, tmp_path, rg=False)
    _bam("merge", a, b, "--attach-rg", "--outdir", str(tmp_path / "o"))
    out = tmp_path / "o" / "merged.bam"
    assert {r[6] for r in _records(out)} == {"RG:Z:a", "RG:Z:b"}
    declared = {h.split("\t")[1] for h in _header(out) if h.startswith("@RG")}
    assert declared == {"ID:a", "ID:b"}


@pytest.mark.parametrize("fmt", ["bam", "cram"])
def test_cli11_reads_sort_uses_threaded_decode_and_inline_write_index(
    genome, tmp_path, monkeypatch, fmt
):
    from wgsextract_cli.commands.reads import files as bam_mod

    real_tool_path = samtools_commands.get_tool_path
    monkeypatch.setattr(
        samtools_commands,
        "get_tool_path",
        lambda tool, **kw: None if tool == "sambamba" else real_tool_path(tool, **kw),
    )
    seen_stages: list[list[list[str]]] = []
    index_calls = 0
    real_pipeline = bam_mod.run_pipeline
    real_index = bam_mod.run_sam_index

    def spy_pipeline(stages, **kwargs):
        seen_stages.append([[str(a) for a in stage] for stage in stages])
        return real_pipeline(stages, **kwargs)

    def spy_index(*args, **kwargs):
        nonlocal index_calls
        index_calls += 1
        return real_index(*args, **kwargs)

    monkeypatch.setattr(bam_mod, "run_pipeline", spy_pipeline)
    monkeypatch.setattr(bam_mod, "run_sam_index", spy_index)

    src = _cram(genome, tmp_path) if fmt == "cram" else genome["bam"]
    out_dir = tmp_path / f"out_{fmt}"
    argv = [
        "sort",
        "--input",
        str(src),
        "--outdir",
        str(out_dir),
        "--threads",
        "4",
    ]
    if fmt == "cram":
        argv += ["--ref", genome["ref"]]
    fast_run_wgsextract("reads", *argv, "--memory", "100M")

    assert len(seen_stages) == 1
    view_cmd, sort_cmd = seen_stages[0]
    assert "-@" in view_cmd and view_cmd[view_cmd.index("-@") + 1] == "3"
    assert "--write-index" in sort_cmd
    out_opt = sort_cmd[sort_cmd.index("-o") + 1]
    expected_ext = ".cram.crai" if fmt == "cram" else ".bam.bai"
    assert "##idx##" in out_opt and out_opt.endswith(expected_ext)
    assert index_calls == 0

    out_file = out_dir / f"s_sorted.{fmt}"
    assert Path(f"{out_file}.{'crai' if fmt == 'cram' else 'bai'}").is_file()
    assert _records(out_file, genome["ref"] if fmt == "cram" else None) == _records(
        genome["bam"]
    )


def test_cli11_to_bam_uses_write_index_even_when_sambamba_available(
    genome, tmp_path, monkeypatch, no_remote_refs
):
    from wgsextract_cli.commands.reads import files as bam_mod

    real_tool_path = samtools_commands.get_tool_path
    monkeypatch.setattr(
        samtools_commands,
        "get_tool_path",
        lambda tool, **kw: (
            "/usr/bin/sambamba" if tool == "sambamba" else real_tool_path(tool, **kw)
        ),
    )
    commands: list[list[str]] = []
    index_calls = 0
    real_run = bam_mod.run_command
    real_index = bam_mod.run_sam_index

    def spy_run(cmd, **kwargs):
        commands.append([str(a) for a in cmd])
        return real_run(cmd, **kwargs)

    def spy_index(*args, **kwargs):
        nonlocal index_calls
        index_calls += 1
        return real_index(*args, **kwargs)

    monkeypatch.setattr(bam_mod, "run_command", spy_run)
    monkeypatch.setattr(bam_mod, "run_sam_index", spy_index)

    cram = _cram(genome, tmp_path)
    out_dir = tmp_path / "to_bam_out"
    _bam(
        "convert",
        "--to",
        "bam",
        "--input",
        str(cram),
        "--ref",
        genome["ref"],
        "--outdir",
        str(out_dir),
        "--threads",
        "2",
    )

    view_cmds = [c for c in commands if len(c) >= 2 and c[1] == "view"]
    assert len(view_cmds) == 1
    assert "--write-index" in view_cmds[0]
    out_opt = view_cmds[0][view_cmds[0].index("-o") + 1]
    assert "##idx##" in out_opt and out_opt.endswith(".bam.bai")
    assert index_calls == 0
    assert (out_dir / "s.bam").is_file()
    assert (out_dir / "s.bam.bai").is_file()
