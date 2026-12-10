"""Shared in-process CLI and prepared-fixture helpers for lineage tests."""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import io
import json
import random
import shutil
import sys
import tempfile
from argparse import Namespace
from collections.abc import Iterable, Sequence
from functools import cache
from pathlib import Path
from typing import Any

from tests import htslib_helpers
from tests.htslib_helpers import bgzip_index, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool, copy_prepared, prepared_files
from wgsextract_cli.core.config import scoped_config
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.main import main

_CALLED_SNP_FILES = (
    "in/ref.fa",
    "in/ref.fa.fai",
    "in/s.bam",
    "in/s.bam.bai",
    "calls/snps.vcf.gz",
    "calls/snps.vcf.gz.tbi",
    "calls/manifests/snps.vcf.manifest.json",
)

_WORKER_CALLED_SNPS: tuple[Path, str, list[tuple[str, ...]]] | None = None


@cache
def _helper_sources_digest() -> bytes:
    return hashlib.sha256(
        Path(__file__).read_bytes() + Path(htslib_helpers.__file__).read_bytes()
    ).digest()


@cache
def _tool_digest(path: str) -> bytes:
    return hashlib.sha256(Path(path).read_bytes()).digest()


def run_cli_in_process(
    args: Sequence[str],
    *,
    stdin_str: str | None = None,
) -> tuple[int, str, str]:
    """Run ``wgsextract_cli.main.main`` in-process like ``run_cli``.

    Preserves ``--config`` isolation via ``scoped_config(None)``, captures
    stdout/stderr, optionally supplies empty or synthetic stdin, and translates
    ``SystemExit`` into the same integer exit code as the CLI entry point.
    """
    stdout = io.StringIO()
    stderr = io.StringIO()
    saved_stdin = sys.stdin
    rc = 0
    try:
        if stdin_str is not None:
            sys.stdin = io.StringIO(stdin_str)
        with (
            scoped_config(None),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                main(list(args))
            except SystemExit as exc:
                if exc.code is None:
                    rc = 0
                elif isinstance(exc.code, int):
                    rc = exc.code
                else:
                    stderr.write(f"{exc.code}\n")
                    rc = 1
    finally:
        sys.stdin = saved_stdin
    return rc, stdout.getvalue(), stderr.getvalue()


def snp_bam_sample(
    work: Path,
    read_group: str = "@RG\tID:rg\tSM:S",
    snps: Iterable[int] = (1000, 1550),
    tags: str = "",
    contig: str = "chr1",
    *,
    assembly: str | None = None,
) -> Namespace:
    """Identical reference, BAM, BAI and calls to ``snp_sample`` without
    building an unused CRAM."""
    rng = random.Random(7)
    ref = "".join(rng.choice("ACGT") for _ in range(3000))
    sample, calls = list(ref), []
    for pos in snps:
        sample[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[ref[pos - 1]]
        calls.append((contig, str(pos), ref[pos - 1], sample[pos - 1], "1/1"))
    fasta = write_fasta(work / "ref.fa", {contig: ref}, assembly=assembly)
    lines = ["@HD\tVN:1.6\tSO:unsorted", f"@SQ\tSN:{contig}\tLN:3000", read_group]
    for i, start in enumerate(range(500, 2400, 5)):
        lines.append(
            f"r{i}\t{16 if i % 2 else 0}\t{contig}\t{start}\t60\t100M\t*\t0\t0\t"
            f"{''.join(sample[start - 1 : start + 99])}\t{'I' * 100}\tRG:Z:rg{tags}"
        )
    bam = sam_to_bam(lines, work / "s.bam")
    return Namespace(ref=str(fasta), bam=bam, calls=calls)


def _rebase_strings(value: Any, old_root: str, new_root: str) -> Any:
    if isinstance(value, str):
        return value.replace(old_root, new_root)
    if isinstance(value, list):
        return [_rebase_strings(item, old_root, new_root) for item in value]
    if isinstance(value, dict):
        return {
            key: _rebase_strings(item, old_root, new_root)
            for key, item in value.items()
        }
    return value


def _ensure_worker_called_snps() -> tuple[Path, str, list[tuple[str, ...]]]:
    global _WORKER_CALLED_SNPS
    if _WORKER_CALLED_SNPS is not None and all(
        (_WORKER_CALLED_SNPS[0] / rel).is_file() for rel in _CALLED_SNP_FILES
    ):
        return _WORKER_CALLED_SNPS

    root = Path(tempfile.mkdtemp(prefix="wgse-called-snps-")).resolve()
    atexit.register(shutil.rmtree, root, True)
    sample = snp_bam_sample(root / "in")
    calls = root / "calls"
    code, _, stderr = run_cli_in_process(
        [
            "vcf",
            "snp",
            "--input",
            sample.bam,
            "--ref",
            sample.ref,
            "--outdir",
            str(calls),
            "--ploidy",
            "2",
            "--threads",
            "1",
        ]
    )
    assert code == 0, stderr
    _WORKER_CALLED_SNPS = (root, str(root), list(sample.calls))
    return _WORKER_CALLED_SNPS


def prepared_called_snps(work: Path) -> tuple[Namespace, Path]:
    """Copy a fresh writable ``(sample, calls)`` pair produced once per worker
    by real ``vcf snp`` and rebase its manifest paths to ``work``."""
    root, old_root, calls = _ensure_worker_called_snps()
    work_resolved = work.resolve()
    for rel in _CALLED_SNP_FILES:
        copy_prepared(root / rel, work_resolved / rel)
    manifest_path = work_resolved / "calls" / "manifests" / "snps.vcf.manifest.json"
    document = json.loads(manifest_path.read_text(encoding="utf-8"))
    rebased = _rebase_strings(document, old_root, str(work_resolved))
    manifest_path.write_text(json.dumps(rebased), encoding="utf-8")
    sample = Namespace(
        ref=str(work_resolved / "in" / "ref.fa"),
        bam=str(work_resolved / "in" / "s.bam"),
        calls=list(calls),
    )
    return sample, work_resolved / "calls"


def prepared_clinvar_vcf(dest_dir: Path, calls: Sequence[tuple[str, ...]]) -> str:
    """Write a fresh writable bgzipped + tabix-indexed synthetic ClinVar VCF
    matching ``calls``, cached atomically across workers."""
    rows = [
        f"chr1\t{pos}\tcv{pos}\t{ref}\t{alt}\t.\t.\tCLNSIG=Pathogenic;CLNDN=d"
        for _chrom, pos, ref, alt, _gt in calls
    ]
    text = (
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=3000>\n"
        '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="s">\n'
        '##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n" + "\n".join(rows) + "\n"
    )
    content = text.encode("utf-8")
    bgzip = get_tool_path("bgzip")
    tabix = get_tool_path("tabix")
    assert bgzip is not None and tabix is not None

    out = dest_dir / "clinvar.vcf.gz"
    if not (cacheable_tool(bgzip) and cacheable_tool(tabix)):
        plain = dest_dir / "clinvar.vcf"
        plain.write_bytes(content)
        return bgzip_index(plain, out)

    key = _helper_sources_digest() + _tool_digest(bgzip) + _tool_digest(tabix) + content

    def build(staging: Path) -> None:
        plain = staging / "clinvar.vcf"
        plain.write_bytes(content)
        bgzip_index(plain, staging / "clinvar.vcf.gz")

    root = prepared_files(key, tabix, ("clinvar.vcf.gz", "clinvar.vcf.gz.tbi"), build)
    copy_prepared(root / "clinvar.vcf.gz", out)
    copy_prepared(root / "clinvar.vcf.gz.tbi", Path(f"{out}.tbi"))
    return str(out)
