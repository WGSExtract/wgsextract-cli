"""`call sv` (Delly, pbsv, Sniffles) and `call cnv` (Delly): Delly runs for real
on a tiny genome with a 2 kb deletion; pbsv and Sniffles are stood in for."""

import errno
import gzip
import json
import logging
import os
import random
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.fake_tool_launchers import only_tools, python_tool, require_bare_name_fakes
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    caller_output_names,
    needs_htslib,
    needs_tools,
    sam_to_bam,
    soft_mask_reference,
    vcf_body,
    write_fasta,
)
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    _CompletedProcess,
    _deliver_stream,
    read_vcf_info,
    read_vcf_rows,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.api import CallAllParams, CallCnvParams, CallSvParams
from wgsextract_cli.commands.call import structural
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.artifact_checks import ArtifactIncompatible
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_delly = needs_tools("delly", "bcftools", "bgzip", "tabix", "samtools")

GENOME = 60_000
DELETION = (30_000, 32_000)  # 0-based, half-open: missing from the sample

_SAMPLE_TEMPLATE_ROOT: Path | None = None
_SAMPLE_TEMPLATES: dict[tuple[bool, bool], tuple[Path, Path]] = {}
_LONG_READ_REF_TEMPLATE: Path | None = None
_LONG_READ_BAM_TEMPLATES: dict[str, Path] = {}
_ACTIVE_LONG_READ_LAUNCHERS: dict[Path, tuple[str, Path, Path]] = {}
_PYSAM_LOCK = threading.Lock()


@pytest.fixture(scope="module", autouse=True)
def _structural_template_dir(tmp_path_factory: pytest.TempPathFactory) -> None:
    global _SAMPLE_TEMPLATE_ROOT, _LONG_READ_REF_TEMPLATE
    _SAMPLE_TEMPLATE_ROOT = shared_basetemp_cache(tmp_path_factory, "structural")
    _SAMPLE_TEMPLATE_ROOT.mkdir(parents=True, exist_ok=True)
    _SAMPLE_TEMPLATES.clear()
    _LONG_READ_REF_TEMPLATE = None
    _LONG_READ_BAM_TEMPLATES.clear()


def _copy_sample_files(src_bam: Path, src_ref: Path, dest: Path) -> tuple[str, str]:
    dst_bam = dest / "s.bam"
    dst_ref = dest / "ref.fa"
    shutil.copyfile(src_bam, dst_bam)
    shutil.copyfile(Path(f"{src_bam}.bai"), Path(f"{dst_bam}.bai"))
    shutil.copyfile(src_ref, dst_ref)
    shutil.copyfile(Path(f"{src_ref}.fai"), Path(f"{dst_ref}.fai"))
    return str(dst_bam), str(dst_ref)


def _atomic_template_dir(name: str, files: tuple[str, ...], build: Any) -> Path | None:
    if _SAMPLE_TEMPLATE_ROOT is None:
        return None
    root = _SAMPLE_TEMPLATE_ROOT / name
    ready = root / "complete"
    if ready.is_file() and all((root / f).is_file() for f in files):
        return root
    staging = _SAMPLE_TEMPLATE_ROOT / f"{name}.{os.getpid()}.staging"
    with build_lock(str(root) + ".lock"):
        if not (ready.is_file() and all((root / f).is_file() for f in files)):
            shutil.rmtree(root, ignore_errors=True)
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True)
            try:
                build(staging)
                (staging / "complete").touch()
                staging.rename(root)
            except BaseException:
                shutil.rmtree(staging, ignore_errors=True)
                raise
    return root


def _sample(
    tmp_path: Path, deletion: bool = True, *, reference_only_contig: bool = False
) -> tuple[str, str]:
    """(BAM, reference): ~10,000 read pairs over chr1 of a sample missing
    DELETION; the BAM also lists a decoy contig the reference lacks, with one
    read whose mate is there."""
    key = (deletion, reference_only_contig)
    cached = _SAMPLE_TEMPLATES.get(key)
    if cached is not None:
        return _copy_sample_files(cached[0], cached[1], tmp_path)

    def _build(build_dir: Path) -> None:
        rng = random.Random(1)
        seq = "".join(rng.choice("ACGT") for _ in range(GENOME))
        contigs = {"chr1": seq}
        if reference_only_contig:
            contigs["chr2"] = "ACGT"
        write_fasta(build_dir / "ref.fa", contigs)
        start, end = DELETION if deletion else (GENOME, GENOME)
        sample = seq[:start] + seq[end:]

        def ref_pos(pos: int) -> int:  # 1-based reference position of a sample one
            return pos + 1 if pos < start else pos + 1 + end - start

        lines = [
            "@HD\tVN:1.6\tSO:coordinate",
            f"@SQ\tSN:chr1\tLN:{GENOME}",
            "@SQ\tSN:chrUn_decoy\tLN:1000",
            "@RG\tID:1\tSM:S\tPL:ILLUMINA",
        ]
        qual = "I" * 100
        for i, a in enumerate(range(0, len(sample) - 500, 6)):
            b = a + rng.randint(280, 320) - 100
            if a < start < a + 100 or b < start < b + 100:
                continue  # no split reads: the pairs' spans show the deletion
            r1, r2 = ref_pos(a), ref_pos(b)
            tlen = r2 + 100 - r1
            lines += [
                f"p{i}\t99\tchr1\t{r1}\t60\t100M\t=\t{r2}\t{tlen}\t{sample[a : a + 100]}"
                f"\t{qual}\tRG:Z:1",
                f"p{i}\t147\tchr1\t{r2}\t60\t100M\t=\t{r1}\t{-tlen}\t"
                f"{sample[b : b + 100]}\t{qual}\tRG:Z:1",
            ]
        lines.append(
            f"d0\t65\tchr1\t5001\t60\t100M\tchrUn_decoy\t100\t0\t{seq[5000:5100]}\t{qual}"
            "\tRG:Z:1"
        )
        sam_to_bam(lines, build_dir / "s.bam")

    entry = _atomic_template_dir(
        f"del{int(deletion)}_ref{int(reference_only_contig)}",
        ("s.bam", "s.bam.bai", "ref.fa", "ref.fa.fai"),
        _build,
    )
    if entry is not None:
        pair = (entry / "s.bam", entry / "ref.fa")
        _SAMPLE_TEMPLATES[key] = pair
        return _copy_sample_files(pair[0], pair[1], tmp_path)
    _build(tmp_path)
    return str(tmp_path / "s.bam"), str(tmp_path / "ref.fa")


def _records(vcf: Path, region: str | None = None) -> list[tuple[str, ...]]:
    return [
        (row[0], row[1], read_vcf_info(row).get("END", "."))
        for row in read_vcf_rows(vcf, region=region)
    ]


def _near_deletion(records: list[tuple[str, ...]]) -> bool:
    return any(
        c == "chr1"
        and abs(int(p) - DELETION[0]) < 300
        and abs(int(e) - DELETION[1]) < 300
        for c, p, e in records
    )


def _run(command: str, bam: str, ref: str, outdir: Path, *extra: str) -> None:
    run_wgsextract(
        "call", command, "--input", bam, "--ref", ref, "--outdir", str(outdir),
        "--threads", "1", *extra,
    )  # fmt: skip


def _combined_call(bam, ref, out, region, *, types="sv", check=True, **options):
    return api.call.all(
        CallAllParams(
            input=Path(bam), ref=Path(ref), outdir=out, threads=1,
            types=types, region=region, **options,
        ),
        check=check,
    )  # fmt: skip


# --- Delly ----------------------------------------------------------------------


@needs_delly
def test_1654_delly_keeps_sv_records_on_a_soft_masked_reference(tmp_path):
    bam, ref = _sample(tmp_path)
    masked = soft_mask_reference(ref, tmp_path / "masked.fa", 29_000, 33_000)
    for label, reference in [("plain", ref), ("masked", masked)]:
        _run("sv", bam, reference, tmp_path / label, "-r", "chr1:20000-40000")
    masked_vcf = tmp_path / "masked" / "s_sv.vcf.gz"
    assert _near_deletion(_records(masked_vcf, "chr1:29000-33000"))
    assert vcf_body(masked_vcf) == vcf_body(tmp_path / "plain" / "s_sv.vcf.gz")


@needs_delly
@pytest.mark.parametrize("region", [None, "chr1:20000-40000"])
def test_delly_sv_finds_the_deletion(tmp_path, region):
    bam, ref = _sample(tmp_path)
    out = tmp_path / "out"
    _run("sv", bam, ref, out, *(["--region", region] if region else []))
    records = _records(out / "s_sv.vcf.gz")
    assert len(records) == 1 and _near_deletion(records)
    # The BCF and any region BAM are gone.
    assert caller_output_names(out) == ["s_sv.vcf.gz", "s_sv.vcf.gz.tbi"]


@needs_delly
@pytest.mark.parametrize("command,bed", [("sv", False), ("sv", True), ("call", True)])
def test_delly_1250_finds_deletion_in_later_region(tmp_path, command, bed):
    bam, ref = _sample(tmp_path)
    region = "chr1:1-10000 , chr1:20000-40000"
    if bed:
        path = tmp_path / "targets, with spaces.bed"
        path.write_text("# targets\nchr1\t0\t10000\nchr1\t19999\t40000\n", encoding="utf-8")  # fmt: skip
        region = str(path)
    out = tmp_path / "out"
    if command == "call":
        _combined_call(bam, ref, out, region)
    else:
        _run(command, bam, ref, out, "--region", region)
    records = _records(out / "s_sv.vcf.gz")
    assert len(records) == 1 and _near_deletion(records)


@needs_delly
@pytest.mark.parametrize(
    "region,message",
    [
        ("chr1:1-10000,chr1:40000-20000", "Invalid region interval"),
        ("chr1:1-10000,chrUn_decoy", "not in the reference"),
        ("chr1:1-10000,chr2", "not in the alignment header"),
        ("chr1:1-10000,chr1:59000-61000", "out of bounds"),
        ("chr1:1-10000,,chr1:20000-40000", "Empty interval"),
    ],
)
def test_delly_1250_rejects_bad_interval_among_valid_ones(tmp_path, region, message):
    bam, ref = _sample(tmp_path, reference_only_contig=True)
    out = tmp_path / "out"
    with pytest.raises(UsageError, match=message):
        _run("sv", bam, ref, out, "--region", region)
    assert not (out / "s_sv.vcf.gz").exists()


@needs_delly
@pytest.mark.parametrize("kind", ["corrupt", "truncated", "bedpe"])
def test_delly_1250_rejects_invalid_bed_file(tmp_path, kind):
    bam, ref = _sample(tmp_path)
    bed = tmp_path / ("targets.bedpe" if kind == "bedpe" else "targets.bed.gz")
    payload = gzip.compress(b"chr1\t19999\t40000\n")
    bed.write_bytes({"corrupt": payload[:10] + b"\x07" + payload[11:], "truncated": payload[:-1],
                     "bedpe": b"chr1\t19999\t20000\tchr1\t39999\t40000\n"}[kind])  # fmt: skip
    with pytest.raises(
        UsageError, match="BEDPE" if kind == "bedpe" else "Invalid region"
    ):
        _run("sv", bam, ref, tmp_path / "out", "--region", str(bed))


@needs_delly
def test_vcf_call_1250_keeps_snps_in_grouped_coordinate_interval(tmp_path):
    bam, ref = _sample(tmp_path)
    seq = Path(ref).read_text(encoding="utf-8").splitlines()[1]
    # Make a SNP in the first target, a SNP outside both targets, and a matching
    # reference dictionary for the SNP caller (which does not allow a subset).
    for pos in (5000, 15000):
        seq = seq[: pos - 1] + ("C" if seq[pos - 1] == "A" else "A") + seq[pos:]
    matched = write_fasta(
        tmp_path / "matched.fa", {"chr1": seq, "chrUn_decoy": "N" * 1000}
    )
    out = tmp_path / "out"
    _combined_call(
        bam, matched, out, "chr1:1-10,000,chr1:20000-40000", types="snp,sv", ploidy="2"
    )
    query = run_command(
        ["bcftools", "query", "-f", "%POS\n", str(out / "s_snp.vcf.gz")],
        capture_output=True,
    ).stdout.splitlines()
    assert "5000" in query and "15000" not in query
    assert _near_deletion(_records(out / "s_sv.vcf.gz"))


@needs_delly
def test_delly_sv_on_a_cram_region(tmp_path):
    bam, ref = _sample(tmp_path)
    cram = str(tmp_path / "s.cram")
    samtools = get_tool_path("samtools")
    run_command([samtools, "view", "-C", "-T", ref, "-o", cram, bam])
    run_command([samtools, "index", cram])
    _run("sv", cram, ref, tmp_path / "out", "--region", "chr1")
    assert _near_deletion(_records(tmp_path / "out" / "s_sv.vcf.gz"))


@needs_delly
def test_no_svs_warn_only_for_a_whole_genome(tmp_path, caplog):
    bam, ref = _sample(tmp_path, deletion=False)
    with caplog.at_level(logging.WARNING):
        _run("sv", bam, ref, tmp_path / "region", "--region", "chr1:1-20000")
    assert "No variants were called" not in caplog.text
    with caplog.at_level(logging.WARNING):
        _run("sv", bam, ref, tmp_path / "whole")
    assert "No variants were called" in caplog.text
    assert _records(tmp_path / "whole" / "s_sv.vcf.gz") == []


@needs_delly
def test_api_sv_and_cnv_report_their_calls(tmp_path):
    # #346: the callers run through the typed API; the Result names the
    # output's role and the SV caller chosen.
    bam, ref = _sample(tmp_path)
    common = {"input": Path(bam), "ref": Path(ref), "threads": 1}
    sv = api.call.sv(api.CallSvParams(**common, outdir=tmp_path / "sv"))
    (out,) = [o for o in sv.outputs if o.role == "structural_variants"]
    assert _near_deletion(_records(Path(out.path)))
    assert sv.metrics["caller"] == "delly"
    cnv = api.call.cnv(
        api.CallCnvParams(**common, outdir=tmp_path / "cnv", region="chr1")
    )
    (out,) = [o for o in cnv.outputs if o.role == "copy_number_variants"]
    assert Path(out.path).name == "s_cnv.vcf.gz" and Path(out.path).is_file()


@needs_delly
def test_cnv_region_cant_be_read_as_a_samtools_option(tmp_path):
    # Review of PR #454: a region "-o<file>" made the region cut write <file>.
    bam, ref = _sample(tmp_path)
    written = tmp_path / "written.sam"
    with pytest.raises(api.UsageError, match="isn't a region"):
        api.call.cnv(
            api.CallCnvParams(
                input=Path(bam), ref=Path(ref), outdir=tmp_path / "cnv",
                region=f"-o{written}",
            )
        )  # fmt: skip
    assert not written.exists()


@needs_delly
def test_region_bam_1250_takes_reference_contigs_without_duplicating_reads(tmp_path):
    bam, ref = _sample(tmp_path)
    region_bam = str(tmp_path / "region.bam")
    structural._extract_region_bam_with_reference_header(
        bam, {"chr1": [(3999, 6000)]}, ref, region_bam
    )
    samtools = get_tool_path("samtools")
    header = run_command([samtools, "view", "-H", region_bam], capture_output=True)
    assert [line for line in header.stdout.splitlines() if "@SQ" in line] == [
        f"@SQ\tSN:chr1\tLN:{GENOME}"
    ]
    assert "@RG\tID:1" in header.stdout
    reads = run_command([samtools, "view", region_bam], capture_output=True).stdout
    expected = run_command(
        [samtools, "view", "-c", bam, "chr1:4000-6000"], capture_output=True
    ).stdout
    assert len(reads.splitlines()) == int(expected)
    # The read whose mate is on the dropped decoy is kept, its mate unknown.
    mate = next(r for r in reads.splitlines() if r.startswith("d0\t")).split("\t")
    assert mate[2] == "chr1" and mate[6] == "*"


@needs_delly
def test_region_extraction_and_delly_failures_are_reported(tmp_path):
    bam, ref = _sample(tmp_path)
    # Without its index the BAM's region can't be read: refused up front (#1182).
    unindexed = tmp_path / "unindexed.bam"
    shutil.copy(bam, unindexed)
    for command in ("sv", "cnv"):
        with pytest.raises(ArtifactIncompatible) as refused:
            _run(command, str(unindexed), ref, tmp_path / "out", "--region", "chr1")
        assert refused.value.code == "index_missing"
    # A corrupt block past the header fails the region's extraction.
    corrupt = tmp_path / "corrupt.bam"
    shutil.copyfile(bam, corrupt)
    shutil.copyfile(f"{bam}.bai", f"{corrupt}.bai")
    data = bytearray(corrupt.read_bytes())
    data[len(data) // 2] ^= 0xFF
    corrupt.write_bytes(bytes(data))
    with pytest.raises(WGSExtractError, match="SV region extraction failed.*exit 1"):
        _run("sv", str(corrupt), ref, tmp_path / "out", "--region", "chr1")
    with pytest.raises(WGSExtractError, match="CNV region extraction failed"):
        _run("cnv", str(corrupt), ref, tmp_path / "out", "--region", "chr1")
    # Too few reads in the region for Delly to estimate the library.
    with pytest.raises(WGSExtractError, match="SV calling failed with exit code 1"):
        _run("sv", bam, ref, tmp_path / "out", "--region", "chr1:100-300")
    # Too little coverage over the genome for its GC correction.
    with pytest.raises(WGSExtractError, match="CNV calling failed with exit code 1"):
        _run("cnv", bam, ref, tmp_path / "out", "--region", "chr1:1-20000")
    assert not [p for p in (tmp_path / "out").iterdir() if p.name.startswith(".")]


@needs_delly
def test_rerunning_sv_replaces_the_index(tmp_path):
    bam, ref = _sample(tmp_path)
    out = tmp_path / "out"
    _run("sv", bam, ref, out, "--region", "chr1:1-20000")  # no SVs
    _run("sv", bam, ref, out)
    assert _near_deletion(_records(out / "s_sv.vcf.gz", region="chr1"))


@needs_delly
def test_delly_cnv_finds_the_deletion_and_takes_a_ploidy(tmp_path, caplog):
    bam, ref = _sample(tmp_path)
    out = tmp_path / "out"
    with (
        caplog.at_level(logging.WARNING),
        patch.object(structural, "run_command", wraps=structural.run_command) as rc,
    ):
        _run("cnv", bam, ref, out, "--ploidy", "2", "--map", "unused.map")
    delly = next(c.args[0] for c in rc.call_args_list if c.args[0][0] == "delly")
    assert delly[:2] == ["delly", "cnv"] and delly[delly.index("-y") + 1] == "2"
    assert "Ignoring --map" in caplog.text
    assert _near_deletion(_records(out / "s_cnv.vcf.gz"))
    assert caller_output_names(out) == ["s_cnv.vcf.gz", "s_cnv.vcf.gz.tbi"]


@needs_delly
def test_delly_cnv_1250_finds_deletion_with_multiple_intervals(tmp_path):
    bam, ref = _sample(tmp_path)
    out = tmp_path / "out"
    _run("cnv", bam, ref, out, "--region", "chr1:1-10000,chr1:10001-60000")
    assert _near_deletion(_records(out / "s_cnv.vcf.gz"))


# --- pbsv and Sniffles (stood in for) -------------------------------------------

SV_VCF = (
    "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=60000>\n"
    '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="t">\n'
    '##INFO=<ID=END,Number=1,Type=Integer,Description="e">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
)


_FAKE_CALLER = """\
import gzip, json, os, subprocess, sys
name, args = {name!r}, sys.argv[1:]
if args in (["--version"], ["--help"]):
    print(name, "2.0.0")
    sys.exit(0)
state = json.load(open({state!r}))
record = {{"argv": [name, *args]}}
if "--regions" in args:
    record["bed"] = open(args[args.index("--regions") + 1]).read()
if args[:1] == ["call"]:
    record["reference"] = open(args[-3], "rb").read(1).decode()
if args[:1] == ["discover"]:
    record["reads"] = gzip.open(args[-2]).read(3).decode()
with open(state["log"], "a") as log:
    log.write(json.dumps(record) + "\\n")
if name == state["fail"]:
    sys.exit(3)
vcf = open({header!r}).read() + state["records"]
if args[:1] == ["discover"]:
    with open(args[-1], "wb") as svsig:
        subprocess.run(["bgzip", "-c"], input=b"# svsig\\nX\\t0\\tchr1\\t100\\n",
                       stdout=svsig, check=True)
elif args[:1] == ["call"]:
    assert gzip.open(args[-2]).read().startswith(b"# svsig")
    # Like pbsv, a --region call reads the signatures through their index.
    if "--region" in args and not os.path.exists(args[-2] + ".tbi"):
        sys.exit("Index doesn't exist")
    open(args[-1], "w").write(vcf)
else:
    open(args[args.index("--vcf") + 1], "w").write(vcf)
"""


def _run_fake_caller_in_process(
    name: str, state_path: Path, header_path: Path, args: list[str]
) -> tuple[int, str, str]:
    if args in (["--version"], ["--help"]):
        return 0, f"{name} 2.0.0\n", ""
    state = json.loads(state_path.read_text(encoding="utf-8"))
    record: dict[str, Any] = {"argv": [name, *args]}
    if "--regions" in args:
        record["bed"] = Path(args[args.index("--regions") + 1]).read_text(
            encoding="utf-8"
        )
    if args[:1] == ["call"]:
        with open(args[-3], "rb") as ref_stream:
            record["reference"] = ref_stream.read(1).decode("utf-8")
    if args[:1] == ["discover"]:
        with gzip.open(args[-2], "rb") as reads_stream:
            record["reads"] = reads_stream.read(3).decode("utf-8")
    with open(state["log"], "a", encoding="utf-8") as log:
        log.write(json.dumps(record) + "\n")
    if name == state["fail"]:
        return 3, "", ""
    vcf = header_path.read_text(encoding="utf-8") + state["records"]
    if args[:1] == ["discover"]:
        assert _pysam is not None
        target = Path(args[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        with _PYSAM_LOCK, _pysam.BGZFile(str(target), "wb") as sink:
            sink.write(b"# svsig\nX\t0\tchr1\t100\n")
    elif args[:1] == ["call"]:
        with gzip.open(args[-2], "rb") as svsig_stream:
            assert svsig_stream.read().startswith(b"# svsig")
        if "--region" in args and not os.path.exists(args[-2] + ".tbi"):
            return 1, "", "Index doesn't exist\n"
        Path(args[-1]).write_text(vcf, encoding="utf-8")
    else:
        Path(args[args.index("--vcf") + 1]).write_text(vcf, encoding="utf-8")
    return 0, "", ""


def _resolve_tool_exe(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _run_pysam_structural_query(
    resolved: Path,
    args: list[str],
    *,
    samtools_exe: Path | None,
    tabix_exe: Path | None,
) -> tuple[int, str, str] | None:
    if _pysam is None or not args or args == ["--version"]:
        return None
    if samtools_exe is not None and resolved == samtools_exe:
        if args[0] == "view" and "-H" in args[1:]:
            rest = args[1:]
            ref: str | None = None
            target: str | None = None
            idx = 0
            valid = True
            while idx < len(rest):
                tok = rest[idx]
                if tok in ("-H", "--no-PG"):
                    idx += 1
                elif tok == "-T" and idx + 1 < len(rest):
                    ref = rest[idx + 1]
                    idx += 2
                elif (
                    not tok.startswith("-") and target is None and idx == len(rest) - 1
                ):
                    target = tok
                    idx += 1
                else:
                    valid = False
                    break
            if valid and target and target != "-" and Path(target).is_file():
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        with _pysam.AlignmentFile(
                            target, "rb", reference_filename=ref
                        ) as af:
                            return (0, str(af.header), "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
        if len(args) == 2 and args[0] == "idxstats":
            target = args[1]
            if (
                target.endswith(".bam")
                and Path(target).is_file()
                and (
                    Path(f"{target}.bai").is_file()
                    or Path(target).with_suffix(".bai").is_file()
                )
            ):
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        with _pysam.AlignmentFile(target, "rb") as af:
                            rows = [
                                f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                                for s in af.get_index_statistics()
                            ]
                            rows.append(f"*\t0\t0\t{af.nocoordinate}\n")
                            return (0, "".join(rows), "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
        if len(args) == 2 and args[0] == "index" and args[1].endswith(".bam"):
            target = args[1]
            if Path(target).is_file():
                with _PYSAM_LOCK:
                    prev = _pysam.set_verbosity(0)
                    try:
                        _pysam.index(target)
                        return (0, "", "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        _pysam.set_verbosity(prev)
        return None

    if tabix_exe is not None and resolved == tabix_exe:
        force = len(args) == 10 and args[0] == "-f"
        tabix_args = args[1:] if force else args
        if len(tabix_args) == 9 and tabix_args[:8] == [
            "-c",
            "#",
            "-s",
            "3",
            "-b",
            "4",
            "-e",
            "4",
        ]:
            target = tabix_args[8]
            if not Path(target).is_file() or (
                not force and Path(f"{target}.tbi").exists()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(
                        target,
                        seq_col=2,
                        start_col=3,
                        end_col=3,
                        meta_char="#",
                        force=force,
                    )
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _in_process_long_read_callers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _ACTIVE_LONG_READ_LAUNCHERS.clear()
    samtools_exe = _resolve_tool_exe("samtools")
    bcftools_exe = _resolve_tool_exe("bcftools")
    tabix_exe = _resolve_tool_exe("tabix")
    htslib_exes = {exe for exe in (bcftools_exe, tabix_exe) if exe is not None}
    orig_spawn = process_registry.ProcessRegistry.spawn
    real_terminate_trees = process_registry.terminate_trees
    if htslib_exes:
        install_fast_htslib_queries(monkeypatch)
        fast_spawn = process_registry.ProcessRegistry.spawn
    else:
        fast_spawn = orig_spawn

    def _safe_terminate_trees(processes: Any) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate_trees(real)

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Any,
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not kwargs.get("shell") and isinstance(cmd, (list, tuple)) and cmd:
            cmd_list = [str(part) for part in cmd]
            exe = cmd_list[0]
            if kwargs.get("env") is not None and not os.path.isabs(exe):
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            resolved_str = (
                exe
                if os.path.sep in exe or (os.path.altsep and os.path.altsep in exe)
                else shutil.which(exe)
            )
            resolved: Path | None = None
            if resolved_str:
                try:
                    resolved = Path(resolved_str).resolve()
                except OSError:
                    resolved = None
            if resolved is not None:
                entry = _ACTIVE_LONG_READ_LAUNCHERS.get(resolved)
                if entry is not None:
                    if _pysam is None and cmd_list[1:2] == ["discover"]:
                        return orig_spawn(self, name, cmd, factory=factory, **kwargs)
                    tool_name, state_path, header_path = entry
                    code, stdout_text, stderr_text = _run_fake_caller_in_process(
                        tool_name, state_path, header_path, cmd_list[1:]
                    )
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stdout_target = kwargs.get("stdout")
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stdout_text += stderr_text
                        stderr_text = ""
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        stdout_target, stdout_text, text=text, fallback_stream=None
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target, stderr_text, text=text, fallback_stream=None
                    )
                    return _CompletedProcess(
                        cmd_list,
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
                cwd = kwargs.get("cwd")
                stdin = kwargs.get("stdin")
                same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
                compatible_stdin = stdin in (None, subprocess.DEVNULL)
                if (
                    same_cwd
                    and compatible_stdin
                    and len(cmd_list) >= 2
                    and cmd_list[1:] != ["--version"]
                ):
                    result = _run_pysam_structural_query(
                        resolved,
                        cmd_list[1:],
                        samtools_exe=samtools_exe,
                        tabix_exe=tabix_exe,
                    )
                    if result is not None:
                        code, stdout_text, stderr_text = result
                        text = bool(kwargs.get("text") or kwargs.get("encoding"))
                        stdout_target = kwargs.get("stdout")
                        stderr_target = kwargs.get("stderr")
                        if stderr_target == subprocess.STDOUT:
                            stdout_text += stderr_text
                            stderr_text = ""
                            stderr_target = None
                        out_stream, out_data = _deliver_stream(
                            stdout_target, stdout_text, text=text, fallback_stream=None
                        )
                        err_stream, err_data = _deliver_stream(
                            stderr_target, stderr_text, text=text, fallback_stream=None
                        )
                        return _CompletedProcess(
                            cmd_list,
                            code,
                            out_stream,
                            err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
                    if resolved in htslib_exes:
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return orig_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    try:
        yield
    finally:
        _ACTIVE_LONG_READ_LAUNCHERS.clear()


class _LongReadCallers:
    """pbsv and Sniffles stand-ins in ``bindir``, writing the VCF each would
    (one deletion, or none) and logging how they were run."""

    def __init__(self, bindir: Path, tools=("pbsv", "sniffles")):
        self._state = bindir / "callers.json"
        self._data = {"log": str(bindir / "calls.jsonl"), "fail": "", "records": ""}
        self.records = "chr1\t30000\tdel\tN\t<DEL>\t60\tPASS\tSVTYPE=DEL;END=32000\n"
        header = bindir / "header.vcf"
        header.write_text(SV_VCF, encoding="utf-8")
        for name in tools:
            launcher = python_tool(
                bindir,
                name,
                _FAKE_CALLER.format(
                    name=name, state=str(self._state), header=str(header)
                ),
            )
            _ACTIVE_LONG_READ_LAUNCHERS[launcher.resolve()] = (
                name,
                self._state,
                header,
            )

    def _set(self, key, value):
        self._data[key] = value
        self._state.write_text(json.dumps(self._data), encoding="utf-8")

    @property
    def records(self) -> str:
        return self._data["records"]

    @records.setter
    def records(self, value: str) -> None:
        self._set("records", value)

    @property
    def fail(self) -> str:
        return self._data["fail"]

    @fail.setter
    def fail(self, value: str) -> None:
        self._set("fail", value)

    @property
    def runs(self) -> list[dict]:
        log = Path(self._data["log"])
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]  # fmt: skip

    @property
    def calls(self) -> list[list[str]]:
        return [run["argv"] for run in self.runs]

    def clear(self) -> None:
        Path(self._data["log"]).unlink(missing_ok=True)


def _long_read_ref(tmp_path: Path) -> Path:
    global _LONG_READ_REF_TEMPLATE
    if _LONG_READ_REF_TEMPLATE is None:
        entry = _atomic_template_dir(
            "long_read_ref",
            ("long_read_ref.fa", "long_read_ref.fa.fai"),
            lambda d: write_fasta(d / "long_read_ref.fa", {"chr1": "ACGT" * 15_000}),
        )
        if entry is not None:
            _LONG_READ_REF_TEMPLATE = entry / "long_read_ref.fa"
    if _LONG_READ_REF_TEMPLATE is not None:
        tmp_path.mkdir(parents=True, exist_ok=True)
        dst = tmp_path / "ref.fa"
        shutil.copyfile(_LONG_READ_REF_TEMPLATE, dst)
        shutil.copyfile(Path(f"{_LONG_READ_REF_TEMPLATE}.fai"), Path(f"{dst}.fai"))
        return dst
    return write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 15_000})


def _long_read_bam(tmp_path: Path, name: str = "hifi", platform: str = "") -> str:
    """A real one-read BAM, its read group naming ``platform`` if given."""
    cached = _LONG_READ_BAM_TEMPLATES.get(platform)
    if cached is not None:
        dst = tmp_path / f"{name}.bam"
        shutil.copyfile(cached, dst)
        shutil.copyfile(Path(f"{cached}.bai"), Path(f"{dst}.bai"))
        return str(dst)
    group = [f"@RG\tID:1\tSM:S\tPL:{platform}"] if platform else []
    tag = "\tRG:Z:1" if platform else ""
    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:60000",
        *group,
        f"r1\t0\tchr1\t100\t60\t4M\t*\t0\t0\tACGT\tIIII{tag}",
    ]
    bam_name = f"lr_{platform or 'none'}.bam"
    entry = _atomic_template_dir(
        f"lr_{platform or 'none'}",
        (bam_name, f"{bam_name}.bai"),
        lambda d: sam_to_bam(lines, d / bam_name),
    )
    if entry is not None:
        built = entry / bam_name
        _LONG_READ_BAM_TEMPLATES[platform] = built
        dst = tmp_path / f"{name}.bam"
        shutil.copyfile(built, dst)
        shutil.copyfile(Path(f"{built}.bai"), Path(f"{dst}.bai"))
        return str(dst)
    return sam_to_bam(lines, tmp_path / f"{name}.bam")


def _sv(bam: str, ref: str, outdir: Path, check: bool = True, **options):
    params = CallSvParams(
        input=Path(bam), ref=Path(ref), outdir=outdir, threads=1, **options
    )
    return api.call.sv(params, check=check)


@pytest.fixture
def long_read(tmp_path, monkeypatch):
    """(callers, bam, ref) with pbsv and Sniffles 'installed'."""
    require_bare_name_fakes()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    callers = _LongReadCallers(bindir)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    ref = _long_read_ref(tmp_path)
    return callers, _long_read_bam(tmp_path), str(ref)


@needs_htslib
def test_pacbio_runs_pbsv_discover_then_call(tmp_path, long_read):
    callers, bam, ref = long_read
    repeats = tmp_path / "trf.bed"
    repeats.write_text("chr1\t0\t100\n", encoding="utf-8")
    out = tmp_path / "out"
    _run("sv", bam, ref, out, "--pacbio", "--tandem-repeats", str(repeats))

    discover, call = callers.calls
    assert discover[:2] == ["pbsv", "discover"]
    assert discover[discover.index("--tandem-repeats") + 1] == str(repeats)
    assert "--hifi" in discover and "--region" not in discover
    assert discover[-2] == bam
    assert call[:4] == ["pbsv", "call", "-j", "1"] and "--ccs" in call
    assert call[-3] == ref
    assert _records(out / "hifi_sv.pbsv.vcf.gz") == [("chr1", "30000", "32000")]
    assert caller_output_names(out) == [
        "hifi_sv.pbsv.vcf.gz",
        "hifi_sv.pbsv.vcf.gz.tbi",
    ]


@needs_htslib
def test_pbsv_calls_a_region_against_an_uncompressed_reference(tmp_path, long_read):
    callers, bam, _ref = long_read
    ref = tmp_path / "gz" / "ref.fa"
    write_fasta(ref, {"chr1": "ACGT" * 15_000})
    run_command([get_tool_path("bgzip"), "-i", str(ref)])
    run_command([get_tool_path("samtools"), "faidx", f"{ref}.gz"])
    ref.with_suffix(".fa.fai").unlink()
    out = tmp_path / "out"

    _run("sv", bam, f"{ref}.gz", out, "--pacbio", "--region", "chr1")

    discover, call = callers.runs
    for run in (discover, call):
        argv = run["argv"]
        # contract: pbsv discovers and calls only the region asked for
        assert argv[argv.index("--region") + 1] == "chr1"
    # pbsv call can't read .fa.gz: it got a plain FASTA, since removed.
    assert call["reference"] == ">"
    assert not Path(call["argv"][-3]).exists()
    assert caller_output_names(out) == [
        "hifi_sv.pbsv.vcf.gz",
        "hifi_sv.pbsv.vcf.gz.tbi",
    ]


@needs_htslib
def test_pbsv_reads_a_cram_decoded_with_the_given_reference(tmp_path, long_read):
    # #636: pbsv takes no reference, so its htslib would look the CRAM's up
    # by itself: at a stale UR: path, or on a reference server.
    callers, bam, ref = long_read
    cram = tmp_path / "hifi.cram"
    samtools = get_tool_path("samtools")
    run_command([samtools, "view", "-C", "-T", ref, "-o", str(cram), bam])
    moved = _long_read_ref(tmp_path / "moved")
    for path in Path(ref).parent.glob("ref.fa*"):
        path.unlink()
    out = tmp_path / "out"

    _run("sv", str(cram), str(moved), out, "--pacbio")

    discover = callers.runs[0]
    assert discover["reads"] == "BAM"
    assert not Path(discover["argv"][-2]).exists()
    assert _records(out / "hifi_sv.pbsv.vcf.gz") == [("chr1", "30000", "32000")]


@needs_htslib
@pytest.mark.parametrize("pacbio", [True, False])
def test_pacbio_falls_back_to_sniffles_without_pbsv(tmp_path, request, pacbio):
    # #852: detected PacBio reads fall back the same way as --pacbio.
    bindir = only_tools(request, "samtools", "bcftools", "bgzip", "tabix")
    callers = _LongReadCallers(bindir, tools=("sniffles",))
    ref = _long_read_ref(tmp_path)
    out = tmp_path / "out"
    bam = _platform_bam(tmp_path, "PACBIO")
    result = _sv(bam, str(ref), out, pacbio=pacbio)
    assert [c[0] for c in callers.calls] == ["sniffles"]
    assert "pbsv not installed" in str(result.metrics["caller_reason"])
    assert _records(out / "pacbio_sv.sniffles.vcf.gz") == [("chr1", "30000", "32000")]


@needs_htslib
def test_sniffles_takes_a_region_as_a_bed_file(tmp_path, long_read):
    callers, bam, ref = long_read
    out = tmp_path / "out"
    _run("sv", bam, ref, out, "--caller", "sniffles", "--region", "chr1")
    # Sniffles2 --regions takes a BED file, not a region string.
    (run,) = callers.runs
    assert run["bed"] == "chr1\t0\t60000\n"
    assert caller_output_names(out) == [
        "hifi_sv.sniffles.vcf.gz",
        "hifi_sv.sniffles.vcf.gz.tbi",
    ]


@needs_htslib
@pytest.mark.parametrize("bed", [False, True])
def test_sniffles_1250_calls_and_checks_every_region(tmp_path, long_read, bed):
    callers, bam, ref = long_read
    region = "chr1:1-10,chr1:20,000-40,000"
    if bed:
        region = str(tmp_path / "targets.bed")
        Path(region).write_text("track name=targets\nchr1\t0\t10\nchr1\t19999\t40000\n", encoding="utf-8")  # fmt: skip
    result = _sv(bam, ref, tmp_path, caller="sniffles", region=region, qc_min_depth=7)
    (run,) = callers.runs
    assert run["bed"].splitlines() == ["chr1\t0\t10", "chr1\t19999\t40000"]
    assert _near_deletion(_records(tmp_path / "hifi_sv.sniffles.vcf.gz"))
    (low,) = [w for w in result.warnings if w.code == "low_coverage"]
    assert low.details == {"target": "autosomes", "depth": 0.0, "threshold": 7}


@needs_htslib
@pytest.mark.parametrize("suffix", ["", ".bed", ".bedpe", ".bedpe.gz"])
def test_pbsv_1250_rejects_multi_region_before_any_call(tmp_path, long_read, suffix):
    callers, bam, ref = long_read
    region = f"targets{suffix}" if suffix else "chr1:1-10,chr1:20000-40000"
    message = "BEDPE is not supported" if "bedpe" in suffix else "one region only"
    out = tmp_path / "out"
    with pytest.raises(UsageError, match=message):
        _run("sv", bam, ref, out, "--caller", "pbsv", "--region", region)
    result = _combined_call(
        bam, ref, out, region, types="snp,sv", sv_caller="pbsv", ploidy="2", check=False
    )
    assert result.exit_code == 2
    assert result.error and message in result.error.message
    assert not callers.calls
    assert not list(out.glob("*.vcf*"))


@needs_htslib
def test_pbsv_without_pacbio_uses_default_thresholds(tmp_path, long_read):
    callers, bam, ref = long_read
    _run("sv", bam, ref, tmp_path / "out", "--caller", "pbsv")
    discover, call = callers.calls
    assert "--hifi" not in discover and "--ccs" not in call


@needs_htslib
def test_pbsv_failures_are_reported(tmp_path, long_read):
    callers, bam, ref = long_read
    with pytest.raises(WGSExtractError, match="--tandem-repeats"):
        _run("sv", bam, ref, tmp_path / "out", "--caller", "pbsv",
             "--tandem-repeats", str(tmp_path / "missing.bed"))  # fmt: skip
    assert callers.calls == []
    callers.fail = "pbsv"
    with pytest.raises(WGSExtractError, match="PacBio SV calling failed .* 3"):
        _run("sv", bam, ref, tmp_path / "out", "--caller", "pbsv")
    assert not list((tmp_path / "out").iterdir())


@needs_htslib
def test_pacbio_prefers_pbsv_when_installed(tmp_path, long_read):
    callers, bam, ref = long_read
    _run("sv", bam, ref, tmp_path / "out", "--pacbio")
    assert [c[0] for c in callers.calls] == ["pbsv", "pbsv"]
    callers.clear()
    _run("sv", bam, ref, tmp_path / "out", "--pacbio", "--caller", "sniffles")
    assert [c[0] for c in callers.calls] == ["sniffles"]


@needs_htslib
def test_sniffles_whole_genome_and_its_warnings(tmp_path, long_read, caplog):
    callers, bam, ref = long_read
    out = tmp_path / "out"
    _run("sv", bam, ref, out, "--caller", "sniffles")
    (cmd,) = callers.calls
    assert "--regions" not in cmd
    assert cmd[cmd.index("--reference") + 1] == ref
    assert cmd[cmd.index("--threads") + 1] == "1"
    assert _records(out / "hifi_sv.sniffles.vcf.gz") == [("chr1", "30000", "32000")]

    callers.records = ""
    with caplog.at_level(logging.WARNING):
        _run("sv", bam, ref, tmp_path / "empty", "--caller", "sniffles")
    assert "No variants were called" in caplog.text

    callers.fail = "sniffles"
    with pytest.raises(WGSExtractError, match="Sniffles SV calling failed"):
        _run("sv", bam, ref, out, "--caller", "sniffles", "--region", "chr1:1-100")
    with pytest.raises(WGSExtractError, match="Invalid region"):
        _run("sv", bam, ref, out, "--caller", "sniffles", "--region", "chr1:9-2")


def _platform_bam(tmp_path: Path, platform: str) -> str:
    """A real one-read BAM whose read group names the sequencing platform."""
    return _long_read_bam(tmp_path, platform.lower(), platform)


@needs_htslib
@pytest.mark.parametrize("flags", [[], ["--ont"], ["--long-read"]])
def test_ont_input_runs_sniffles_by_default(tmp_path, long_read, flags, caplog):
    callers, _bam, ref = long_read
    caplog.set_level(logging.INFO)
    bam = _platform_bam(tmp_path, "ONT")
    repeats = tmp_path / "trf.bed"
    repeats.write_text("chr1\t0\t100\n", encoding="utf-8")
    out = tmp_path / "out"
    _run("sv", bam, ref, out, *flags, "--tandem-repeats", str(repeats))
    (cmd,) = callers.calls
    assert cmd[0] == "sniffles" and cmd[cmd.index("--input") + 1] == bam
    assert cmd[cmd.index("--tandem-repeats") + 1] == str(repeats)
    assert _records(out / "ont_sv.sniffles.vcf.gz") == [("chr1", "30000", "32000")]
    # #299: the log named Delly while Sniffles ran.
    assert "Calling SVs using sniffles" in caplog.text
    assert "delly" not in caplog.text.lower()


@needs_htslib
@pytest.mark.parametrize(
    "flags",
    [
        ["--caller", "pbsv"],
        ["--ont", "--caller", "pbsv"],
        ["--long-read", "--caller", "pbsv"],
        ["--pacbio", "--caller", "pbsv"],
        ["--pacbio"],
    ],
)
def test_pbsv_is_refused_for_ont_reads(tmp_path, long_read, flags):
    callers, _bam, ref = long_read
    bam = _platform_bam(tmp_path, "ONT")
    with pytest.raises(WGSExtractError, match="pbsv is PacBio-only"):
        _run("sv", bam, ref, tmp_path / "out", *flags)
    assert callers.calls == []


@needs_htslib
@pytest.mark.parametrize(
    ("readtypes", "hifi"),
    [
        ([""], True),
        (["READTYPE=SUBREAD"], False),
        # A group without READTYPE may be HiFi: not all subreads.
        (["READTYPE=SUBREAD", ""], True),
    ],
)
def test_detected_pacbio_defaults_to_a_long_read_caller(
    tmp_path, long_read, readtypes, hifi
):
    # #852: PacBio input detected from its read group still ran Delly, a
    # short-read caller, unless --pacbio was passed.
    callers, _bam, ref = long_read
    groups = [
        f"@RG\tID:{i}\tSM:S\tPL:PACBIO" + (f"\tDS:{ds}" if ds else "")
        for i, ds in enumerate(readtypes)
    ]
    bam = sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:60000", *groups,
         "r1\t0\tchr1\t100\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:0"],
        tmp_path / "pacbio.bam",
    )  # fmt: skip
    kind = "HiFi" if hifi else "CLR"
    result = _sv(bam, ref, tmp_path / "out")
    assert result.metrics["caller"] == "pbsv"
    assert result.metrics["caller_reason"] == f"detected PacBio {kind} reads"
    (out,) = [o for o in result.outputs if o.role == "structural_variants"]
    assert _records(Path(out.path)) == [("chr1", "30000", "32000")]
    discover, call = callers.calls
    # contract: HiFi reads get pbsv's CCS thresholds, subreads (CLR) don't
    assert ("--hifi" in discover, "--ccs" in call) == (hifi, hifi)

    if readtypes == [""]:
        # Explicit choices still win: --long-read picks Sniffles, --caller pbsv.
        callers.clear()
        result = _sv(bam, ref, tmp_path / "lr", long_read=True)
        assert result.metrics["caller"] == "sniffles"
        callers.clear()
        result = _sv(bam, ref, tmp_path / "pb", long_read=True, caller="pbsv")
        assert result.metrics["caller_reason"] == "--caller"
        assert [c[:2] for c in callers.calls] == [
            ["pbsv", "discover"],
            ["pbsv", "call"],
        ]


@needs_htslib
@pytest.mark.parametrize("pacbio", [True, False])
def test_pacbio_without_pbsv_or_sniffles_refuses(tmp_path, request, pacbio):
    # #852: the long-read default is checked, never installed.
    only_tools(request, "samtools", "bcftools", "bgzip", "tabix")
    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, "PACBIO")
    failed = _sv(bam, ref, tmp_path / "out", check=False, pacbio=pacbio)
    assert failed.exit_code == 3 and failed.error is not None
    assert failed.error.kind == "missing_dependency"
    assert "neither pbsv nor Sniffles is installed" in failed.error.message
    assert "pacbio Pixi environment" in failed.error.message
    assert "Sniffles on Linux and macOS" in failed.error.message
    assert "pbsv on Linux x64 only" in failed.error.message
    assert "uses pbsv if present, otherwise Sniffles" in failed.error.message
    assert "--caller delly" in failed.error.message
    assert not failed.outputs


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--ont", "--pacbio"], "cannot be combined"),
        (["--ont", "--caller", "delly"], "--ont selects a long-read"),
        (["--long-read", "--caller", "delly"], "--long-read selects a long-read"),
        (["--pacbio", "--caller", "delly"], "--pacbio selects a long-read"),
    ],
)
def test_contradictory_long_read_flags_are_rejected(tmp_path, flags, message):
    bam = tmp_path / "reads.bam"
    bam.write_bytes(b"")
    with pytest.raises(WGSExtractError, match=message):
        _run("sv", str(bam), str(tmp_path / "ref.fa"), tmp_path / "out", *flags)


@needs_htslib
@pytest.mark.parametrize("platform", ["ONT", "PACBIO"])
def test_explicit_delly_on_long_reads_warns(tmp_path, long_read, platform):
    # The override stays deliberate and visible on the manifest (Delly itself
    # can't estimate a library from one read, so the run fails afterwards).
    callers, _bam, ref = long_read
    bam = _platform_bam(tmp_path, platform)
    result = _sv(bam, ref, tmp_path / "out", check=False, caller="delly")
    assert (result.metrics["caller"], result.metrics["caller_reason"]) == (
        "delly",
        "--caller",
    )
    (warning,) = [w for w in result.warnings if w.code == "short_read_sv_caller"]
    assert "not validated" in warning.message
    assert callers.calls == []


_FAKE_CNV_VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=60000>\n"
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
    '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="Type">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    "chr1\t30000\tCNV1\tN\t<DEL>\t.\tPASS\tSVTYPE=DEL;END=32000\tGT\t0/1\n"
)


def _install_fake_cnv_callers(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    """Put fake cnvpytor, spectre, and mosdepth tools on PATH and return the log path."""
    log_path = tmp_path / "cnv_calls.jsonl"
    bin_dir = only_tools(request, "samtools", "bcftools", "bgzip", "tabix")

    python_tool(
        bin_dir,
        "cnvpytor",
        f"""\
import json, pathlib, sys
args = sys.argv[1:]
if args == ["--help"]:
    print("usage: cnvpytor [-h]")
    raise SystemExit(0)
stdin_text = ""
if "-view" in args:
    stdin_text = sys.stdin.read()
    for line in stdin_text.splitlines():
        if line.startswith("set print_filename "):
            out = pathlib.Path(line.split("set print_filename ", 1)[1].strip())
            out.write_text({_FAKE_CNV_VCF!r}, encoding="utf-8")
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "cnvpytor", "args": args, "stdin": stdin_text}}) + "\\n")
""",
    )
    python_tool(
        bin_dir,
        "mosdepth",
        f"""\
import gzip, json, pathlib, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("mosdepth 0.3.14")
    raise SystemExit(0)
prefix = args[-2]
with gzip.open(prefix + ".regions.bed.gz", "wt", encoding="utf-8") as fh:
    fh.write("chr1\\t0\\t1000\\t30.0\\n")
pathlib.Path(prefix + ".regions.bed.gz.csi").write_bytes(b"CSI")
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "mosdepth", "args": args}}) + "\\n")
""",
    )
    python_tool(
        bin_dir,
        "spectre",
        f"""\
import gzip, json, pathlib, sys
args = sys.argv[1:]
if args == ["version"]:
    print("Spectre version: 0.2.1")
    raise SystemExit(0)
out_dir = pathlib.Path(args[args.index("--output-dir") + 1])
sample_id = args[args.index("--sample-id") + 1]
out_dir.mkdir(parents=True, exist_ok=True)
with gzip.open(out_dir / f"{{sample_id}}_cnv.vcf.gz", "wt", encoding="utf-8") as fh:
    fh.write({_FAKE_CNV_VCF!r} + "\\n\\n")
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"tool": "spectre", "args": args}}) + "\\n")
""",
    )
    return log_path


def _read_cnv_log(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _cnv(bam: str, ref: str, outdir: Path, check: bool = True, **options: Any):
    params = CallCnvParams(
        input=Path(bam), ref=Path(ref), outdir=outdir, threads=1, **options
    )
    return api.call.cnv(params, check=check)


def _write_indexed_snv_vcf(
    path: Path, samples: tuple[str, ...] = ("S",), *, contig_len: int = 60000
) -> Path:
    plain = path.with_suffix("")
    header = (
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={contig_len}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
        + "chr1\t1000\t.\tA\tG\t50\tPASS\t.\tGT\t"
        + "\t".join(["0/1"] * len(samples))
        + "\n"
    )
    plain.write_text(header, encoding="utf-8", newline="\n")
    with path.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["tabix", "-f", "-p", "vcf", str(path)])
    plain.unlink()
    return path


@needs_htslib
def test_call_cnv_cnvpytor_rd_and_baf_vcf(
    tmp_path: Path, request: pytest.FixtureRequest
):
    log_path = _install_fake_cnv_callers(tmp_path, request)
    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, "ILLUMINA")
    snv_vcf = _write_indexed_snv_vcf(tmp_path / "snps.vcf.gz", samples=("OTHER", "S"))

    out_rd = tmp_path / "out with spaces"
    result_rd = _cnv(bam, ref, out_rd, caller="cnvpytor", bin_size=5000)
    assert result_rd.metrics["caller"] == "cnvpytor"
    assert result_rd.metrics["caller_reason"] == "--caller"
    (out_file,) = [o for o in result_rd.outputs if o.role == "copy_number_variants"]
    assert Path(out_file.path).name.endswith("_cnv.cnvpytor.vcf.gz")
    assert _records(Path(out_file.path)) == [("chr1", "30000", "32000")]
    rd_calls = _read_cnv_log(log_path)
    assert any("-rd" in c["args"] for c in rd_calls)
    assert any("-gc" in c["args"] for c in rd_calls)
    assert any("-call" in c["args"] and "5000" in c["args"] for c in rd_calls)
    assert not any("-vcf" in c["args"] for c in rd_calls)

    log_path.unlink()
    out_baf = tmp_path / "out_baf"
    result_baf = _cnv(
        bam,
        ref,
        out_baf,
        caller="cnvpytor",
        vcf_input=snv_vcf,
        region="chr1:25000-35000",
    )
    assert result_baf.metrics["caller"] == "cnvpytor"
    baf_calls = _read_cnv_log(log_path)
    rd_call = [c for c in baf_calls if "-rd" in c["args"]][0]
    assert str(Path(bam).resolve()) in rd_call["args"]
    vcf_call = [c for c in baf_calls if "-vcf" in c["args"]][0]
    assert "-sample" in vcf_call["args"] and "S" in vcf_call["args"]
    assert any("-baf" in c["args"] and "10000" in c["args"] for c in baf_calls)
    assert any("-call" in c["args"] and "combined" in c["args"] for c in baf_calls)
    view_call = [c for c in baf_calls if "-view" in c["args"]][-1]
    assert "set callers combined_mosaic" in view_call["stdin"]
    assert "set print_filename cnvpytor.vcf" in view_call["stdin"]


@needs_tools("samtools")
def test_call_cnv_cnvpytor_rejects_bad_bin_size(tmp_path: Path):
    bam = tmp_path / "reads.bam"
    sam_to_bam(["@SQ\tSN:chr1\tLN:100"], bam)
    with pytest.raises(UsageError, match="multiple of 100"):
        _run(
            "cnv",
            str(bam),
            str(tmp_path / "ref.fa"),
            tmp_path / "out",
            "--caller",
            "cnvpytor",
            "--bin-size",
            "50",
        )


@needs_htslib
@pytest.mark.parametrize("platform", ["ONT", "PACBIO"])
def test_call_cnv_long_reads_auto_select_spectre(
    tmp_path: Path, request: pytest.FixtureRequest, platform: str
):
    log_path = _install_fake_cnv_callers(tmp_path, request)
    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, platform)
    snv_vcf = _write_indexed_snv_vcf(tmp_path / "snps.vcf.gz", samples=("OTHER", "S"))

    result = _cnv(
        bam,
        ref,
        tmp_path / "out",
        vcf_input=snv_vcf,
        ploidy=2,
        region="chr1:25000-35000",
    )
    assert result.metrics["caller"] == "spectre"
    assert "detected" in result.metrics["caller_reason"]
    (out_file,) = [o for o in result.outputs if o.role == "copy_number_variants"]
    assert Path(out_file.path).name.endswith("_cnv.spectre.vcf.gz")
    assert _records(Path(out_file.path)) == [("chr1", "30000", "32000")]

    calls = _read_cnv_log(log_path)
    assert [c["tool"] for c in calls] == ["mosdepth", "spectre"]
    assert str(Path(bam).resolve()) in calls[0]["args"]
    spectre_args = calls[1]["args"]
    assert "CNVCaller" in spectre_args
    snv_passed = spectre_args[spectre_args.index("--snv") + 1]
    assert snv_passed != str(snv_vcf)
    assert "--ploidy" in spectre_args and "2" in spectre_args
    assert "--only-chr" in spectre_args and "chr1" in spectre_args


@needs_htslib
def test_call_cnv_unsanitized_sample_name_stays_inside_scratch(
    tmp_path: Path, request: pytest.FixtureRequest
):
    log_path = _install_fake_cnv_callers(tmp_path, request)
    ref = str(_long_read_ref(tmp_path))
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:60000",
            "@RG\tID:1\tSM:../escape/sample\tPL:ONT",
            "r1\t0\tchr1\t100\t60\t4M\t*\t0\t0\tACGT\tIIII\tRG:Z:1",
        ],
        tmp_path / "weird.bam",
    )
    result = _cnv(bam, ref, tmp_path / "out")
    (out_file,) = [o for o in result.outputs if o.role == "copy_number_variants"]
    samples = run_command(
        ["bcftools", "query", "-l", out_file.path], capture_output=True
    ).stdout.splitlines()
    assert samples == ["../escape/sample"]
    spectre_args = [c for c in _read_cnv_log(log_path) if c["tool"] == "spectre"][0][
        "args"
    ]
    assert spectre_args[spectre_args.index("--sample-id") + 1] == "sample"


@needs_htslib
def test_call_cnv_empty_cnvpytor_vcf_keeps_sample_for_merge(
    tmp_path: Path, request: pytest.FixtureRequest
):
    bin_dir = only_tools(request, "samtools", "bcftools", "bgzip", "tabix")
    empty_vcf = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    python_tool(
        bin_dir,
        "cnvpytor",
        f"""\
import pathlib, sys
args = sys.argv[1:]
if args == ["--help"]:
    print("usage: cnvpytor [-h]")
    raise SystemExit(0)
if "-view" in args:
    for line in sys.stdin.read().splitlines():
        if line.startswith("set print_filename "):
            out = pathlib.Path(line.split("set print_filename ", 1)[1].strip())
            out.write_text({empty_vcf!r}, encoding="utf-8", newline="\\n")
""",
    )
    from wgsextract_cli.commands.vcf.merge import merge_vcfs

    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, "ILLUMINA")
    snv_vcf = _write_indexed_snv_vcf(tmp_path / "snps.vcf.gz", samples=("S",))
    result = _cnv(bam, ref, tmp_path / "out", caller="cnvpytor")
    (cnv_out,) = [o for o in result.outputs if o.role == "copy_number_variants"]
    merged = tmp_path / "merged.vcf.gz"
    merge_vcfs([str(snv_vcf), cnv_out.path], str(merged))
    samples = run_command(
        ["bcftools", "query", "-l", str(merged)], capture_output=True
    ).stdout.splitlines()
    assert samples == ["S"]


def test_call_cnv_and_call_all_tool_resolution():
    import argparse

    from wgsextract_cli.commands._readiness_tools import command_tools

    assert "delly" in command_tools(argparse.Namespace(_command="call cnv"))
    spectre_tools = command_tools(
        argparse.Namespace(_command="call cnv", caller="spectre")
    )
    assert {"spectre", "mosdepth"}.issubset(spectre_tools)
    all_spectre = command_tools(
        argparse.Namespace(_command="call all", types="cnv", cnv_caller="spectre")
    )
    assert {"spectre", "mosdepth"}.issubset(all_spectre)
    all_cnvpytor = command_tools(
        argparse.Namespace(_command="call all", types="snp,cnv", cnv_caller="cnvpytor")
    )
    assert "cnvpytor" in all_cnvpytor


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--ont", "--pacbio"], "cannot be combined"),
        (["--ont", "--caller", "delly"], "--ont selects the long-read"),
        (["--pacbio", "--caller", "cnvpytor"], "--pacbio selects the long-read"),
        (["--long-read", "--caller", "delly"], "--long-read selects the long-read"),
        (["--long-read", "--caller", "cnvpytor"], "--long-read selects the long-read"),
    ],
)
def test_call_cnv_contradictory_flags_rejected(
    tmp_path: Path, flags: list[str], message: str
):
    bam = tmp_path / "reads.bam"
    bam.write_bytes(b"")
    with pytest.raises(WGSExtractError, match=message):
        _run("cnv", str(bam), str(tmp_path / "ref.fa"), tmp_path / "out", *flags)


@needs_htslib
@pytest.mark.parametrize("caller", ["delly", "cnvpytor"])
def test_call_cnv_explicit_short_read_caller_on_ont_warns(
    tmp_path: Path, request: pytest.FixtureRequest, caller: str
):
    _install_fake_cnv_callers(tmp_path, request)
    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, "ONT")
    result = _cnv(bam, ref, tmp_path / "out", check=False, caller=caller)
    assert (result.metrics["caller"], result.metrics["caller_reason"]) == (
        caller,
        "--caller",
    )
    (warning,) = [w for w in result.warnings if w.code == "short_read_cnv_caller"]
    assert "not validated" in warning.message


@needs_htslib
def test_call_all_routes_cnv_caller(tmp_path: Path, request: pytest.FixtureRequest):
    log_path = _install_fake_cnv_callers(tmp_path, request)
    ref = str(_long_read_ref(tmp_path))
    bam = _platform_bam(tmp_path, "ILLUMINA")
    result = api.call.all(
        CallAllParams(
            input=Path(bam),
            ref=Path(ref),
            outdir=tmp_path / "out",
            threads=1,
            types="cnv",
            cnv_caller="cnvpytor",
        )
    )
    (out_file,) = [o for o in result.outputs if o.role == "copy_number_variants"]
    assert Path(out_file.path).name.endswith("_cnv.cnvpytor.vcf.gz")
    assert any(c["tool"] == "cnvpytor" for c in _read_cnv_log(log_path))


def test_delly_safe_paths_resolves_relative_symlink_targets(tmp_path, monkeypatch):
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(tmp_path / "absent")
    except OSError as error:
        if error.errno in {errno.ENOSYS, errno.ENOTSUP} or (
            os.name == "nt" and getattr(error, "winerror", None) == 1314
        ):
            pytest.skip(f"Symlinks unavailable: {error}")
        raise
    probe.unlink()
    monkeypatch.chdir(tmp_path)
    folder = Path("data set")
    folder.mkdir()
    for name in ("ref.fa", "ref.fa.fai", "sample.bam", "sample.bam.bai"):
        (folder / name).write_text(name)
    with structural._delly_safe_paths(
        str(folder / "ref.fa"), str(folder / "sample.bam"), "calls.bcf"
    ) as (ref, bam, _):
        assert Path(ref).read_text(encoding="utf-8") == "ref.fa"
        assert Path(bam).read_text(encoding="utf-8") == "sample.bam"
        assert Path(bam + ".bai").read_text(encoding="utf-8") == "sample.bam.bai"
