"""`vcf export`'s read evidence, phasing, transcript and gnomAD columns (issue
1289), from each caller's own FORMAT conventions, and the confidence labels'
reading of an AD that measures no reads."""

from __future__ import annotations

import csv
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.reference_fixture_helpers import reference_for_vcf
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import process_registry, variant_confidence
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command
from wgsextract_cli.core.variant_table import COLUMN_NAMES, parse_header, variant_rows

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _record(*fields: str) -> str:
    return "\t".join(fields) + "\n"


def _tsv(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        assert tuple(reader.fieldnames or ()) == COLUMN_NAMES
        return {(row["pos"], row["alt"]): row for row in reader}


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _verified_vcf_readable(target: str) -> bool:
    if not target or target.startswith("-") or not Path(target).is_file():
        return False
    try:
        with open(target, "rb") as fh:
            magic = fh.read(4)
    except OSError:
        return False
    if magic[:2] == b"\x1f\x8b":
        return is_bgzf(target)
    if magic[:3] == b"BCF":
        return False
    return magic.startswith(b"#")


def _pysam_errors(pysam: Any) -> tuple[type[BaseException], ...]:
    samtools_err = getattr(pysam, "SamtoolsError", None)
    if isinstance(samtools_err, type) and issubclass(samtools_err, BaseException):
        return (OSError, ValueError, samtools_err)
    return (OSError, ValueError)


def _run_read_columns_pysam_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    if _matches_tool(exe, bcftools_expected, path_env):
        # Intercept `--no-version -h <path>` only (delegate plain `view -h`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[3]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Intercept single-sample `bcftools view --no-version <path>`.
        if (
            len(str_args) == 3
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
        ):
            target = str_args[2]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        if len(vf.header.samples) != 1:
                            return None
                        return (0, str(vf.header) + "".join(str(r) for r in vf), "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Intercept `bcftools query -l <path>`.
        if len(str_args) == 3 and str_args[0] == "query" and str_args[1] == "-l":
            target = str_args[2]
            if not _verified_vcf_readable(target):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                        out = ("\n".join(samples) + "\n") if samples else ""
                        return (0, out, "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Always delegate plain `bcftools view -h`, `bcftools index`, and `bcftools annotate`.
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        if (len(str_args) == 4 and str_args[:3] == ["-f", "-p", "vcf"]) or (
            len(str_args) == 3 and str_args[:2] == ["-p", "vcf"]
        ):
            force = str_args[0] == "-f"
            target = str_args[-1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
                or (not force and Path(f"{target}.tbi").exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except _pysam_errors(pysam):
                    return None
                finally:
                    pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_vcf_table_read_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    trusted: list[Any] = []
    if _get_pysam() is not None and (bcftools_expected or tabix_expected):
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    result = _run_read_columns_pysam_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        path_env=env["PATH"],
                    )
                    if result is not None:
                        rc, out_text, err_text = result
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            err_text,
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _ContextCompletedProcess(
                            [str(part) for part in command],
                            rc,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


def _read_gnomad_tags(
    vcf: Path, *, want_pairs: bool = False
) -> tuple[
    str, set[str], list[tuple[tuple[float | None, ...], tuple[int | None, ...]]]
]:
    """Read header text, INFO keys, and full (GNOMAD_POPMAX_AF, GNOMAD_NHOMALT) vectors."""
    pysam = _get_pysam()
    if pysam is not None and _verified_vcf_readable(str(vcf)):
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.VariantFile(str(vcf)) as vf:
                    header = str(vf.header)
                    keys: set[str] = set()
                    pairs: list[
                        tuple[tuple[float | None, ...], tuple[int | None, ...]]
                    ] = []
                    for rec in vf:
                        keys.update(rec.info.keys())
                        if want_pairs:
                            if "GNOMAD_POPMAX_AF" in rec.info:
                                raw_pm = rec.info["GNOMAD_POPMAX_AF"]
                                pm_vec: tuple[float | None, ...] = (
                                    tuple(raw_pm)
                                    if isinstance(raw_pm, tuple)
                                    else (raw_pm,)
                                )
                            else:
                                pm_vec = ()
                            if "GNOMAD_NHOMALT" in rec.info:
                                raw_nh = rec.info["GNOMAD_NHOMALT"]
                                nh_vec: tuple[int | None, ...] = (
                                    tuple(raw_nh)
                                    if isinstance(raw_nh, tuple)
                                    else (raw_nh,)
                                )
                            else:
                                nh_vec = ()
                            pairs.append((pm_vec, nh_vec))
                    return header, keys, pairs
            except _pysam_errors(pysam):
                pass
            finally:
                pysam.set_verbosity(prev)
    return _read_gnomad_tags_fallback(vcf, want_pairs=want_pairs)


def _parse_info_gnomad_pairs(
    info_text: str,
) -> list[tuple[tuple[float | None, ...], tuple[int | None, ...]]]:
    pairs: list[tuple[tuple[float | None, ...], tuple[int | None, ...]]] = []
    for line in info_text.splitlines():
        fields: dict[str, str] = {}
        if line and line != ".":
            for token in line.split(";"):
                key, sep, val = token.partition("=")
                if sep:
                    fields[key] = val
        pm_raw = fields.get("GNOMAD_POPMAX_AF")
        nh_raw = fields.get("GNOMAD_NHOMALT")
        pm_vec: tuple[float | None, ...] = (
            ()
            if pm_raw is None
            else tuple(None if v == "." else float(v) for v in pm_raw.split(","))
        )
        nh_vec: tuple[int | None, ...] = (
            ()
            if nh_raw is None
            else tuple(None if v == "." else int(v) for v in nh_raw.split(","))
        )
        pairs.append((pm_vec, nh_vec))
    return pairs


def _read_gnomad_tags_fallback(
    vcf: Path, *, want_pairs: bool
) -> tuple[
    str, set[str], list[tuple[tuple[float | None, ...], tuple[int | None, ...]]]
]:
    header = run_command(
        ["bcftools", "view", "-h", str(vcf)],
        capture_output=True,
    ).stdout
    info = run_command(
        ["bcftools", "query", "-f", "%INFO\n", str(vcf)],
        capture_output=True,
    ).stdout
    keys = {
        field.partition("=")[0]
        for line in info.splitlines()
        for field in line.split(";")
    }
    pairs = _parse_info_gnomad_pairs(info) if want_pairs else []
    return header, keys, pairs


# Issue 1289: read evidence, phasing and transcript columns. Each caller's own
# FORMAT conventions: GATK HaplotypeCaller (AD/DP, physical phasing with PGT,
# PID and PS), DeepVariant (AD and per-ALT VAF) and Clair3 (AD and a site
# AF), phased by WhatsHap (PS).
CALLER_FORMATS = """##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##contig=<ID=chrX,length=156040895>
##INFO=<ID=DP,Number=1,Type=Integer,Description="Approximate read depth">
##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: {csq}">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths for the ref and alt alleles in the order listed">
##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Approximate read depth (reads with MQ=255 or with bad mates are filtered)">
##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype Quality">
##FORMAT=<ID=PGT,Number=1,Type=String,Description="Physical phasing haplotype information">
##FORMAT=<ID=PID,Number=1,Type=String,Description="Physical phasing ID information">
##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phasing set (typically the position of the first variant in the set)">
##FORMAT=<ID=VAF,Number=A,Type=Float,Description="Variant allele fractions.">
##FORMAT=<ID=AF,Number=1,Type=Float,Description="Estimated allele frequency in the range of [0,1]">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1
"""
TX_CSQ = "Allele|Consequence|IMPACT|SYMBOL|Feature_type|Feature|HGVSc|MANE_SELECT"
GATK_RECORDS = [
    # Physically phased het: DP counts reads AD leaves out (uninformative).
    _record("chr1", "1000", ".", "A", "G", "500", "PASS",
            "DP=32;CSQ=G|missense_variant|MODERATE|GENEA|Transcript|"
            "ENST00000001.4|ENST00000001.4:c.10A>G|NM_1.2",
            "GT:AD:DP:GQ:PGT:PID:PS", "0|1:16,14:32:99:0|1:1000_A_G:1000"),
    # An unphased het in a phased VCF: its PS is not a phase block.
    _record("chr1", "2000", ".", "C", "T", "300", "PASS", "DP=20",
            "GT:AD:DP:GQ:PS", "0/1:10,10:20:99:1000"),
    # Multi-allelic: each ALT's reads over every read at the site.
    _record("chr1", "3000", ".", "T", "TA,TAA", "400", "PASS", "DP=25",
            "GT:AD:DP:GQ", "1/2:2,10,12:25:60"),
    # Covered by no reads at all.
    _record("chr1", "5000", ".", "G", "C", "30", "PASS", "DP=0",
            "GT:AD:DP:GQ", "0/1:0,0:0:3"),
    # A male's chrX call, haploid.
    _record("chrX", "4000", ".", "G", "A", "800", "PASS", "DP=25",
            "GT:AD:DP:GQ", "1:0,25:25:99"),
]  # fmt: skip


def _caller_rows(records: list[str], **kwargs) -> dict:
    header = parse_header(CALLER_FORMATS.format(csq=TX_CSQ).splitlines())
    rows = (
        dict(zip(COLUMN_NAMES, row, strict=True))
        for row in variant_rows(records, header, **kwargs)
    )
    return {(str(row["pos"]), row["alt"]): row for row in rows}


READ_COLUMNS = ("alt_fraction", "ad_ref", "ad_alt", "phase_set")


@needs_htslib
@pytest.mark.parametrize("fmt", ["tsv", "parquet"])
def test_1623_table_exports_only_group_maximum_faf95_per_alt(tmp_path, fmt):
    from .test_vcf_table import HEADER

    parquet = pytest.importorskip("pyarrow.parquet") if fmt == "parquet" else None
    header = HEADER.replace(
        "#CHROM",
        "".join(
            f'##INFO=<ID={key},Number=A,Type=Float,Description="{key}">\n'
            for key in (
                "AF_joint",
                "faf95_joint",
                "fafmax_faf95_max_joint",
                "fafmax_faf95_max",
            )
        )
        + "#CHROM",
    )
    vcf = tmp_path / "mixed.vcf"
    vcf.write_bytes(
        (
            header
            + "chr1\t100\t.\tC\tG,T\t.\tPASS\t"
            + "AF_joint=0.25,0.5;faf95_joint=0.15,0.4;"
            + "fafmax_faf95_max_joint=0,.;fafmax_faf95_max=0.12,0.3\tGT\t1|2\n"
        ).encode("utf-8")
    )
    run_wgsextract(
        "vcf", "export", "--vcf-input", str(vcf), "--outdir", str(tmp_path), "--format", fmt
    )  # fmt: skip
    if parquet is not None:
        table = parquet.read_table(tmp_path / "mixed_variants.parquet")
        assert table.column("gnomad_faf95").to_pylist() == [0.0, None]
    else:
        rows = _tsv(tmp_path / "mixed_variants.tsv")
        assert [row["gnomad_faf95"] for row in rows.values()] == ["0.0", ""]
        with sqlite3.connect(tmp_path / "mixed_variants.sqlite") as db:
            assert db.execute(
                "SELECT alt, gnomad_faf95 FROM variants ORDER BY alt"
            ).fetchall() == [("G", 0.0), ("T", None)]


def test_1289_gatk_reads_and_phase_blocks():
    rows = _caller_rows(GATK_RECORDS)
    assert {key: tuple(row[c] for c in READ_COLUMNS) for key, row in rows.items()} == {
        # Informative reads only: AD's sum, not DP, is the denominator.
        ("1000", "G"): (14 / 30, 16, 14, "1000"),
        ("2000", "T"): (0.5, 10, 10, None),
        ("3000", "TA"): (10 / 24, 2, 10, None),
        ("3000", "TAA"): (12 / 24, 2, 12, None),
        ("4000", "A"): (1.0, 0, 25, None),
        # No reads: unknown, never a 0 fraction.
        ("5000", "C"): (None, 0, 0, None),
    }
    assert rows["4000", "A"]["zygosity"] == "hemizygous"


def test_1289_deepvariant_vaf_and_clair3_af_when_ad_is_missing():
    records = [
        # DeepVariant: AD first; its VAF only when AD is missing.
        _record("chr1", "100", ".", "A", "G", "40", "PASS", ".",
                "GT:GQ:DP:AD:VAF", "0/1:40:40:21,19:0.4"),
        _record("chr1", "200", ".", "A", "C,T", "40", "PASS", ".",
                "GT:GQ:DP:AD:VAF", "1/2:30:30:.:0.3,0.6"),
        # Clair3 phased by WhatsHap: AD, then its AF.
        _record("chr1", "300", ".", "C", "G", "20", "PASS", ".",
                "GT:GQ:DP:AD:AF:PS", "1|0:20:30:12,18:0.58:300"),
        _record("chr1", "400", ".", "C", "G", "20", "PASS", ".",
                "GT:GQ:DP:AF", "0/1:20:30:0.42"),
        # Genotype only: nothing measures the reads.
        _record("chr1", "500", ".", "C", "A", "20", "PASS", ".", "GT", "0|1"),
    ]  # fmt: skip
    rows = _caller_rows(records)
    assert {key: tuple(row[c] for c in READ_COLUMNS) for key, row in rows.items()} == {
        ("100", "G"): (19 / 40, 21, 19, None),
        ("200", "C"): (0.3, None, None, None),
        ("200", "T"): (0.6, None, None, None),
        ("300", "G"): (18 / 30, 12, 18, "300"),
        ("400", "G"): (0.42, None, None, None),
        ("500", "A"): (None, None, None, None),
    }


def test_1289_transcript_id_names_only_the_chosen_transcript():
    csq = "CSQ=G|regulatory_region_variant|MODIFIER||RegulatoryFeature|ENSR1||"
    records = [
        GATK_RECORDS[0],
        _record("chr1", "600", ".", "A", "G", "40", "PASS", csq, "GT", "0/1"),
    ]
    rows = _caller_rows(records)
    assert rows["1000", "G"]["transcript_id"] == "ENST00000001.4"
    assert rows["1000", "G"]["hgvs_c"] == "ENST00000001.4:c.10A>G"
    assert rows["600", "G"]["consequence"] == "regulatory_region_variant"
    assert rows["600", "G"]["transcript_id"] is None
    # SnpEff's Feature_ID, from the main fixture's ANN-only record.
    from .test_vcf_table import RECORDS, _rows

    snpeff = _rows([RECORDS[4]])
    assert snpeff["500", "T"]["transcript_id"] == "NM_5"


def test_1289_unannotated_vcf_leaves_the_new_columns_empty(tmp_path):
    from .test_vcf_table import _rows

    record = _record("chr1", "100", ".", "A", "G", "30", "PASS", ".", "GT", "0/1")
    row = _rows([record])["100", "G"]
    new = ("transcript_id", *READ_COLUMNS, "gnomad_popmax_af", "gnomad_nhomalt")
    assert [row[c] for c in new] == [None] * len(new)
    sites_only = _rows([record.rsplit("\t", 2)[0] + "\n"], sample_index=None)
    assert sites_only["100", "G"]["alt_fraction"] is None


GNOMAD_V4 = """##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##INFO=<ID=AF,Number=A,Type=Float,Description="Alternate allele frequency">
##INFO=<ID=AF_grpmax,Number=A,Type=Float,Description="Maximum allele frequency across genetic ancestry groups">
##INFO=<ID=nhomalt,Number=A,Type=Integer,Description="Count of homozygous individuals">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO
chr1\t1000\t.\tA\tG\t.\tPASS\tAF=0.01;AF_grpmax=0.08;nhomalt=12
chr1\t3000\t.\tT\tTA\t.\tPASS\tAF=0.2;AF_grpmax=0.35;nhomalt=900
chr1\t3000\t.\tT\tTAA\t.\tPASS\tAF=0.001;AF_grpmax=0.002;nhomalt=0
"""


@needs_htslib
def test_1289_new_columns_match_across_tsv_parquet_and_sqlite(tmp_path):
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    pq = pytest.importorskip("pyarrow.parquet")
    gatk_gz = fast_bgzip_index_text(
        tmp_path / "gatk.vcf.gz",
        CALLER_FORMATS.format(csq=TX_CSQ) + "".join(GATK_RECORDS),
    )
    gnomad_gz = fast_bgzip_index_text(tmp_path / "gnomad.v4.vcf.gz", GNOMAD_V4)
    ref = reference_for_vcf(tmp_path / "ref.fa.gz", gatk_gz)
    run_wgsextract(
        "annotate", "gnomad", "--vcf-input", gatk_gz,
        "--gnomad-file", gnomad_gz, "--ref", str(ref), "--outdir", str(tmp_path),
    )  # fmt: skip
    annotated = str(tmp_path / "gnomad_annotated.vcf.gz")
    for fmt in ("tsv", "parquet"):
        run_wgsextract(
            "vcf", "export", "--vcf-input", annotated, "--outdir", str(tmp_path),
            "--format", fmt,
        )  # fmt: skip

    new = ("transcript_id", *READ_COLUMNS, "gnomad_popmax_af", "gnomad_nhomalt")
    tsv = {
        key: tuple(row[c] for c in new)
        for key, row in _tsv(tmp_path / "gnomad_annotated_variants.tsv").items()
    }
    assert tsv == {
        ("1000", "G"): (
            "ENST00000001.4",
            str(14 / 30),
            "16",
            "14",
            "1000",
            "0.08",
            "12",
        ),  # fmt: skip
        ("2000", "T"): ("", "0.5", "10", "10", "", "", ""),
        ("3000", "TA"): ("", str(10 / 24), "2", "10", "", "0.35", "900"),
        ("3000", "TAA"): ("", "0.5", "2", "12", "", "0.002", "0"),
        ("4000", "A"): ("", "1.0", "0", "25", "", "", ""),
        ("5000", "C"): ("", "", "0", "0", "", "", ""),
    }

    def text(value: object) -> str:
        return "" if value is None else str(value)

    table = pq.read_table(tmp_path / "gnomad_annotated_variants.parquet")
    parquet = {
        (str(row["pos"]), row["alt"]): tuple(text(row[c]) for c in new)
        for row in table.to_pylist()
    }
    db = sqlite3.connect(tmp_path / "gnomad_annotated_variants.sqlite")
    db.row_factory = sqlite3.Row
    sqlite = {
        (str(row["pos"]), row["alt"]): tuple(text(row[c]) for c in new)
        for row in db.execute("SELECT * FROM variants")
    }
    typed = db.execute(
        "SELECT typeof(alt_fraction), typeof(ad_alt), typeof(phase_set), "
        "typeof(gnomad_nhomalt) FROM variants WHERE pos = 1000"
    ).fetchone()
    db.close()
    assert parquet == sqlite == tsv
    assert tuple(typed) == ("real", "integer", "text", "integer")


@needs_htslib
def test_1289_a_gnomad_source_without_grpmax_drops_an_earlier_ones(tmp_path):
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    gatk_gz = fast_bgzip_index_text(
        tmp_path / "gatk.vcf.gz",
        CALLER_FORMATS.format(csq=TX_CSQ) + GATK_RECORDS[0],
    )
    gnomad_gz = fast_bgzip_index_text(tmp_path / "gnomad.v4.vcf.gz", GNOMAD_V4)
    af_only_gz = fast_bgzip_index_text(
        tmp_path / "gnomad.af.vcf.gz",
        "\n".join(
            line
            for line in GNOMAD_V4.splitlines()
            if "AF_grpmax,Number" not in line and "nhomalt,Number" not in line
        ).replace(";AF_grpmax=0.08;nhomalt=12", "")
        + "\n",
    )
    first, second = tmp_path / "v4", tmp_path / "af"
    run_wgsextract(
        "annotate", "gnomad", "--vcf-input", gatk_gz,
        "--gnomad-file", gnomad_gz, "--outdir", str(first),
    )  # fmt: skip
    run_wgsextract(
        "annotate", "gnomad", "--vcf-input", str(first / "gnomad_annotated.vcf.gz"),
        "--gnomad-file", af_only_gz, "--outdir", str(second),
    )  # fmt: skip
    _, _, first_pairs = _read_gnomad_tags(
        first / "gnomad_annotated.vcf.gz", want_pairs=True
    )
    assert len(first_pairs) == 1
    popmax_vec, nhomalt_vec = first_pairs[0]
    assert len(popmax_vec) == 1 and popmax_vec[0] == pytest.approx(0.08)
    assert nhomalt_vec == (12,)
    assert _parse_info_gnomad_pairs(
        "GNOMAD_AF=0.1\nGNOMAD_POPMAX_AF=.;GNOMAD_NHOMALT=.\n"
    ) == [((), ()), ((None,), (None,))]
    header, keys, second_pairs = _read_gnomad_tags_fallback(
        second / "gnomad_annotated.vcf.gz", want_pairs=True
    )
    assert second_pairs == [((), ())]
    defined = {tag for tag in ("GNOMAD_AF", "GNOMAD_POPMAX_AF", "GNOMAD_NHOMALT")
               if f"##INFO=<ID={tag}," in header}  # fmt: skip
    assert defined == {"GNOMAD_AF"}
    assert "GNOMAD_AF" in keys
    assert keys.isdisjoint({"GNOMAD_POPMAX_AF", "GNOMAD_NHOMALT"})


@pytest.mark.parametrize(
    ("fmt", "sample", "fraction"),
    [
        # Review of issue 1289: no informative read is unknown, not 0.
        ("GT:AD:DP", "0/1:0,0:20", None),
        # A missing REF count without DP would read 12 of 12 reads as ALT.
        ("GT:AD", "0/1:.,12", None),
        ("GT:AD:AF", "0/1:.,12:0.55", 0.55),
        ("GT:AD:DP", "0/1:.,12:20", None),
    ],
)
def test_1289_unmeasured_reads_never_become_a_fraction(fmt, sample, fraction):
    record = _record("chr1", "900", ".", "C", "T", "30", "PASS", ".", fmt, sample)
    assert _caller_rows([record])["900", "T"]["alt_fraction"] == fraction


@pytest.mark.parametrize(
    ("fmt", "reason"),
    [
        # Review of issue 1289: AD 0,0 with a DP counts no informative read;
        # it read as fraction 0, a "low" allele_imbalance call.
        ({"GT": "0/1", "AD": "0,0", "DP": "40", "GQ": "99"}, "allele_balance_unknown"),
        ({"GT": "0/1", "AD": "0,0", "DP": "40", "GQ": "99", "VAF": "0.45"}, None),
        # A missing REF count without DP read 12 of 12 reads as ALT.
        ({"GT": "0/1", "AD": ".,12", "GQ": "99"}, "allele_balance_unknown"),
    ],
)
def test_1289_ad_without_reads_is_unknown_allele_balance(fmt, reason):
    label = variant_confidence.classify(
        alt=1, alleles=fmt["GT"].split("/"), ref="C", alt_allele="T",
        filters="PASS", info={}, fmt=fmt, n_alts=1,
        thresholds=variant_confidence.Thresholds(10, 20, 20, 30),
    )  # fmt: skip
    assert label is not None
    assert "allele_imbalance" not in label.reasons
    assert (
        (reason in label.reasons)
        if reason
        else ("allele_balance_unknown" not in label.reasons)
    )
