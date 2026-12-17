"""Regression tests for #2633: haploid non-PAR chrX reference evidence for PharmCAT."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import zlib
from functools import lru_cache
from pathlib import Path

import pytest

from tests.fakes.in_process_callers import install_in_process_caller_fakes
from tests.htslib_helpers import needs_htslib
from tests.test_pharmcat import FAKE_PIPELINE, _vcf, _view
from tests.test_pharmcat import pharmcat_env as pharmcat_env
from tests.test_pharmcat_resources import update_positions
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.pharmcat_resources import REFERENCE_FASTA
from wgsextract_cli.core.raw.diploid_codes import DIPLOID_FASTA_FORMAT_VERSION
from wgsextract_cli.core.sample_workspace import SampleWorkspace
from wgsextract_cli.core.sex_inference import coverage_windows, nonpar_interval
from wgsextract_cli.core.utils import popen, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_GRCH38_LENGTHS = {
    "chr1": 400,
    "chr7": 159_345_973,
    "chr19": 58_617_616,
    "chrX": 156_040_895,
    "chrY": 57_227_415,
}
_PAR1_REF_POS = 100_001
_PAR1_LOW_POS = 100_010
_PAR1_HET_POS = 100_050
_G6PD_LOW_HALF_POS = 154_531_391
_G6PD_HIGH_POS = 154_531_400
_G6PD_VERY_LOW_POS = 154_531_410
_G6PD_VAR_POS = 154_531_420
_PAR2_REF_POS = 155_800_001


@pytest.fixture(autouse=True)
def _fast_caller_env(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_caller_fakes(monkeypatch)


_BGZF_BLOCK_LINES = 800
_BGZF_BLOCK_BYTES = _BGZF_BLOCK_LINES * 81


def _bgzf_block(raw: bytes) -> bytes:
    comp = zlib.compressobj(level=1, method=zlib.DEFLATED, wbits=-15)
    cdata = comp.compress(raw) + comp.flush()
    bsize = len(cdata) + 25
    header = (
        b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00"
        + struct.pack("<H", bsize)
    )
    trailer = struct.pack("<II", zlib.crc32(raw) & 0xFFFFFFFF, len(raw))
    return header + cdata + trailer


_BGZF_EOF = _bgzf_block(b"")


@lru_cache(maxsize=8)
def _uniform_bgzf_block(fill_byte: bytes) -> bytes:
    return _bgzf_block((fill_byte * 80 + b"\n") * _BGZF_BLOCK_LINES)


def _write_fast_bgzf_fasta(
    path: Path,
    contigs: list[tuple[str, str, int, bytes, dict[int, bytes] | None]],
) -> Path:
    """Write a spec-compliant BGZF FASTA + exact .fai/.gzi without compressing uniform fill repeatedly."""
    comp_off = 0
    uncomp_off = 0
    gzi_entries: list[tuple[int, int]] = []
    fai_lines: list[str] = []

    with path.open("wb") as out:

        def emit_raw(raw: bytes) -> None:
            nonlocal comp_off, uncomp_off
            if not raw:
                return
            for off in range(0, len(raw), _BGZF_BLOCK_BYTES):
                chunk = raw[off : off + _BGZF_BLOCK_BYTES]
                if comp_off > 0:
                    gzi_entries.append((comp_off, uncomp_off))
                blk = _bgzf_block(chunk)
                out.write(blk)
                comp_off += len(blk)
                uncomp_off += len(chunk)

        def emit_fill_blocks(fill_byte: bytes, count: int) -> None:
            nonlocal comp_off, uncomp_off
            if count <= 0:
                return
            blk = _uniform_bgzf_block(fill_byte)
            blen = len(blk)
            start = 0
            if comp_off == 0:
                out.write(blk)
                comp_off += blen
                uncomp_off += _BGZF_BLOCK_BYTES
                start = 1
            rem = count - start
            if rem > 0:
                c0 = comp_off
                u0 = uncomp_off
                gzi_entries.extend(
                    (c0 + i * blen, u0 + i * _BGZF_BLOCK_BYTES) for i in range(rem)
                )
                out.write(blk * rem)
                comp_off += blen * rem
                uncomp_off += _BGZF_BLOCK_BYTES * rem

        def flush_pending(pending: bytearray) -> None:
            if pending:
                emit_raw(bytes(pending))
                pending.clear()

        def emit_gap(
            pending: bytearray, fill_byte: bytes, line_fill: bytes, gap: int
        ) -> None:
            if gap >= _BGZF_BLOCK_LINES:
                flush_pending(pending)
                blocks, tail = divmod(gap, _BGZF_BLOCK_LINES)
                emit_fill_blocks(fill_byte, blocks)
                if tail:
                    pending.extend(line_fill * tail)
            elif gap > 0:
                pending.extend(line_fill * gap)

        for name, header_line, length, fill_byte, patches in contigs:
            emit_raw(header_line.encode("ascii"))
            seq_offset = uncomp_off
            line_bases = min(80, length)
            fai_lines.append(
                f"{name}\t{length}\t{seq_offset}\t{line_bases}\t{line_bases + 1}\n"
            )

            patched_lines: dict[int, bytearray] = {}
            if patches:
                for pos1, data in patches.items():
                    idx = pos1 - 1
                    data_off = 0
                    data_len = len(data)
                    while data_off < data_len:
                        line_idx, col = divmod(idx, 80)
                        line_len = min(80, length - line_idx * 80)
                        take = min(line_len - col, data_len - data_off)
                        buf = patched_lines.get(line_idx)
                        if buf is None:
                            buf = bytearray(fill_byte * line_len)
                            patched_lines[line_idx] = buf
                        buf[col : col + take] = data[data_off : data_off + take]
                        idx += take
                        data_off += take

            full_lines, rem = divmod(length, 80)
            line_fill = fill_byte * 80 + b"\n"
            cursor = 0
            pending = bytearray()

            for line_idx in sorted(patched_lines):
                if line_idx > cursor:
                    emit_gap(pending, fill_byte, line_fill, line_idx - cursor)
                pending.extend(patched_lines[line_idx])
                pending.append(10)
                if len(pending) >= _BGZF_BLOCK_BYTES:
                    flush_pending(pending)
                cursor = line_idx + 1

            if cursor < full_lines:
                emit_gap(pending, fill_byte, line_fill, full_lines - cursor)
            if rem and full_lines >= cursor:
                pending.extend(fill_byte * rem + b"\n")
            flush_pending(pending)

        out.write(_BGZF_EOF)

    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8", newline="\n")
    with Path(f"{path}.gzi").open("wb") as gzi:
        gzi.write(struct.pack("<Q", len(gzi_entries)))
        if gzi_entries:
            buf = bytearray(len(gzi_entries) * 16)
            for idx, (c_off, u_off) in enumerate(gzi_entries):
                struct.pack_into("<QQ", buf, idx * 16, c_off, u_off)
            gzi.write(buf)
    return path


@pytest.fixture(scope="module")
def grch38_chrx_fasta(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """BGZF-compressed GRCh38-length chrX (+ short chr1) FASTA with .fai/.gzi."""
    folder = tmp_path_factory.mktemp("grch38_chrx_ref")
    fasta = folder / "reference.fna.bgz"
    chr1_seq = ("ACGT" * 100).encode("ascii")
    return _write_fast_bgzf_fasta(
        fasta,
        [
            ("chr1", ">chr1\n", len(chr1_seq), b"A", {1: chr1_seq}),
            ("chrX", ">chrX\n", _GRCH38_LENGTHS["chrX"], b"A", None),
        ],
    )


_CHRX_RELEASE_TEMPLATE: dict[Path, Path] = {}


def _copy_or_link(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def _make_chrx_release(directory: Path, ref_bgz: Path) -> Path:
    """Create a stand-in PharmCAT release covering chr1, chrX PAR1, G6PD, and PAR2."""
    template = _CHRX_RELEASE_TEMPLATE.get(ref_bgz)
    if template is None or not template.is_dir():
        template = ref_bgz.parent / "pharmcat_release_template"
        template.mkdir(parents=True, exist_ok=True)
        for suffix in ("", ".fai", ".gzi"):
            _copy_or_link(
                Path(f"{ref_bgz}{suffix}"),
                Path(f"{template / REFERENCE_FASTA}{suffix}"),
            )
        (template / "pharmcat_regions.bed").write_text(
            "chr1\t100\t200\tCYP2C19\n"
            "chrX\t100000\t100200\tPAR1_TEST\n"
            "chrX\t154531390\t154531600\tG6PD\n"
            "chrX\t155800000\t155800200\tPAR2_TEST\n",
            encoding="utf-8",
            newline="\n",
        )
        update_positions(
            template,
            "##fileformat=VCFv4.2\n"
            f"##contig=<ID=chr1,length={_GRCH38_LENGTHS['chr1']}>\n"
            f"##contig=<ID=chrX,length={_GRCH38_LENGTHS['chrX']}>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
            "chr1\t110\t.\tC\tT\t.\t.\t.\n"
            f"chrX\t{_PAR1_REF_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_PAR1_LOW_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_PAR1_HET_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_G6PD_LOW_HALF_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_G6PD_HIGH_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_G6PD_VERY_LOW_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\t.\t.\n"
            f"chrX\t{_PAR2_REF_POS}\t.\tA\tG\t.\t.\t.\n",
        )
        (template / "pharmcat.jar").write_bytes(b"")
        (template / "pharmcat_pipeline").write_text(
            FAKE_PIPELINE, encoding="utf-8", newline="\n"
        )
        _CHRX_RELEASE_TEMPLATE[ref_bgz] = template

    directory.mkdir(parents=True, exist_ok=True)
    for item in template.iterdir():
        _copy_or_link(item, directory / item.name)
    return directory


def _sex_reads_for_windows(
    chrom: str,
    depth: int,
    *,
    sample_rg: str = "one",
) -> list[tuple[int, str]]:
    """Distributed reads in the exact 5x10kb windows sampled by sample_sex_evidence."""
    if depth <= 0:
        return []
    length = _GRCH38_LENGTHS[chrom]
    if chrom in {"chrX", "chrY"}:
        interval = nonpar_interval(chrom[3:], length)
        assert interval is not None
    else:
        interval = (1, length)
    seq = "A" * 100
    qual = "I" * 100
    records: list[tuple[int, str]] = []
    for win_idx, (w_start, w_end) in enumerate(coverage_windows(*interval)):
        for offset in range(0, w_end - w_start + 1, 100):
            pos = w_start + offset
            for copy in range(depth):
                records.append(
                    (
                        pos,
                        f"s_{chrom}_{win_idx}_{offset}_{copy}\t0\t{chrom}\t{pos}\t60\t"
                        f"100M\t*\t0\t0\t{seq}\t{qual}\tRG:Z:{sample_rg}\n",
                    )
                )
    return records


def _write_chrx_bam(
    path: Path,
    *,
    sex_profile: str,
    sample: str = "HG002",
    target_depths: dict[tuple[str, int], int] | None = None,
) -> Path:
    """Write a coordinate-sorted, indexed GRCh38 BAM with target + sex-window reads."""
    depths = target_depths or {
        ("chr1", 110): 12,
        ("chrX", _PAR1_REF_POS): 12,
        ("chrX", _PAR1_LOW_POS): 6,
        ("chrX", _G6PD_LOW_HALF_POS): 6,
        ("chrX", _G6PD_HIGH_POS): 12,
        ("chrX", _G6PD_VERY_LOW_POS): 3,
        ("chrX", _PAR2_REF_POS): 12,
    }
    chrom_order = (
        ("chr1", "chr7", "chr19", "chrX", "chrY")
        if sex_profile in {"male", "female"}
        else ("chr1", "chrX")
    )
    sex_depths = {
        "male": {"chr7": 4, "chr19": 4, "chrX": 2, "chrY": 2},
        "female": {"chr7": 4, "chr19": 4, "chrX": 4, "chrY": 0},
        "unknown": {},
    }[sex_profile]

    proc = popen(
        ["samtools", "view", "-b", "-o", str(path), "-"],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(b"@HD\tVN:1.6\tSO:coordinate\n")
        for chrom in chrom_order:
            proc.stdin.write(f"@SQ\tSN:{chrom}\tLN:{_GRCH38_LENGTHS[chrom]}\n".encode())
        proc.stdin.write(f"@RG\tID:one\tSM:{sample}\n".encode())

        for chrom in chrom_order:
            items: list[tuple[int, str]] = []
            if chrom in sex_depths:
                items.extend(_sex_reads_for_windows(chrom, sex_depths[chrom]))
            for (t_chrom, pos), count in depths.items():
                if t_chrom != chrom:
                    continue
                base = ("ACGT" * 100)[pos - 1] if chrom == "chr1" else "A"
                for idx in range(count):
                    items.append(
                        (
                            pos,
                            f"t_{chrom}_{pos}_{idx}\t0\t{chrom}\t{pos}\t60\t1M\t*\t0\t0\t"
                            f"{base}\tI\tRG:Z:one\n",
                        )
                    )
            items.sort(key=lambda pair: pair[0])
            for _, line in items:
                proc.stdin.write(line.encode("ascii"))
    finally:
        proc.stdin.close()
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        if proc.stderr is not None:
            proc.stderr.close()
    rc = proc.wait()
    assert rc == 0, f"samtools view failed: {stderr}"
    run_command(["samtools", "index", str(path)])
    return path


def _chrx_vcf(
    path: Path, body: str, *, include_y: bool = False, extra_header: str = ""
) -> Path:
    header = f"##contig=<ID=chrX,length={_GRCH38_LENGTHS['chrX']}>\n"
    if include_y:
        header += f"##contig=<ID=chrY,length={_GRCH38_LENGTHS['chrY']}>\n"
    header += extra_header
    return Path(_vcf(path, body, contig="chr1", header=header))


def _distributed_male_vcf_body(*, extra_lines: str = "") -> str:
    """Distributed passing non-PAR chrX/chrY haploid calls matching quick_sex windows."""
    x_interval = nonpar_interval("X", _GRCH38_LENGTHS["chrX"])
    y_interval = nonpar_interval("Y", _GRCH38_LENGTHS["chrY"])
    assert x_interval is not None and y_interval is not None
    x_wins = coverage_windows(*x_interval, count=4, width=500_000)
    y_wins = coverage_windows(*y_interval, count=4, width=500_000)
    lines: list[str] = []
    for win_start, _ in x_wins[:2]:
        for idx in range(20):
            lines.append(
                f"chrX\t{win_start + 1000 * idx}\t.\tA\tG\t60\tPASS\t.\tGT:FT\t1:PASS\n"
            )
    if extra_lines:
        lines.extend(extra_lines.splitlines(keepends=True))
    for win_start, _ in y_wins[:2]:
        for idx in range(10):
            lines.append(
                f"chrY\t{win_start + 1000 * idx}\t.\tA\tG\t60\tPASS\t.\tGT:FT\t1:PASS\n"
            )
    return "".join(lines)


def _seen_genotypes(release: Path) -> dict[tuple[str, int], str]:
    rows = (line.split("\t") for line in _view(release / "seen.vcf.gz", "-H"))
    return {(row[0], int(row[1])): row[9] for row in rows}


def _write_indexed_dfna(
    path: Path,
    contigs: dict[str, str],
    *,
    sample: str = "DFNA_SAMPLE",
    reference: str = "GRCh38",
    extra_tags: tuple[str, ...] = (),
) -> Path:
    entries: list[tuple[str, str, int, bytes, dict[int, bytes] | None]] = []
    for idx, (name, seq) in enumerate(contigs.items()):
        tags = [f"[LN={len(seq)}]"]
        if idx == 0:
            tags = [
                f"[format={DIPLOID_FASTA_FORMAT_VERSION}]",
                "[assembly_type=diploid]",
                f"[name={sample}]",
                f"[reference={reference}]",
                *extra_tags,
                *tags,
            ]
        seq_bytes = seq.encode("ascii")
        entries.append(
            (name, f">{name} {' '.join(tags)}\n", len(seq_bytes), b"A", {1: seq_bytes})
        )
    return _write_fast_bgzf_fasta(path, entries)


def _write_full_grch38_dfna(
    path: Path,
    *,
    sample: str = "DFNA_FULL",
    x_fill: bytes = b"A",
    x_patches: dict[int, bytes] | None = None,
    y_fill: bytes | None = b"A",
    y_patches: dict[int, bytes] | None = None,
    y_length: int = _GRCH38_LENGTHS["chrY"],
    extra_tags: tuple[str, ...] = (),
) -> Path:
    """Write a BGZF-compressed, indexed full-length GRCh38 chr1/chrX/(chrY) .dfna.gz."""
    chr1_bytes = ("ACGT" * 100).encode("ascii")
    first_tags = [
        f"[format={DIPLOID_FASTA_FORMAT_VERSION}]",
        "[assembly_type=diploid]",
        f"[name={sample}]",
        "[reference=GRCh38]",
        *extra_tags,
        f"[LN={len(chr1_bytes)}]",
    ]
    x_len = _GRCH38_LENGTHS["chrX"]
    entries: list[tuple[str, str, int, bytes, dict[int, bytes] | None]] = [
        (
            "chr1",
            f">chr1 {' '.join(first_tags)}\n",
            len(chr1_bytes),
            b"A",
            {1: chr1_bytes},
        ),
        ("chrX", f">chrX [LN={x_len}]\n", x_len, x_fill, x_patches),
    ]
    if y_fill is not None:
        entries.append(
            ("chrY", f">chrY [LN={y_length}]\n", y_length, y_fill, y_patches)
        )
    return _write_fast_bgzf_fasta(path, entries)


def test_2633_alignment_male_chrx_nonpar_haploid_and_par_diploid(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Male alignment evidence emits haploid 0 on G6PD (including 6x depth) and diploid 0/0 on PAR1/PAR2."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    vcf = _chrx_vcf(
        tmp_path / "male.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t1\n",
    )
    bam = _write_chrx_bam(tmp_path / "male.bam", sex_profile="male")
    out = tmp_path / "out_male"

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts = _seen_genotypes(release)
    # Autosome and PAR1/PAR2 stay diploid (6x in PAR1 fails diploid min_depth=10).
    assert gts[("chr1", 110)] == "0/0"
    assert gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts[("chrX", _PAR1_LOW_POS)] == "./."
    assert gts[("chrX", _PAR2_REF_POS)] == "0/0"
    # Non-PAR chrX (G6PD) uses haploid ploidy=1 (6x >= 10 * 0.5 passes; 3x fails as haploid '.').
    assert gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts[("chrX", _G6PD_VERY_LOW_POS)] == "."
    assert gts[("chrX", _G6PD_VAR_POS)] == "1"
    assert result.metrics["effective_sex"] == "Male"


def test_2633_alignment_female_chrx_diploid_everywhere(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Female alignment evidence keeps diploid 0/0 on G6PD and rejects 6x below diploid min_depth."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    vcf = _chrx_vcf(
        tmp_path / "female.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
    )
    bam = _write_chrx_bam(tmp_path / "female.bam", sex_profile="female")
    out = tmp_path / "out_female"

    result = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts = _seen_genotypes(release)
    assert gts[("chr1", 110)] == "0/0"
    assert gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts[("chrX", _PAR1_LOW_POS)] == "./."
    assert gts[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    assert gts[("chrX", _G6PD_HIGH_POS)] == "0/0"
    assert gts[("chrX", _G6PD_VAR_POS)] == "0/1"
    assert gts[("chrX", _PAR2_REF_POS)] == "0/0"
    assert result.metrics["effective_sex"] == "Female"


def test_2633_alignment_unknown_sex_withholds_nonpar_and_supports_fallbacks(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Unknown-sex BAM never fabricates diploid 0/0 on G6PD; VCF haploid GT and workspace override resolve it."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    bam = _write_chrx_bam(tmp_path / "targeted.bam", sex_profile="unknown")

    # 1. Unknown sex with no chrX variants and no override: withhold non-PAR chrX, keep autosome & PARs.
    vcf_empty = _chrx_vcf(tmp_path / "empty.vcf.gz", "")
    out_unknown = tmp_path / "out_unknown"
    res_unknown = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_empty,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=out_unknown,
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_unknown = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_unknown.warnings)
    assert gts_unknown[("chr1", 110)] == "0/0"
    assert gts_unknown[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts_unknown[("chrX", _PAR2_REF_POS)] == "0/0"
    assert gts_unknown[("chrX", _G6PD_HIGH_POS)] == "./."
    assert gts_unknown[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    ev_report = json.loads(
        (out_unknown / "empty.reference-evidence.json").read_text(encoding="utf-8")
    )
    missing_states = {
        (row["chrom"], row["pos"]): row["state"]
        for row in ev_report["missing_positions"]
    }
    assert missing_states[("chrX", _G6PD_HIGH_POS)] == "not_assessed"

    # 2. A single haploid non-PAR chrX call is too sparse to enable half-depth male fills.
    vcf_single_hap = _chrx_vcf(
        tmp_path / "single_hap.vcf.gz",
        f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t.\tPASS\t.\tGT\t1\n",
    )
    res_single = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_single_hap,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_single_hap",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_single = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_single.warnings)
    assert gts_single[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    assert gts_single[("chrX", _G6PD_HIGH_POS)] == "./."
    assert gts_single[("chrX", _PAR1_REF_POS)] == "0/0"

    # 2b. Filtered (FILTER=LowQual / FT=LowQual) 0/1 in G6PD never overrides distributed
    # passing haploid calls across non-PAR chrX and chrY.
    ft_header = (
        '##FILTER=<ID=LowQual,Description="Low quality">\n'
        '##FORMAT=<ID=FT,Number=1,Type=String,Description="Sample filter">\n'
    )
    vcf_filtered_g6pd = _chrx_vcf(
        tmp_path / "male_filtered_g6pd.vcf.gz",
        _distributed_male_vcf_body(
            extra_lines=(
                f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t60\tLowQual\t.\tGT:FT\t0/1:PASS\n"
                f"chrX\t{_G6PD_VAR_POS + 2}\t.\tA\tG\t60\tPASS\t.\tGT:FT\t0/1:LowQual\n"
            )
        ),
        include_y=True,
        extra_header=ft_header,
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_filtered_g6pd,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_vcf_filtered_g6pd",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_filtered = _seen_genotypes(release)
    assert gts_filtered[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_filtered[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_filtered[("chrX", _PAR1_REF_POS)] == "0/0"

    # 2c. Filtered 0/1 in G6PD + passing haploid X calls without Y stays Unknown (never Female).
    vcf_filtered_no_y = _chrx_vcf(
        tmp_path / "filtered_g6pd_no_y.vcf.gz",
        (
            "chrX\t100000000\t.\tA\tG\t60\tPASS\t.\tGT:FT\t1:PASS\n"
            f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t60\tLowQual\t.\tGT:FT\t0/1:PASS\n"
        ),
        extra_header=ft_header,
    )
    res_filtered_no_y = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_filtered_no_y,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_filtered_no_y",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_filtered_no_y = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_filtered_no_y.warnings)
    assert gts_filtered_no_y[("chrX", _G6PD_HIGH_POS)] == "./."

    # 2d. A passing 0/1 in G6PD contradicting distributed passing Male X+Y calls stays Unknown.
    vcf_contradicted = _chrx_vcf(
        tmp_path / "male_contradicted_g6pd.vcf.gz",
        _distributed_male_vcf_body(
            extra_lines=f"chrX\t{_G6PD_VAR_POS}\t.\tA\tG\t60\tPASS\t.\tGT:FT\t0/1:PASS\n"
        ),
        include_y=True,
        extra_header=ft_header,
    )
    res_contradicted = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_contradicted,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_vcf_contradicted",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_contradicted = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_contradicted.warnings)
    assert gts_contradicted[("chrX", _G6PD_HIGH_POS)] == "./."

    # 3. Workspace sex override on the alignment resolves male ploidy even with no chrX variants.
    ws_dir = tmp_path / "workspace_sample"
    ws_dir.mkdir()
    ws_bam = _write_chrx_bam(ws_dir / "targeted.bam", sex_profile="unknown")
    SampleWorkspace(ws_dir).set_overrides({"sex": "Male"}, file=ws_bam)
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=vcf_empty,
            pharmcat_dir=release,
            alignment=ws_bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_ws_override",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_override = _seen_genotypes(release)
    assert gts_override[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_override[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_override[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts_override[("chrX", _PAR2_REF_POS)] == "0/0"

    # 4. Per-file workspace sex override on an UNCOMPRESSED .vcf is preserved even though
    # ensure_vcf_prepared copies the working VCF into scratch.
    plain_ws_dir = tmp_path / "plain_vcf_ws"
    plain_ws_dir.mkdir()
    plain_vcf = plain_ws_dir / "singleton.vcf"
    plain_vcf.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={_GRCH38_LENGTHS['chr1']}>\n"
        f"##contig=<ID=chrX,length={_GRCH38_LENGTHS['chrX']}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tHG002\n",
        encoding="utf-8",
        newline="\n",
    )
    SampleWorkspace(plain_ws_dir).set_overrides({"sex": "Male"}, file=plain_vcf)
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=plain_vcf,
            pharmcat_dir=release,
            alignment=bam,
            alignment_reference=grch38_chrx_fasta,
            outdir=tmp_path / "out_plain_vcf_override",
            confidence_depth=(10.0, 20.0),
        )
    )
    gts_plain = _seen_genotypes(release)
    assert gts_plain[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert gts_plain[("chrX", _G6PD_HIGH_POS)] == "0"
    assert gts_plain[("chrX", _PAR1_REF_POS)] == "0/0"
    assert gts_plain[("chrX", _PAR2_REF_POS)] == "0/0"


def test_2633_dfasta_male_female_and_unknown_chrx_ploidy(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """dFASTA PGx emits haploid 0/1 on male G6PD, diploid on PARs & female, and explicit no-calls for unknown sex."""
    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    x_interval = nonpar_interval("X", _GRCH38_LENGTHS["chrX"])
    assert x_interval is not None
    x_windows = coverage_windows(*x_interval, count=4, width=500_000)

    # 1. Full-length Male dFASTA (distributed non-PAR chrY called, G6PD carries hom-alt G)
    male_dfna = _write_full_grch38_dfna(
        tmp_path / "male.dfna.gz",
        sample="MALE_DFNA",
        x_fill=b"A",
        x_patches={_PAR1_HET_POS: b"R", _G6PD_VAR_POS: b"G"},
        y_fill=b"A",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=male_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_male",
        )
    )
    male_gts = _seen_genotypes(release)
    assert male_gts[("chr1", 110)] == "0/0"
    assert male_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert male_gts[("chrX", _PAR1_HET_POS)] == "0/1"
    assert male_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert male_gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert male_gts[("chrX", _G6PD_VAR_POS)] == "1"
    assert male_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 2. Full-length Female dFASTA (distributed non-PAR X hets across >=2 windows, assayed-uncalled Y all N)
    female_patches: dict[int, bytes] = {
        _PAR1_HET_POS: b"R",
        _G6PD_VAR_POS: b"R",
    }
    for win_start, _ in x_windows:
        for offset in range(0, 200_000, 1_000):
            female_patches[win_start + offset] = b"R"
    female_dfna = _write_full_grch38_dfna(
        tmp_path / "female.dfna.gz",
        sample="FEMALE_DFNA",
        x_fill=b"A",
        x_patches=female_patches,
        y_fill=b"N",
    )
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=female_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_female",
        )
    )
    female_gts = _seen_genotypes(release)
    assert female_gts[("chr1", 110)] == "0/0"
    assert female_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_HIGH_POS)] == "0/0"
    assert female_gts[("chrX", _G6PD_VAR_POS)] == "0/1"
    assert female_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 3. Unknown-sex dFASTA carrying a G6PD ALT + --absent-to-ref: withhold non-PAR chrX as
    # EXPLICIT no-calls ('./.') so PharmCAT never turns an observed ALT into reference!
    unknown_dir = tmp_path / "unknown_dfna_ws"
    unknown_dir.mkdir()
    unknown_dfna = _write_full_grch38_dfna(
        unknown_dir / "unknown.dfna.gz",
        sample="UNKNOWN_DFNA",
        x_fill=b"A",
        x_patches={_PAR1_HET_POS: b"R", _G6PD_VAR_POS: b"G"},
        y_fill=None,
    )
    res_unknown = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=unknown_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_unknown",
            absent_to_ref=True,
        )
    )
    unknown_gts = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_unknown.warnings)
    assert unknown_gts[("chr1", 110)] == "0/0"
    assert unknown_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert unknown_gts[("chrX", _PAR2_REF_POS)] == "0/0"
    assert unknown_gts[("chrX", _G6PD_HIGH_POS)] == "./."
    assert unknown_gts[("chrX", _G6PD_LOW_HALF_POS)] == "./."
    assert unknown_gts[("chrX", _G6PD_VAR_POS)] == "./."

    # 4. Workspace sex override resolves male haploid ploidy on the same chrX-only dFASTA.
    SampleWorkspace(unknown_dir).set_overrides({"sex": "Male"}, file=unknown_dfna)
    api.health.pgx(
        api.HealthPgxParams(
            vcf_input=unknown_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_dfna_override",
        )
    )
    override_gts = _seen_genotypes(release)
    assert override_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert override_gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert override_gts[("chrX", _G6PD_VAR_POS)] == "1"
    assert override_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert override_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 5. A BED interval straddling PAR1/non-PAR splits into diploid PAR1 and haploid non-PAR.
    from wgsextract_cli.core.raw.dfasta_evidence import extract_dfasta_pgx_gvcf

    straddle_dfna = _write_indexed_dfna(
        tmp_path / "straddle_male.dfna.gz",
        {"chrX:2781470-2781490": "A" * 21},
        sample="STRADDLE_MALE",
        extra_tags=("[sex=Male]",),
    )
    straddle_bed = tmp_path / "straddle.bed"
    straddle_bed.write_text("chrX\t2781469\t2781490\tPAR1_BORDER\n", encoding="utf-8")
    straddle_gvcf, _ = extract_dfasta_pgx_gvcf(
        straddle_dfna,
        grch38_chrx_fasta,
        straddle_bed,
        tmp_path / "straddle.g.vcf.gz",
    )
    straddle_rows = [line.split("\t") for line in _view(straddle_gvcf, "-H")]
    by_start = {int(row[1]): (row[7], row[9]) for row in straddle_rows}
    assert by_start[2_781_470] == ("END=2781479", "0/0")
    assert by_start[2_781_480] == ("END=2781490", "0")


def test_2633_dfasta_uncalled_ref_sparse_y_and_conflicting_sex_headers(
    tmp_path: Path, grch38_chrx_fasta: Path, pharmcat_env: None
) -> None:
    """Regressions: [uncalled=ref], sparse/unknown-Y dFASTA, discordant Male het R, and conflicting [sex=...] tags."""
    from wgsextract_cli.core.quick_sex import detect_sex
    from wgsextract_cli.core.raw.dfasta_evidence import resolve_dfasta_sex
    from wgsextract_cli.core.utils import WGSExtractError

    release = _make_chrx_release(tmp_path / "pharmcat", grch38_chrx_fasta)
    x_interval = nonpar_interval("X", _GRCH38_LENGTHS["chrX"])
    y_interval = nonpar_interval("Y", _GRCH38_LENGTHS["chrY"])
    assert x_interval is not None and y_interval is not None
    x_windows = coverage_windows(*x_interval, count=4, width=500_000)
    y_windows = coverage_windows(*y_interval, count=4, width=500_000)

    # 1. [uncalled=ref] reference-filled dFASTA must NEVER infer Male from reference-filled chrY.
    ref_filled_ws = tmp_path / "uncalled_ref_ws"
    ref_filled_ws.mkdir()
    ref_filled = _write_full_grch38_dfna(
        ref_filled_ws / "ref_filled.dfna.gz",
        sample="REF_FILLED",
        x_fill=b"A",
        y_fill=b"A",
        extra_tags=("[uncalled=ref]",),
    )
    assert resolve_dfasta_sex(ref_filled) is None
    assert detect_sex(ref_filled).value == "Unknown"
    res_rf = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=ref_filled,
            pharmcat_dir=release,
            outdir=tmp_path / "out_ref_filled",
        )
    )
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_rf.warnings)
    assert _seen_genotypes(release)[("chrX", _G6PD_HIGH_POS)] == "./."

    # Independent sample fact (workspace override) still resolves Male on [uncalled=ref].
    SampleWorkspace(ref_filled_ws).set_overrides({"sex": "Male"}, file=ref_filled)
    assert resolve_dfasta_sex(ref_filled) == "Male"

    # 1b. A persisted v7 detected Male fact on an [uncalled=ref] dFASTA must be invalidated
    # after bumping the sex detector to v8, so neither file_sex(), resolve_dfasta_sex(), nor
    # PharmCAT uses the stale Male classification.
    from wgsextract_cli.core import sample_workspace
    from wgsextract_cli.core.quick_sex import file_sex

    assert sample_workspace.FACTS["sex"].version == 8
    v7_ws = tmp_path / "v7_uncalled_ref_ws"
    v7_ws.mkdir()
    (v7_ws / "genome-config.toml").write_text("", encoding="utf-8")
    v7_dfna = _write_full_grch38_dfna(
        v7_ws / "ref_filled_v7.dfna.gz",
        sample="REF_FILLED_V7",
        x_fill=b"A",
        y_fill=b"A",
        extra_tags=("[uncalled=ref]",),
    )
    fp = sample_workspace.file_fingerprint(v7_dfna)
    assert fp is not None
    (v7_ws / sample_workspace.WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n'
        f'[detected."{v7_dfna.name}"]\n'
        f'fingerprint = "{fp}"\n'
        f'[detected."{v7_dfna.name}".sex]\n'
        'value = "Male"\n'
        'method = "chrX/chrY consensus calls"\n'
        'confidence = "medium"\n'
        "version = 7\n"
        'by = "wgsextract 0.1"\n'
        'at = "2026-01-01T00:00:00+00:00"\n',
        encoding="utf-8",
    )
    assert SampleWorkspace(v7_ws).detected("sex", v7_dfna) is None
    assert file_sex(v7_dfna)[0].value == "Unknown"
    assert resolve_dfasta_sex(v7_dfna) is None
    res_v7 = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=v7_dfna,
            pharmcat_dir=release,
            outdir=tmp_path / "out_ref_filled_v7",
        )
    )
    assert any(w.code == "pgx_chrx_sex_unknown" for w in res_v7.warnings)
    assert _seen_genotypes(release)[("chrX", _G6PD_HIGH_POS)] == "./."

    # 2. Sparse dFASTA evidence & unknown Y length must NOT assign Male or Female.
    # 2a. Unknown Y length (short 500 bp chrY contig) -> Unknown, never Male.
    unknown_y_len = _write_full_grch38_dfna(
        tmp_path / "unknown_y_len.dfna.gz",
        sample="UNK_YLEN",
        x_fill=b"A",
        y_fill=b"A",
        y_length=500,
    )
    assert resolve_dfasta_sex(unknown_y_len) is None

    # 2b. Single-slice Y (only 1 of 4 distributed non-PAR Y windows called) -> Unknown, never Male.
    single_y_win = _write_full_grch38_dfna(
        tmp_path / "single_y_win.dfna.gz",
        sample="SINGLE_Y",
        x_fill=b"A",
        y_fill=b"N",
        y_patches={y_windows[0][0]: b"A" * 500_000},
    )
    assert resolve_dfasta_sex(single_y_win) is None

    # 2c. Distributed X hets with UNASSAYED Y (chrY absent) -> Unknown, never Female.
    x_het_patches = {
        win_start + offset: b"R"
        for win_start, _ in x_windows
        for offset in range(0, 200_000, 1_000)
    }
    unassayed_y = _write_full_grch38_dfna(
        tmp_path / "unassayed_y.dfna.gz",
        sample="NO_Y",
        x_fill=b"A",
        x_patches=x_het_patches,
        y_fill=None,
    )
    assert resolve_dfasta_sex(unassayed_y) is None

    # 2d. Assayed-uncalled Y with ONLY 1 single het on X (not distributed) -> Unknown, never Female.
    single_x_het = _write_full_grch38_dfna(
        tmp_path / "single_x_het.dfna.gz",
        sample="ONE_HET",
        x_fill=b"A",
        x_patches={x_windows[0][0] + 100: b"R"},
        y_fill=b"N",
    )
    assert resolve_dfasta_sex(single_x_het) is None

    # 3. Declared Male dFASTA with a discordant het 'R' on non-PAR X (both at a definition
    # site and a non-definition site inside G6PD): withholds discordant sites with a warning
    # without aborting unrelated genes' PGx results.
    male_discordant = _write_indexed_dfna(
        tmp_path / "male_discordant_het.dfna.gz",
        {
            "chr1": "ACGT" * 100,
            "chrX:100001-100200": "A" * 200,
            "chrX:154531391-154531600": "".join(
                "R" if pos in {_G6PD_VAR_POS, _G6PD_VAR_POS + 10} else "A"
                for pos in range(154_531_391, 154_531_601)
            ),
            "chrX:155800001-155800200": "A" * 200,
        },
        sample="MALE_HET",
        extra_tags=("[sex=Male]",),
    )
    res_disc = api.health.pgx(
        api.HealthPgxParams(
            vcf_input=male_discordant,
            pharmcat_dir=release,
            outdir=tmp_path / "out_male_discordant",
            absent_to_ref=True,
        )
    )
    disc_gts = _seen_genotypes(release)
    assert any(w.code == "pgx_chrx_haploid_het_withheld" for w in res_disc.warnings)
    assert disc_gts[("chr1", 110)] == "0/0"
    assert disc_gts[("chrX", _PAR1_REF_POS)] == "0/0"
    assert disc_gts[("chrX", _G6PD_LOW_HALF_POS)] == "0"
    assert disc_gts[("chrX", _G6PD_HIGH_POS)] == "0"
    assert disc_gts[("chrX", _G6PD_VAR_POS)] == "."
    assert disc_gts[("chrX", _PAR2_REF_POS)] == "0/0"

    # 4. Conflicting duplicate [sex=...] header declarations are rejected regardless of tag order.
    conflict_mf = _write_indexed_dfna(
        tmp_path / "conflict_mf.dfna.gz",
        {"chrX:154531391-154531600": "A" * 210},
        sample="CONFLICT_MF",
        extra_tags=("[sex=Male]", "[sex=Female]"),
    )
    conflict_fm = _write_indexed_dfna(
        tmp_path / "conflict_fm.dfna.gz",
        {"chrX:154531391-154531600": "A" * 210},
        sample="CONFLICT_FM",
        extra_tags=("[sex=Female]", "[sex=Male]"),
    )
    for bad in (conflict_mf, conflict_fm):
        with pytest.raises(WGSExtractError, match=r"Conflicting \[sex=\.\.\.\]"):
            resolve_dfasta_sex(bad)

    # Consistent duplicate [sex=Male] [sex=M] is accepted.
    consistent_dup = _write_indexed_dfna(
        tmp_path / "consistent_dup.dfna.gz",
        {"chrX:154531391-154531600": "A" * 210},
        sample="CONSISTENT_M",
        extra_tags=("[sex=Male]", "[sex=M]"),
    )
    assert resolve_dfasta_sex(consistent_dup) == "Male"


@pytest.mark.parametrize(
    (
        "x_len",
        "par1_start",
        "par1_end",
        "par2_start",
        "par2_end",
        "refseq_x",
    ),
    [
        (
            155_270_560,
            60_001,
            2_699_520,
            154_931_044,
            155_260_560,
            "NC_000023.10",
        ),  # GRCh37
        (
            156_040_895,
            10_001,
            2_781_479,
            155_701_383,
            156_030_895,
            "NC_000023.11",
        ),  # GRCh38
        (
            154_259_566,
            1,
            2_394_410,
            153_925_835,
            154_259_566,
            "NC_060947.1",
        ),  # T2T-CHM13v2.0
    ],
)
def test_2633_chrx_par_bounds_across_grch37_grch38_and_t2t(
    x_len: int,
    par1_start: int,
    par1_end: int,
    par2_start: int,
    par2_end: int,
    refseq_x: str,
) -> None:
    """Explicit PAR1/PAR2 outer and inner boundaries + RefSeq X accessions across GRCh37, GRCh38, and T2T."""
    from wgsextract_cli.core.sample_ploidy import (
        expected_chrx_ploidy,
        split_chrx_interval_by_par,
    )

    nonpar_start = par1_end + 1
    nonpar_end = par2_start - 1

    for chrom in ("chrX", "X", refseq_x):
        # All four PAR endpoints are diploid for Male, Female, and Unknown.
        for par_pos in (par1_start, par1_end, par2_start, par2_end):
            assert expected_chrx_ploidy(chrom, par_pos, x_len, "Male") == 2
            assert expected_chrx_ploidy(chrom, par_pos, x_len, "Female") == 2
            assert expected_chrx_ploidy(chrom, par_pos, x_len, None) == 2

        # Inner non-PAR boundaries are haploid for Male, diploid for Female, None for Unknown.
        for np_pos in (nonpar_start, nonpar_end):
            assert expected_chrx_ploidy(chrom, np_pos, x_len, "Male") == 1
            assert expected_chrx_ploidy(chrom, np_pos, x_len, "Female") == 2
            assert expected_chrx_ploidy(chrom, np_pos, x_len, None) is None

        # Outer non-PAR coordinates before PAR1 and after PAR2 (GRCh37/GRCh38) are non-PAR.
        if par1_start > 1:
            for pre_pos in (1, par1_start - 1):
                assert expected_chrx_ploidy(chrom, pre_pos, x_len, "Male") == 1
                assert expected_chrx_ploidy(chrom, pre_pos, x_len, "Female") == 2
                assert expected_chrx_ploidy(chrom, pre_pos, x_len, None) is None
        if par2_end < x_len:
            for post_pos in (par2_end + 1, x_len):
                assert expected_chrx_ploidy(chrom, post_pos, x_len, "Male") == 1
                assert expected_chrx_ploidy(chrom, post_pos, x_len, "Female") == 2
                assert expected_chrx_ploidy(chrom, post_pos, x_len, None) is None

        # Full-chromosome interval split respects both outer and inner PAR boundaries.
        expected_segments: list[tuple[int, int, bool | None]] = []
        if par1_start > 1:
            expected_segments.append((1, par1_start - 1, True))
        expected_segments.extend(
            [
                (par1_start, par1_end, False),
                (nonpar_start, nonpar_end, True),
                (par2_start, par2_end, False),
            ]
        )
        if par2_end < x_len:
            expected_segments.append((par2_end + 1, x_len, True))
        assert split_chrx_interval_by_par(chrom, 1, x_len, x_len) == expected_segments

    # Unknown chrX assembly length: Female stays diploid, Male/Unknown refuse to guess.
    for chrom in ("chrX", "NC_000023.11"):
        assert expected_chrx_ploidy(chrom, 50_000, 1_000_000, "Female") == 2
        assert expected_chrx_ploidy(chrom, 50_000, 1_000_000, "Male") is None
        assert expected_chrx_ploidy(chrom, 50_000, 1_000_000, None) is None
        assert split_chrx_interval_by_par(chrom, 1, 100, 1_000_000) == [(1, 100, None)]
