"""BAM and VCF repair on tiny files read back with samtools/bcftools."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes.in_process_cli import run_cli_in_process
from tests.htslib_helpers import bgzip_index, needs_htslib, write_fasta
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_GENOME = "ACGTTGCAAC" * 30  # 300 bp
_SEQ, _QUAL = _GENOME[100:120], "ABCDEFGHIJKLMNOPQRST"

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_CACHE_DIR: Path | None = None


def _load_pysam() -> Any:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        with _PYSAM_LOCK:
            if _PYSAM_MOD is _PYSAM_SENTINEL:
                try:
                    import pysam as mod
                except ImportError:  # pragma: no cover - Windows/minimal fallback
                    mod = None
                _PYSAM_MOD = mod
    return _PYSAM_MOD


def _shared_basetemp_cache(
    tmp_path_factory: pytest.TempPathFactory, namespace: str
) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    return shared_basetemp_cache(tmp_path_factory, namespace)


@pytest.fixture(autouse=True)
def _fast_repair_ftdna_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    global _CACHE_DIR
    _CACHE_DIR = _shared_basetemp_cache(tmp_path_factory, "repair_ftdna")
    install_session_probe_cache(monkeypatch, tmp_path_factory)


def _tool(*args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        [get_tool_path(args[0]), *args[1:]],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout


def _build_ftdna_bam_and_bai(bam_path: Path) -> None:
    pysam = _load_pysam()
    if pysam is not None:
        header = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chrY", "LN": 300}],
            "RG": [{"ID": "rg1", "SM": "kit123"}],
        }
        with pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
            r1 = pysam.AlignedSegment(out.header)
            r1.query_name = "FTDNA read 7"
            r1.flag = 99
            r1.reference_id = 0
            r1.reference_start = 100
            r1.mapping_quality = 60
            r1.cigar = ((0, 20),)
            r1.next_reference_id = 0
            r1.next_reference_start = 130
            r1.template_length = 50
            r1.query_sequence = _SEQ
            r1.query_qualities = pysam.qualitystring_to_array(_QUAL)
            r1.set_tag("RG", "rg1")
            out.write(r1)

            r2 = pysam.AlignedSegment(out.header)
            r2.query_name = "FTDNA read 9"
            r2.flag = 0
            r2.reference_id = 0
            r2.reference_start = 110
            r2.mapping_quality = 60
            r2.cigar = ((0, 20),)
            r2.next_reference_id = -1
            r2.next_reference_start = -1
            r2.template_length = 0
            r2.query_sequence = _GENOME[110:130]
            r2.query_qualities = pysam.qualitystring_to_array(_QUAL)
            r2.set_tag("RG", "rg1")
            r2.set_tag("NM", 0)
            out.write(r2)

            r3 = pysam.AlignedSegment(out.header)
            r3.query_name = "FTDNA read 7"
            r3.flag = 147
            r3.reference_id = 0
            r3.reference_start = 130
            r3.mapping_quality = 60
            r3.cigar = ((0, 20),)
            r3.next_reference_id = 0
            r3.next_reference_start = 100
            r3.template_length = -50
            r3.query_sequence = _GENOME[130:150]
            r3.query_qualities = pysam.qualitystring_to_array(_QUAL)
            r3.set_tag("RG", "rg1")
            out.write(r3)
        pysam.index(str(bam_path))
        return
    sam_bytes = (
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chrY\tLN:300\n"
        "@RG\tID:rg1\tSM:kit123\n"
        f"FTDNA read 7\t99\tchrY\t101\t60\t20M\t=\t131\t50\t{_SEQ}\t{_QUAL}\tRG:Z:rg1\n"
        f"FTDNA read 9\t0\tchrY\t111\t60\t20M\t*\t0\t0\t{_GENOME[110:130]}\t{_QUAL}"
        "\tRG:Z:rg1\tNM:i:0\n"
        f"FTDNA read 7\t147\tchrY\t131\t60\t20M\t=\t101\t-50\t{_GENOME[130:150]}"
        f"\t{_QUAL}\tRG:Z:rg1\n"
    ).encode()
    sam_tmp = bam_path.with_name(f".{bam_path.name}.{uuid4().hex}.sam")
    samtools = get_tool_path("samtools") or "samtools"
    try:
        sam_tmp.write_bytes(sam_bytes)
        run_command([samtools, "view", "-b", "-o", str(bam_path), str(sam_tmp)])
        run_command([samtools, "index", str(bam_path)])
    finally:
        sam_tmp.unlink(missing_ok=True)


def _ensure_cached_ftdna_bam() -> tuple[Path, Path] | None:
    cache_root = _CACHE_DIR
    if cache_root is None:
        return None
    entry = cache_root / "ftdna_bam_v1"
    ready = entry / ".ready"
    cached_bam = entry / "bigy.bam"
    cached_bai = entry / "bigy.bam.bai"
    if not ready.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not ready.is_file():
                staging = entry.with_name(f".{entry.name}.{uuid4().hex}.tmp")
                staging.mkdir(parents=True, exist_ok=True)
                try:
                    staged_bam = staging / "bigy.bam"
                    _build_ftdna_bam_and_bai(staged_bam)
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staged_bam, cached_bam)
                    shutil.copy2(Path(f"{staged_bam}.bai"), cached_bai)
                    ready_tmp = entry / f".ready.{uuid4().hex}"
                    ready_tmp.write_bytes(b"ok\n")
                    os.replace(ready_tmp, ready)
                finally:
                    try:
                        shutil.rmtree(staging)
                    except FileNotFoundError:
                        pass
    return cached_bam, cached_bai


def _ftdna_bam(
    path: Path,
    fmt: str = "-b",
    ref: Path | None = None,
    *,
    index_to: Path | None = None,
) -> str:
    """A BAM (or CRAM) whose read names have spaces, as FTDNA Big Y BAMs do."""
    # Never cache CRAMs across staging dirs (@SQ UR records staging path).
    if fmt == "-b" and ref is None:
        cached = _ensure_cached_ftdna_bam()
        if cached is not None:
            cached_bam, cached_bai = cached
            shutil.copy2(cached_bam, path)
            if index_to is not None:
                shutil.copy2(cached_bai, index_to)
            return str(path)
    sam = (
        "@HD\tVN:1.6\tSO:coordinate\n@SQ\tSN:chrY\tLN:300\n"
        "@RG\tID:rg1\tSM:kit123\n"
        f"FTDNA read 7\t99\tchrY\t101\t60\t20M\t=\t131\t50\t{_SEQ}\t{_QUAL}\tRG:Z:rg1\n"
        f"FTDNA read 9\t0\tchrY\t111\t60\t20M\t*\t0\t0\t{_GENOME[110:130]}\t{_QUAL}"
        "\tRG:Z:rg1\tNM:i:0\n"
        f"FTDNA read 7\t147\tchrY\t131\t60\t20M\t=\t101\t-50\t{_GENOME[130:150]}"
        f"\t{_QUAL}\tRG:Z:rg1\n"
    )
    ref_opt = ["-T", str(ref)] if ref else []
    _tool("samtools", "view", fmt, *ref_opt, "-o", str(path), "-", stdin=sam)
    if index_to is not None:
        _tool("samtools", "index", str(path), str(index_to))
    return str(path)


def _records(path: str, *opts: str) -> list[list[str]]:
    pysam = _load_pysam()
    if pysam is not None:
        ref_file: str | None = None
        if not opts:
            mode = "rb"
        elif len(opts) == 2 and opts[0] == "-T":
            mode = "rc" if path.endswith(".cram") else "rb"
            ref_file = opts[1]
        else:
            mode = ""
        if mode:
            with pysam.AlignmentFile(path, mode, reference_filename=ref_file) as af:
                return [seg.to_string().split("\t") for seg in af]
    return [
        line.split("\t")
        for line in _tool("samtools", "view", *opts, path).split("\n")
        if line
    ]


def _sam_header(path: str) -> str:
    pysam = _load_pysam()
    if pysam is not None:
        with pysam.AlignmentFile(path, "rb") as af:
            return str(af.header)
    return _tool("samtools", "view", "-H", path)


def _paired_count(path: str) -> int:
    pysam = _load_pysam()
    if pysam is not None:
        with pysam.AlignmentFile(path, "rb") as af:
            return sum(1 for seg in af if seg.is_paired)
    return int(_tool("samtools", "view", "-c", "-f", "1", path).strip())


def test_repair_bam_replaces_spaces_in_read_names_only(tmp_path):
    bam = _ftdna_bam(tmp_path / "bigy.bam")
    run_wgsextract("reads", "repair", "--input", bam, "--outdir", str(tmp_path / "o"))
    out = str(tmp_path / "o" / "bigy_repaired.bam")
    records = _records(out)
    assert [r[0] for r in records] == [
        "FTDNA:read:7",
        "FTDNA:read:9",
        "FTDNA:read:7",
    ]
    assert [r[1:] for r in records] == [r[1:] for r in _records(bam)]
    header = _sam_header(out)
    assert "@SQ\tSN:chrY\tLN:300" in header and "@RG\tID:rg1\tSM:kit123" in header
    # Mates still pair up under the repaired name.
    assert _paired_count(out) == 2


@pytest.mark.parametrize(
    ("source_name", "output_name", "indexed"),
    [("sample.bam", "sample.bam.fixed", True), ("sample.bai", "sample", False)],
)
def test_1896_repair_bam_guards_companions_of_nonstandard_output_names(
    tmp_path: Path, source_name: str, output_name: str, indexed: bool
) -> None:
    source_path = tmp_path / source_name
    protected = Path(f"{source_path}.bai") if indexed else source_path
    source = Path(_ftdna_bam(source_path, index_to=protected if indexed else None))
    before = protected.read_bytes()
    output = tmp_path / output_name

    with pytest.raises(WGSExtractError, match="overwrite.*input"):
        run_wgsextract(
            "reads", "repair", "--input", str(source), "--output", str(output)
        )

    assert protected.read_bytes() == before
    assert not output.exists()


def test_1896_repair_does_not_remove_neighboring_bam_index(tmp_path: Path) -> None:
    source = _ftdna_bam(tmp_path / "source.bam")
    index = tmp_path / "sample.bai"
    _ftdna_bam(tmp_path / "sample.bam", index_to=index)
    before = index.read_bytes()
    output = tmp_path / "sample.fixed"

    with pytest.raises(WGSExtractError, match="may share"):
        run_wgsextract("reads", "repair", "--input", source, "--output", str(output))

    assert index.read_bytes() == before
    assert not output.exists()


def test_repair_bam_reads_cram_with_reference(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chrY": _GENOME})
    cram = _ftdna_bam(tmp_path / "bigy.cram", "-C", ref)
    out = tmp_path / "fixed.bam"
    run_wgsextract(
        "reads", "repair", "--input", cram, "--ref", str(ref), "--output", str(out)
    )
    records = _records(str(out))
    assert [r[9] for r in records] == [r[9] for r in _records(cram, "-T", str(ref))]
    assert records[0][0] == "FTDNA:read:7"


def test_repair_bam_cram_with_missing_reference_fails(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chrY": _GENOME})
    cram = _ftdna_bam(tmp_path / "bigy.cram", "-C", ref)
    Path(ref).unlink()
    library = tmp_path / "reference library"
    library.mkdir()
    result = api.reads.repair(
        api.ReadsRepairParams(input=Path(cram), ref=library), check=False
    )
    assert result.exit_code == 3
    assert result.error is not None
    assert "wgsextract ref get <CODE> --ref " in result.error.message
    assert str(library) in result.error.message

    missing = tmp_path / "no such reference.fa"
    result = api.reads.repair(
        api.ReadsRepairParams(input=Path(cram), ref=missing), check=False
    )
    assert result.exit_code == 3
    assert result.error is not None
    assert f"Reference FASTA not found: {missing}" in result.error.message


def test_repair_bam_unreadable_input_fails_without_output(tmp_path):
    bad = tmp_path / "bad.bam"
    bad.write_text("not a bam\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match="FTDNA BAM repair failed"):
        run_wgsextract("reads", "repair", "--input", str(bad))
    assert not (tmp_path / "bad_repaired.bam").exists()


def test_repair_bam_unreadable_input_names_the_reader(tmp_path):
    bad = tmp_path / "bad.bam"
    bad.write_text("not a bam\n", encoding="utf-8")
    with pytest.raises(WGSExtractError, match=r"samtools view -h \(exit"):
        run_wgsextract("reads", "repair", "--input", str(bad))


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="POSIX non-root"
)
def test_repair_bam_writer_failure_is_reported(tmp_path):
    bam = _ftdna_bam(tmp_path / "ok.bam")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    output = locked / "y.bam"
    try:
        code, _, message = run_cli_in_process(
            [
                "reads",
                "repair",
                "--input",
                bam,
                "--output",
                str(output),
            ]
        )
    finally:
        locked.chmod(0o700)
    assert code == 1
    assert "Permission denied" in message and str(output) in message
    assert list(locked.iterdir()) == []


def test_repair_bam_requires_existing_input(tmp_path):
    with pytest.raises(WGSExtractError, match="does not exist"):
        run_wgsextract("reads", "repair", "--input", str(tmp_path / "x.bam"))


def test_1087_repair_cli_streams_stdin_to_stdout_without_input(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    sam = "@SQ\tSN:chrY\tLN:300\nA B C\t4\t*\t0\t0\t*\t*\t0\t0\tAC\tII\n"
    code, out, err = run_cli_in_process(
        ["--config", str(config), "reads", "repair"], stdin_str=sam
    )
    assert code == 0, err
    assert out == sam.replace("A B C", "A:B:C")

    vcf = "##x=a b\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchr1\t5\t.\tA\tG\t9\tDP=1\t.\n"
    code, out, err = run_cli_in_process(
        ["--config", str(config), "vcf", "repair", "--source", "ftdna"], stdin_str=vcf
    )
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0] == "##x=a b" and lines[-1].split("\t")[6:8] == [
        "DP1",
        "FTDNA_FILTER=DP%3D1",
    ]
    assert any(line.startswith("##FILTER=<ID=DP1,") for line in lines)


_VCF = (
    "##fileformat=VCFv4.2\n##contig=<ID=chrY,length=300>\n"
    '##FILTER=<ID=PASS,Description="All filters passed">\n'
    '##FILTER=<ID=LowQual,Description="low">\n'
    '##FILTER=<ID=q10,Description="q">\n'
    '##INFO=<ID=DP,Number=1,Type=Integer,Description="d">\n'
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="g">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tkit123\n"
    "chrY\t101\trs1\tA\tG\t50\tPASS\tDP=7\tGT\t1\n"
    "chrY\t105\t.\tT\tC\t3\tLow Qual;q<10\tDP=2\tGT\t1\n"
)


def _filters(vcf: Path) -> list[str]:
    pysam = _load_pysam()
    if pysam is not None:
        with pysam.VariantFile(str(vcf)) as vf:
            if len(vf.header.samples) == 1:
                rows = []
                for rec in vf:
                    flt = ";".join(rec.filter.keys()) or "."
                    dp = rec.info.get("DP", ".")
                    sample = rec.samples[0]
                    sep = "|" if sample.phased else "/"
                    gt = sep.join(
                        str(a) if a is not None else "." for a in sample["GT"]
                    )
                    rows.append(f"{rec.pos} {flt} {dp} {gt}")
                return rows
    return _tool(
        "bcftools", "query", "-f", "%POS %FILTER %INFO/DP [%GT]\n", str(vcf)
    ).splitlines()


def _bgzip_index_vcf(plain: Path) -> Path:
    pysam = _load_pysam()
    if pysam is not None:
        gz = Path(f"{plain}.gz")
        pysam.tabix_compress(str(plain), str(gz), force=True)
        pysam.tabix_index(str(gz), preset="vcf", force=True)
        plain.unlink()
        return gz
    return Path(bgzip_index(plain))


def _cached_valid_bcf(dest: Path) -> Path:
    plain_bytes = _VCF.replace("Low Qual;q<10", "LowQual").encode()

    def _build(out_bcf: Path) -> None:
        plain_tmp = out_bcf.with_name(f".{out_bcf.name}.{uuid4().hex}.vcf")
        plain_tmp.write_bytes(plain_bytes)
        try:
            pysam = _load_pysam()
            if pysam is not None:
                with (
                    pysam.VariantFile(str(plain_tmp)) as src,
                    pysam.VariantFile(str(out_bcf), "wb", header=src.header) as dst,
                ):
                    for rec in src:
                        dst.write(rec)
                return
            _tool("bcftools", "view", "-Ob", "-o", str(out_bcf), str(plain_tmp))
        finally:
            plain_tmp.unlink(missing_ok=True)

    cache_root = _CACHE_DIR
    if cache_root is None:
        _build(dest)
        return dest
    entry = cache_root / "kit_bcf_v1"
    ready = entry / ".ready"
    cached_bcf = entry / "kit.bcf"
    if not ready.is_file():
        cache_root.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not ready.is_file():
                staging = entry.with_name(f".{entry.name}.{uuid4().hex}.tmp")
                staging.mkdir(parents=True, exist_ok=True)
                try:
                    staged_bcf = staging / "kit.bcf"
                    _build(staged_bcf)
                    entry.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(staged_bcf, cached_bcf)
                    ready_tmp = entry / f".ready.{uuid4().hex}"
                    ready_tmp.write_bytes(b"ok\n")
                    os.replace(ready_tmp, ready)
                finally:
                    try:
                        shutil.rmtree(staging)
                    except FileNotFoundError:
                        pass
    shutil.copy2(cached_bcf, dest)
    return dest


@pytest.mark.parametrize("suffix", [".vcf", ".vcf.gz"])
def test_1185_uninterpretable_filter_is_not_guessed_into_a_declared_id(
    tmp_path, suffix
):
    # Stripping "Low Qual;q<10" to "LowQual;q10" borrowed the meanings of
    # declared filters the expression may not have had.
    src = tmp_path / "kit.vcf"
    src.write_bytes(_VCF.encode())
    if suffix == ".vcf.gz":
        src = _bgzip_index_vcf(src)
    run_wgsextract("vcf", "repair", "--source", "ftdna", "--input", str(src))
    out = tmp_path / "WGSEv6" / "kit_repaired.vcf"
    assert _filters(out) == ["101 PASS 7 1", "105 FTDNA_UNKNOWN 2 1"]
    assert out.read_text(encoding="utf-8").splitlines()[:7] == _VCF.splitlines()[:7]


@pytest.mark.parametrize("configured_temp", [False, True])
@pytest.mark.parametrize("aliased", [False, True], ids=["direct", "symlink"])
def test_1093_repair_vcf_keeps_its_bcf_working_copy_off_system_temp(
    tmp_path, capsys, monkeypatch, configured_temp, aliased
):
    from tests.cli_result import wgsextract_result
    from tests.test_temp_directory import _python_writes

    bcf = _cached_valid_bcf(tmp_path / "kit.bcf")
    out = tmp_path / "fixed" / "kit.vcf"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    out.parent.mkdir()
    if aliased:
        for folder in (scratch, out.parent):
            actual = folder.with_name(folder.name + "-actual")
            folder.rename(actual)
            try:
                folder.symlink_to(actual, target_is_directory=True)
            except OSError as error:
                pytest.skip(f"Symlinks unavailable: {error}")
    options = ["--tmp-dir", str(scratch)] if configured_temp else []
    selected = scratch if configured_temp else out.parent
    with _python_writes(monkeypatch) as written:
        result = wgsextract_result(
            capsys,
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(bcf),
            "--output",
            str(out),
            *options,
        )
    assert result["status"] == "ok", result["error"]
    assert _filters(out) == ["101 PASS 7 1", "105 LowQual 2 1"]
    # Streaming BCF directly from bcftools view writes no temporary VCF copy
    # and keeps every scratch write under the configured temp or output dir.
    assert not any(path.suffix == ".vcf" for path in written), sorted(map(str, written))
    assert all(
        path.is_relative_to(selected.resolve())
        or path.is_relative_to(out.parent.resolve())
        for path in written
    ), sorted(map(str, written))
    assert not any(p.name.startswith(".wgse") for p in out.parent.iterdir())
    assert list(scratch.iterdir()) == []


def test_repair_vcf_requires_existing_input(tmp_path):
    with pytest.raises(WGSExtractError, match="does not exist"):
        run_wgsextract(
            "vcf", "repair", "--source", "ftdna", "--input", str(tmp_path / "x.vcf")
        )


def test_repair_vcf_in_place_keeps_the_records(tmp_path):
    vcf = tmp_path / "kit.vcf"
    vcf.write_text(_VCF, encoding="utf-8")
    try:
        run_wgsextract(
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(vcf),
            "--output",
            str(vcf),
        )
    except WGSExtractError:
        pass  # refusing is fine; destroying the input is not
    assert vcf.read_text(encoding="utf-8").count("chrY\t") == 2


@pytest.mark.parametrize("link_kind", ["hardlink", "symlink"])
def test_1224_repair_vcf_refuses_output_linked_to_input(tmp_path, link_kind):
    source = tmp_path / "kit.vcf"
    original = _VCF.encode()
    source.write_bytes(original)
    output = tmp_path / "fixed.vcf"
    if link_kind == "hardlink":
        output.hardlink_to(source)
    else:
        try:
            output.symlink_to(source)
        except OSError as error:
            pytest.skip(f"Symlinks unavailable: {error}")

    code, _, err = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(source),
            "--output",
            str(output),
        ]
    )

    assert code == 1
    assert "overwrite the input" in err
    assert output.samefile(source)
    assert source.read_bytes() == output.read_bytes() == original


def test_1224_failed_vcf_repair_preserves_previous_output(tmp_path):
    source = tmp_path / "bad.vcf"
    source.write_text(_VCF + "chrY\t200\t.\tA\n", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    output = dest / "fixed.vcf"
    original = _VCF.replace("Low Qual;q<10", "LowQual").encode()
    output.write_bytes(original)

    code, _, err = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(source),
            "--output",
            str(output),
        ]
    )

    assert code == 1
    assert "columns" in err
    assert output.read_bytes() == original
    assert list(dest.iterdir()) == [output]


def test_1224_repair_vcf_refuses_to_replace_output_symlink(tmp_path):
    source = tmp_path / "kit.vcf"
    source.write_text(_VCF, encoding="utf-8")
    target = tmp_path / "saved.vcf"
    target.write_bytes(b"existing output")
    output = tmp_path / "fixed.vcf"
    try:
        output.symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symlinks unavailable: {error}")

    code, _, err = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(source),
            "--output",
            str(output),
        ]
    )

    assert code == 1
    assert "regular file" in err
    assert output.is_symlink()
    assert target.read_bytes() == b"existing output"


def test_1224_failed_bam_repair_preserves_previous_output(tmp_path):
    source = tmp_path / "bad.bam"
    source.write_text("not a bam\n", encoding="utf-8")
    dest = tmp_path / "dest"
    dest.mkdir()
    output = dest / "fixed.bam"
    _ftdna_bam(output)
    original = output.read_bytes()

    with pytest.raises(WGSExtractError, match="samtools view -h"):
        run_wgsextract(
            "reads", "repair", "--input", str(source), "--output", str(output)
        )
    assert output.read_bytes() == original
    assert list(dest.iterdir()) == [output]


def test_1224_bam_repair_is_reproducible_at_the_same_destination(tmp_path):
    source = _ftdna_bam(tmp_path / "kit.bam")
    output = tmp_path / "fixed.bam"
    args = ["reads", "repair", "--input", source, "--output", str(output)]

    code, _, err = run_cli_in_process(args)
    assert code == 0, err
    first = output.read_bytes()
    code, _, err = run_cli_in_process(args)
    assert code == 0, err

    assert output.read_bytes() == first
    assert _records(str(output))[0][0] == "FTDNA:read:7"


def test_1224_vcf_repair_leaves_index_like_neighbors_alone(tmp_path):
    output = tmp_path / "fixed.vcf"
    source = tmp_path / "fixed.vcf.idx"
    original = _VCF.encode()
    source.write_bytes(original)
    other = tmp_path / "fixed.vcf.tbi"
    other.mkdir()

    code, _, err = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(source),
            "--output",
            str(output),
        ]
    )
    assert code == 0, err

    assert source.read_bytes() == original
    assert other.is_dir()
    assert output.is_file()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and path lengths")
def test_1224_vcf_replacement_preserves_private_mode_and_accepts_long_names(tmp_path):
    source = tmp_path / "kit.vcf"
    source.write_text(_VCF, encoding="utf-8")
    output = tmp_path / ("a" * 220 + ".vcf")
    output.write_bytes(b"previous output")
    output.chmod(0o600)

    code, _, err = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(source),
            "--output",
            str(output),
        ]
    )
    assert code == 0, err

    assert _filters(output) == ["101 PASS 7 1", "105 FTDNA_UNKNOWN 2 1"]
    assert output.stat().st_mode & 0o777 == 0o600


def test_repair_cram_finds_the_reference_beside_it(tmp_path, monkeypatch):
    elsewhere = tmp_path / "made_on_another_machine"
    elsewhere.mkdir()
    ref = write_fasta(elsewhere / "ref.fa", {"chrY": _GENOME})
    kit = tmp_path / "kit"
    kit.mkdir()
    cram = _ftdna_bam(kit / "bigy.cram", "-C", ref)
    shutil.copy(ref, kit / "ref.fa")
    shutil.copy(f"{ref}.fai", kit / "ref.fa.fai")
    shutil.rmtree(elsewhere)
    # Keep htslib off the network: only an (empty) local reference cache.
    monkeypatch.setenv("REF_PATH", str(tmp_path / "no_cache" / "%s"))
    # A configured (here empty) reference library, as every install has.
    (tmp_path / "library").mkdir()
    monkeypatch.setitem(settings, "reference_library", str(tmp_path / "library"))
    run_wgsextract("reads", "repair", "--input", cram)
    assert _records(str(kit / "WGSEv6" / "bigy_repaired.bam"))[0][0] == "FTDNA:read:7"


_CORPUS = Path(__file__).parent / "fixtures" / "ftdna_vcf" / "legacy_filters.vcf"


def _repair_json(capsys, src: Path, out: Path) -> dict:
    del capsys
    _, stdout, _ = run_cli_in_process(
        [
            "vcf",
            "repair",
            "--source",
            "ftdna",
            "--input",
            str(src),
            "--output",
            str(out),
            "--json",
        ]
    )
    return json.loads(stdout)


def _bcftools(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [get_tool_path("bcftools"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _filter_descriptions(vcf: Path) -> dict[str, str]:
    pysam = _load_pysam()
    if pysam is not None:
        with pysam.VariantFile(str(vcf)) as vf:
            header_lines = str(vf.header).splitlines()
    else:
        header_lines = _bcftools("view", "-h", str(vcf)).stdout.splitlines()
    meanings = {}
    for line in header_lines:
        if line.startswith("##FILTER=<"):
            filter_id = re.search(r"[<,]ID=([^,>]+)", line)
            description = re.search(r'Description="([^"]*)"', line)
            assert filter_id and description, line
            meanings[filter_id[1]] = description[1]
    return meanings


def test_1185_legacy_ftdna_filters_become_declared_ids_that_keep_their_meaning(
    tmp_path, capsys
):
    out = tmp_path / "fixed.vcf"
    result = _repair_json(capsys, _CORPUS, out)
    assert result["status"] == "ok", result["error"]
    query = _bcftools(
        "query",
        "-f",
        "%POS %FILTER %INFO/FTDNA_FILTER %INFO/HG %INFO/ISOGG\n",
        str(out),
    )
    # bcftools adds (and warns about) any FILTER the header doesn't declare.
    assert "not defined in the header" not in query.stderr
    rows = {r.split()[0]: r.split()[1:] for r in query.stdout.splitlines()}
    assert {pos: row[0] for pos, row in rows.items()} == {
        "101": "PASS", "102": ".", "103": "DP1", "104": "DPM", "105": "DPF",
        "106": "Q40", "107": "QF", "108": "GTL", "109": "DP1;Q40",
        "110": "LowQual;DP1", "111": "q10;s50", "112": "FTDNA_UNKNOWN",
        "113": "FTDNA_UNKNOWN", "114": "DP1", "115": "PASS", "116": "DP1", "117": ".",
        "118": "VQSRTrancheSNP99.90to100.00+",
    }  # fmt: skip
    assert rows["109"][1] == "DP%3D1,QUAL%3D19.1"  # original evidence kept
    assert rows["112"][1] == "Low%20Coverage"
    assert rows["101"][2:] == ["R-M269", "R1b1a1b"] and rows["111"][2] == "R-L21"

    meanings = _filter_descriptions(out)
    used = {i for row in rows.values() for i in row[0].split(";")} - {"PASS", "."}
    assert used <= meanings.keys()
    assert "single read" in meanings["DP1"] and "below 40" in meanings["Q40"]
    assert "more than 750" in meanings["DPM"] and "unknown" in meanings["s50"]
    assert meanings["LowQual"] == "Low quality"  # the input's own meaning stays
    codes = {w["code"] for w in result["warnings"]}
    assert {"ftdna_vcf_unknown_filter", "ftdna_vcf_undeclared_filter"} <= codes
    assert result["metrics"]["unknown_filter_records"] == 2


def test_1185_already_valid_vcf_is_copied_unchanged(tmp_path, capsys):
    declared = "".join(
        f'##INFO=<ID={key},Number=1,Type=String,Description="{key} haplogroup">\n'
        for key in ("HG", "ISOGG")
    )
    valid = tmp_path / "valid.vcf"
    valid.write_text(
        "".join(
            line
            for line in _CORPUS.read_text(encoding="utf-8").splitlines(keepends=True)
            if line.startswith("#") or line.split("\t")[6] in ("PASS", ".", "LowQual")
        ).replace("#CHROM", declared + "#CHROM"),
        encoding="utf-8",
    )
    out = tmp_path / "fixed.vcf"
    result = _repair_json(capsys, valid, out)
    assert out.read_text(encoding="utf-8") == valid.read_text(encoding="utf-8")
    assert not [w for w in result["warnings"] if w["code"].startswith("ftdna_vcf")]
    assert result["metrics"]["repaired_records"] == 0


def test_1185_mapped_id_already_declared_with_another_meaning_is_renamed(
    tmp_path, capsys
):
    src = tmp_path / "conflict.vcf"
    src.write_text(
        _CORPUS.read_text(encoding="utf-8").replace(
            "##FILTER=<ID=q10,",
            # The declaration's ID isn't its first attribute.
            '##FILTER=<Description="Depth below 1x, in window",ID=DP1>\n'
            "##FILTER=<ID=q10,",
        ),
        encoding="utf-8",
    )
    out = tmp_path / "fixed.vcf"
    result = _repair_json(capsys, src, out)
    meanings = _filter_descriptions(out)
    assert meanings["DP1"] == "Depth below 1x, in window"
    assert "single read" in meanings["DP1_WGSE"]
    filters = _bcftools("query", "-f", "%POS %FILTER\n", str(out)).stdout
    assert "103 DP1_WGSE\n" in filters
    assert any(w["code"] == "ftdna_vcf_id_conflict" for w in result["warnings"])


def test_1185_malformed_record_fails_without_partial_output(
    tmp_path, capsys, monkeypatch
):
    bad = tmp_path / "bad.vcf"
    bad.write_text(
        _CORPUS.read_text(encoding="utf-8") + "chrY\t200\t.\tA\n", encoding="utf-8"
    )
    out = tmp_path / "fixed.vcf"
    result = _repair_json(capsys, bad, out)
    assert result["status"] == "failed" and "Line 29" in result["error"]["message"]
    assert not out.exists()

    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    code, stream_out, _ = run_cli_in_process(
        ["--config", str(config), "vcf", "repair", "--source", "ftdna"],
        stdin_str=bad.read_text(encoding="utf-8"),
    )
    assert code != 0 and stream_out == ""


def test_1185_bare_carriage_return_in_a_streamed_record_is_not_split(
    tmp_path, monkeypatch
):
    # Replaying the spool split a record at a bare CR and crashed after the
    # header had been written to stdout.
    from wgsextract_cli.commands.vcf import repair_ftdna as repair_cmd

    config = tmp_path / "config.toml"
    config.write_text("", encoding="utf-8")
    vcf = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\nchrY\t5\t.\tA\tG\t9\tDP=1\tX=a\rb\n"
    raw_stream = io.StringIO()
    real_repair_vcf_stream = repair_cmd.repair_vcf_stream

    class _RawTee:
        def __init__(self, target):
            self._target = target

        def write(self, data: str) -> int:
            raw_stream.write(data)
            return self._target.write(data)

        def writelines(self, lines) -> None:
            for line in lines:
                self.write(line)

        def flush(self) -> None:
            self._target.flush()

        def __getattr__(self, name: str):
            return getattr(self._target, name)

    def _capture_repair_vcf_stream(src, dst):
        return real_repair_vcf_stream(src, _RawTee(dst))

    monkeypatch.setattr(repair_cmd, "repair_vcf_stream", _capture_repair_vcf_stream)
    code, _, err = run_cli_in_process(
        ["--config", str(config), "vcf", "repair", "--source", "ftdna"],
        stdin_str=vcf,
    )
    assert code == 0, err
    record = raw_stream.getvalue().split("\n")[-2].split("\t")
    assert record[6:8] == ["DP1", "X=a\rb;FTDNA_FILTER=DP%3D1"]


def test_repair_reaps_reader_when_writer_cannot_launch(tmp_path, monkeypatch):
    from wgsextract_cli.commands.reads import repair

    children = []

    def launch(command, **kwargs):
        if children:
            return subprocess.Popen([str(tmp_path / "missing-writer")], **kwargs)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"], **kwargs
        )
        children.append(proc)
        return proc

    monkeypatch.setattr(repair, "popen", launch)
    source = tmp_path / "input.bam"
    source.write_bytes(b"input")
    try:
        with pytest.raises(FileNotFoundError):
            repair.repair_bam_file(
                api.ReadsRepairParams(input=source, outdir=tmp_path / "out")
            )
        assert len(children) == 1
        children[0].wait(timeout=3)
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
