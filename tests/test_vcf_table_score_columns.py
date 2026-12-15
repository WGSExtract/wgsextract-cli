"""`vcf export`'s in-silico pathogenicity, splicing and conservation columns
(issue 1284), from VCFs annotated the way our annotators, Ensembl VEP and
fastVEP write them."""

from __future__ import annotations

import os
import re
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
from tests.htslib_helpers import needs_tools
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_annotation_helpers import (
    AM_HEADER,
    HG38_CHR1,
    REVEL_HEADER,
    _sample,
    _tsv,
    _vcf,
)
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.variant_scores import SCORE_COLUMNS
from wgsextract_cli.core.variant_table import COLUMN_NAMES, parse_header, variant_rows

from .test_vcf_table import _record
from .test_vcf_table import _tsv as _table_tsv

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

SCORES = tuple(column.name for column in SCORE_COLUMNS)

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL
_CONTIG_ID_RE = re.compile(r"(##contig=<[^>]*\bID=)([^,>]+)")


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
    if target.endswith((".gz", ".bgz")):
        return is_bgzf(target)
    return True


def _parse_tabix_col_args(
    str_args: list[str],
) -> tuple[bool, int, int, int, str] | None:
    """Parse ``tabix [-f] -s <c> -b <b> -e <e> <file>`` (separate or joined flags)."""
    idx = 0
    force = False
    if idx < len(str_args) and str_args[idx] == "-f":
        force = True
        idx += 1
    cols: dict[str, int] = {}
    while idx < len(str_args) - 1:
        tok = str_args[idx]
        if tok in ("-s", "-b", "-e") and idx + 1 < len(str_args) - 1:
            val = str_args[idx + 1]
            if not (val.isascii() and val.isdigit() and int(val) >= 1):
                return None
            cols[tok] = int(val)
            idx += 2
        elif len(tok) >= 3 and tok[:2] in ("-s", "-b", "-e"):
            val = tok[2:]
            if not (val.isascii() and val.isdigit() and int(val) >= 1):
                return None
            cols[tok[:2]] = int(val)
            idx += 1
        else:
            return None
    if set(cols) != {"-s", "-b", "-e"} or idx != len(str_args) - 1:
        return None
    target = str_args[idx]
    if not target or target.startswith("-"):
        return None
    return force, cols["-s"], cols["-b"], cols["-e"], target


def _rename_chrs_bgzf_vcf(
    pysam: Any, map_path: str, src_path: str, dst_path: str
) -> bool:
    """Emulate ``bcftools annotate --rename-chrs <map> -Oz -o <dst> <src>``."""
    mp, sp = Path(map_path), Path(src_path)
    if not mp.is_file() or not sp.is_file() or not is_bgzf(src_path):
        return False
    rename_map: dict[str, str] = {}
    for line in mp.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 2:
            return False
        rename_map[parts[0]] = parts[1]
    if not rename_map:
        return False
    with _PYSAM_LOCK:
        prev = pysam.set_verbosity(0)
        try:
            with (
                pysam.BGZFile(src_path, "rb") as fin,
                pysam.BGZFile(dst_path, "wb") as fout,
            ):
                for raw in fin:
                    line = raw.decode("utf-8")
                    if not line.endswith("\n"):
                        line += "\n"
                    if line.startswith("##contig=<"):
                        line = _CONTIG_ID_RE.sub(
                            lambda m: (
                                m.group(1) + rename_map.get(m.group(2), m.group(2))
                            ),
                            line,
                            count=1,
                        )
                    elif not line.startswith("#") and "\t" in line:
                        chrom, rest = line.split("\t", 1)
                        new_chrom = rename_map.get(chrom)
                        if new_chrom is not None:
                            line = f"{new_chrom}\t{rest}"
                    fout.write(line.encode("utf-8"))
            return True
        except (OSError, ValueError, UnicodeDecodeError):
            return False
        finally:
            pysam.set_verbosity(prev)


def _run_score_columns_pysam_op(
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
                except (OSError, ValueError):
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
                except (OSError, ValueError):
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
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # Intercept `bcftools annotate --rename-chrs <map> -Oz -o <dst> <src>`.
        if (
            len(str_args) == 7
            and str_args[0] == "annotate"
            and str_args[1] == "--rename-chrs"
            and str_args[3:5] == ["-Oz", "-o"]
        ):
            map_path, dst_path, src_path = str_args[2], str_args[5], str_args[6]
            if (
                not dst_path.startswith("-")
                and not src_path.startswith("-")
                and _rename_chrs_bgzf_vcf(pysam, map_path, src_path, dst_path)
            ):
                return (0, "", "")
            return None

        # Intercept index creation on BGZF VCFs only (never `-n`/`--nrecords`/`-s`).
        if str_args[0] == "index" and len(str_args) in (2, 3, 4):
            flags = str_args[1:-1]
            target = str_args[-1]
            allowed = {"-f", "--force", "-t", "--tbi", "-c", "--csi"}
            if (
                all(f in allowed for f in flags)
                and not ({"-t", "--tbi"} & set(flags) and {"-c", "--csi"} & set(flags))
                and target
                and not target.startswith("-")
                and target.endswith((".vcf.gz", ".vcf.bgz"))
                and Path(target).is_file()
                and is_bgzf(target)
            ):
                force = bool({"-f", "--force"} & set(flags))
                use_tbi = bool({"-t", "--tbi"} & set(flags))
                idx_path = Path(f"{target}.tbi" if use_tbi else f"{target}.csi")
                if not force and idx_path.exists():
                    return None
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_index(
                            target, preset="vcf", csi=not use_tbi, force=force
                        )
                        return (0, "", "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        # `tabix -l <bgzf>`
        if len(str_args) == 2 and str_args[0] == "-l":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or not is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    with pysam.TabixFile(target) as tb:
                        contigs = list(tb.contigs)
                        return (
                            0,
                            ("\n".join(contigs) + "\n") if contigs else "",
                            "",
                        )
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix [-f] -p vcf <bgzf>`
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
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)

        # `tabix [-f] -s <c> -b <b> -e <e> <bgzf>` (separate or joined)
        parsed = _parse_tabix_col_args(str_args)
        if parsed is not None:
            force, seq_col, start_col, end_col, target = parsed
            if (
                Path(target).is_file()
                and is_bgzf(target)
                and (force or not Path(f"{target}.tbi").exists())
            ):
                with _PYSAM_LOCK:
                    prev = pysam.set_verbosity(0)
                    try:
                        pysam.tabix_index(
                            target,
                            seq_col=seq_col - 1,
                            start_col=start_col - 1,
                            end_col=end_col - 1,
                            force=force,
                        )
                        return (0, "", "")
                    except (OSError, ValueError):
                        return None
                    finally:
                        pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_vcf_table_score_runtime(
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
                    result = _run_score_columns_pysam_op(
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


def _rows(header: str, records: list[str], **kwargs) -> dict:
    rows = (
        dict(zip(COLUMN_NAMES, row, strict=True))
        for row in variant_rows(records, parse_header(header.splitlines()), **kwargs)
    )
    return {(str(row["pos"]), row["alt"]): row for row in rows}


def _scores(row: dict) -> dict:
    return {name: row[name] for name in SCORES if row[name] is not None}


# Ensembl VEP 113 with --everything and the REVEL, AlphaMissense, CADD,
# SpliceAI (split_output=1) and Conservation plugins.
VEP_CSQ = (
    "Allele|Consequence|IMPACT|SYMBOL|Feature_type|Feature|BIOTYPE|CANONICAL|"
    "MANE_SELECT|SIFT|PolyPhen|REVEL|am_class|am_pathogenicity|CADD_PHRED|CADD_RAW|"
    "SpliceAI_pred_DS_AG|SpliceAI_pred_DS_AL|SpliceAI_pred_DS_DG|"
    "SpliceAI_pred_DS_DL|SpliceAI_pred_SYMBOL|Conservation"
)
VEP_HEADER = f"""##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##INFO=<ID=REVEL,Number=1,Type=Float,Description="REVEL score">
##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: {VEP_CSQ}">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1
"""


def _csq(*entries: str) -> str:
    return "CSQ=" + ",".join(entries)


# A canonical transcript scored as damaging, and the MANE Select one (which
# the table picks) scored as benign. The CADD plugin scored only the first.
CANONICAL = (
    "G|missense_variant|MODERATE|GENEA|Transcript|ENST2|protein_coding|YES||"
    "deleterious(0.01)|probably_damaging(0.998)|0.91|likely_pathogenic|0.97|"
    "27.3|4.12|0.00|0.00|0.00|0.00|GENEA|"
)
MANE = (
    "G|missense_variant|MODERATE|GENEA|Transcript|ENST1|protein_coding||NM_1.1|"
    "tolerated(0.3)|benign(0.012)|0.12|likely_benign|0.08|||"
    "0.02|0.41|0.00|0.03|GENEA|5.2"
)


def test_1284_vep_scores_follow_the_chosen_transcript():
    record = _record("chr1", "100", ".", "A", "G", "50", "PASS",
                     _csq(CANONICAL, MANE), "GT", "0/1")  # fmt: skip
    row = _rows(VEP_HEADER, [record])["100", "G"]
    assert row["transcript_id"] == "ENST1"
    assert _scores(row) == {
        # The MANE Select transcript's transcript-level scores...
        "revel": 0.12,
        "alphamissense_score": 0.08,
        "alphamissense_class": "likely_benign",
        "sift_score": 0.3,
        "sift_prediction": "tolerated",
        "polyphen_score": 0.012,
        "polyphen_prediction": "benign",
        "spliceai_max": 0.41,
        "gerp": 5.2,
        # ...and the variant's CADD scores, from the entry that has them.
        "cadd_raw": 4.12,
        "cadd_phred": 27.3,
    }


def test_1284_our_annotators_info_field_comes_before_vep():
    # `annotate revel` after `annotate vep`: INFO/REVEL wins over the plugin's.
    record = _record("chr1", "100", ".", "A", "G", "50", "PASS",
                     "REVEL=0.55;" + _csq(MANE), "GT", "0/1")  # fmt: skip
    assert _rows(VEP_HEADER, [record])["100", "G"]["revel"] == 0.55


def test_1284_unscored_is_empty_never_zero():
    blank = "G|missense_variant|MODERATE|GENEA|Transcript|ENST1|protein_coding||NM_1.1"
    records = [
        _record("chr1", "100", ".", "A", "G", "50", "PASS", _csq(blank), "GT", "0/1"),
        # A 0 score is a real score, and stays.
        _record("chr1", "200", ".", "A", "G", "50", "PASS", "REVEL=0", "GT", "0/1"),
    ]
    rows = _rows(VEP_HEADER, records)
    assert _scores(rows["100", "G"]) == {}
    assert _scores(rows["200", "G"]) == {"revel": 0.0}
    unannotated = (
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    plain = _rows(unannotated, ["chr1\t5\t.\tA\tG\t.\tPASS\t.\n"], sample_index=None)
    assert _scores(plain["5", "G"]) == {}


# fastVEP 0.6 with --sa-dir: its VEP-like CSQ and its INFO projections.
FASTVEP_HEADER = """##fileformat=VCFv4.2
##contig=<ID=chr1,length=248956422>
##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from fastVEP. Format: Allele|Consequence|IMPACT|SYMBOL|Feature_type|Feature|MANE_SELECT|SIFT|PolyPhen">
##INFO=<ID=SpliceAI,Number=.,Type=String,Description="SpliceAI annotations. Format: ALLELE|SYMBOL|DS_AG|DS_AL|DS_DG|DS_DL|DP_AG|DP_AL|DP_DG|DP_DL">
##INFO=<ID=FV_REVEL,Number=.,Type=String,Description="fastVEP REVEL annotations. Format: ALLELE|SCORE">
##INFO=<ID=FV_ALPHAMISSENSE,Number=.,Type=String,Description="fastVEP AlphaMissense annotations. Format: ALLELE|PATHOGENICITY|CLASS">
##INFO=<ID=FV_PHYLOP,Number=.,Type=String,Description="fastVEP PhyloP annotations. Format: ALLELE|SCORE">
##INFO=<ID=FV_GERP,Number=.,Type=String,Description="fastVEP GERP annotations. Format: ALLELE|SCORE">
##INFO=<ID=FV_DBNSFP,Number=.,Type=String,Description="fastVEP dbNSFP annotations. Format: ALLELE|SIFT|POLYPHEN">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1
"""


def test_1284_fastvep_projections_give_each_alt_its_own_scores():
    info = ";".join([
        "CSQ=T|missense_variant|MODERATE|GENE%20A|Transcript|ENST1|NM_1.1||,"
        "G|missense_variant|MODERATE|GENE%20A|Transcript|ENST1|NM_1.1||",
        # SpliceAI scores two genes for G; the row's gene (GENE A, escaped as
        # fastVEP writes it) is the one reported. A missing delta is '.'.
        "SpliceAI=T|GENE%20A|0.01|0.00|0.00|0.00|1|2|3|4,"
        "G|GENE%20A|0.50|.|0.02|0.00|1|2|3|4,G|GENEB|0.90|0.00|0.00|0.00|1|2|3|4",
        "FV_REVEL=T|0.1,G|0.95",
        # Two entries for G (overlapping genes): the class agrees with the
        # highest score.
        "FV_ALPHAMISSENSE=G|0.12|likely_benign,G|0.97|likely_pathogenic",
        "FV_PHYLOP=T|2.5,G|2.5",
        "FV_GERP=T|4.1,G|4.1",
        "FV_DBNSFP=G|deleterious(0.010)|probably_damaging(0.980)",
    ])  # fmt: skip
    record = _record("chr1", "300", ".", "C", "T,G", "50", "PASS", info, "GT", "1/2")
    rows = _rows(FASTVEP_HEADER, [record])
    assert _scores(rows["300", "T"]) == {
        "revel": 0.1, "spliceai_max": 0.01, "phylop": 2.5, "gerp": 4.1,
    }  # fmt: skip
    assert _scores(rows["300", "G"]) == {
        "revel": 0.95,
        "alphamissense_score": 0.97,
        "alphamissense_class": "likely_pathogenic",
        "spliceai_max": 0.5,
        "phylop": 2.5,
        "gerp": 4.1,
        "sift_score": 0.01,
        "sift_prediction": "deleterious",
        "polyphen_score": 0.98,
        "polyphen_prediction": "probably_damaging",
    }


@pytest.mark.parametrize(
    ("highest_class", "expected_class"),
    [("ambiguous", "ambiguous"), (".", "likely_pathogenic")],
)
def test_1284_fastvep_alphamissense_keeps_the_highest_scoring_entrys_class(
    highest_class, expected_class
):
    """A lower-scoring entry supplies the class only if the winner lacks one."""
    info = (
        f"FV_ALPHAMISSENSE=G|0.4|likely_pathogenic,G|0.8|{highest_class},"
        "T|0.99|likely_benign"
    )
    record = _record("chr1", "300", ".", "C", "T,G", "50", "PASS", info, "GT", "1/2")
    assert _scores(_rows(FASTVEP_HEADER, [record])["300", "G"]) == {
        "alphamissense_score": 0.8,
        "alphamissense_class": expected_class,
    }


def test_1284_per_site_scores_of_a_multiallelic_record():
    """A Number=1 score can't belong to two ALTs, except conservation, which
    is the position's. A gVCF's <NON_REF> isn't a second ALT."""
    header = """##fileformat=VCFv4.2
##INFO=<ID=REVEL,Number=1,Type=Float,Description="REVEL score">
##INFO=<ID=PHYLOP,Number=1,Type=Float,Description="PhyloP conservation score">
##INFO=<ID=CADD_PHRED,Number=A,Type=Float,Description="CADD v1.7 PHRED-scaled score">
##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">
#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1
"""
    records = [
        _record("chr1", "100", ".", "C", "T,G", "50", "PASS",
                "REVEL=0.9;PHYLOP=3.1;CADD_PHRED=12,31", "GT", "1/2"),
        _record("chr1", "200", ".", "C", "T,<NON_REF>", "50", "PASS",
                "REVEL=0.7", "GT", "0/1"),
    ]  # fmt: skip
    rows = _rows(header, records)
    assert _scores(rows["100", "T"]) == {"phylop": 3.1, "cadd_phred": 12.0}
    assert _scores(rows["100", "G"]) == {"phylop": 3.1, "cadd_phred": 31.0}
    assert _scores(rows["200", "T"]) == {"revel": 0.7}


# --- end to end: our annotators, then vcf export ----------------------------

pytestmark_tools = needs_tools("bcftools", "bgzip", "tabix")


def _annotate(tmp_path: Path, sample: str) -> str:
    """Run each score annotator on the last one's output, from its resource
    files in the formats `ref` installs or the user supplies."""
    revel = _tsv(
        tmp_path / "revel.tsv.gz",
        REVEL_HEADER,
        ["1 100 100 C T 0.812", "1 200 200 A G 0.2", "1 200 200 A T 0.93"],
    )
    am = _tsv(
        tmp_path / "am.tsv.gz",
        AM_HEADER,
        [
            "chr1 100 C T hg38 P1 ENST1 A1V 0.9512 likely_pathogenic",
            "chr1 200 A T hg38 P1 ENST1 K2E 0.21 likely_benign",
        ],
    )
    cadd_header = "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED"
    cadd = _tsv(
        tmp_path / "cadd.tsv.gz",
        cadd_header,
        ["1 100 C T 2.5 24.1", "1 200 A G 0.1 3.2", "1 200 A T 3 30"],
    )
    cadd_indel = _tsv(
        tmp_path / "cadd_indel.tsv.gz", cadd_header, ["1 400 CA C 4.2 31"]
    )
    spliceai = _vcf(
        tmp_path / "spliceai.vcf.gz",
        [
            "100 . C T . . SpliceAI=T|G1|0.01|0.30|.|0.02|1|2|3|4 GT 0/1",
            "200 . A G . . SpliceAI=G|G1|0.00|0.00|0.00|0.00|1|2|3|4 GT 0/1",
            "200 . A T . . SpliceAI=T|G1|0.85|0.00|0.10|0.00|1|2|3|4,"
            "T|G2|0.95|0.00|0.00|0.00|1|2|3|4 GT 0/1",
        ],
        contig="1",
        info=("SpliceAI",),
    )
    phylop = _tsv(
        tmp_path / "phylop.tsv.gz",
        "#Chr\tStart\tEnd\tScore",
        ["1 100 100 3.25", "1 200 200 -1.5", "1 400 400 0.5"],
    )
    pyBigWig = pytest.importorskip("pyBigWig")
    gerp = str(tmp_path / "gerp.bw")
    bw = pyBigWig.open(gerp, "w")
    bw.addHeader([("1", HG38_CHR1)])
    bw.addEntries("1", 99, values=[2.5], span=1, step=1)
    bw.addEntries("1", 199, values=[-1.0], span=1, step=1)
    bw.addEntries("1", 399, values=[1.0, 3.0], span=1, step=1)
    bw.close()
    steps = [
        ("revel", "--revel-file", revel),
        ("alphamissense", "--am-file", am),
        ("cadd", "--cadd-file", cadd, "--cadd-indel-file", cadd_indel),
        ("spliceai", "--spliceai-file", spliceai),
        ("phylop", "--phylop-file", phylop),
        ("gerp", "--gerp-file", gerp),
    ]  # fmt: skip
    vcf = sample
    for command, *options in steps:
        outdir = tmp_path / command
        run_wgsextract(
            "annotate", command, "--input", vcf, *options, "--outdir", str(outdir)
        )
        vcf = str(outdir / f"{command}_annotated.vcf.gz")
    return vcf


@pytestmark_tools
def test_1284_annotator_scores_match_across_tsv_parquet_and_sqlite(tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    sample = _sample(tmp_path, [
        "100 snv C T . PASS . GT 0/1",
        "200 multi A G,T . PASS . GT 1/2",
        "400 del CA C . PASS . GT 1/1",
        "500 plain G A . PASS . GT 0/1",
    ])  # fmt: skip
    annotated = _annotate(tmp_path, sample)
    out = tmp_path / "table"
    for fmt in ("tsv", "parquet"):
        run_wgsextract("vcf", "export", "--vcf-input", annotated, "--outdir", str(out),
                       "--format", fmt)  # fmt: skip

    tsv = {
        key: tuple(row[c] for c in SCORES)
        for key, row in _table_tsv(out / "gerp_annotated_variants.tsv").items()
    }
    empty = ("",) * 4
    assert tsv == {
        # revel, alphamissense score and class, cadd raw and phred,
        # spliceai_max, phylop, gerp, then SIFT and PolyPhen (VEP only).
        ("100", "T"): ("0.812", "0.9512", "likely_pathogenic", "2.5", "24.1",
                       "0.3", "3.25", "2.5", *empty),
        # Split by the first annotator: each ALT keeps its own scores, and
        # SpliceAI's highest gene for T (no gene to prefer without VEP).
        ("200", "G"): ("0.2", "", "", "0.1", "3.2", "0.0", "-1.5", "-1.0", *empty),
        ("200", "T"): ("0.93", "0.21", "likely_benign", "3.0", "30.0", "0.95",
                       "-1.5", "-1.0", *empty),
        # GERP's highest over the deletion's REF bases.
        ("400", "C"): ("", "", "", "4.2", "31.0", "", "0.5", "3.0", *empty),
        # Nothing scored it: every score column empty, never 0.
        ("500", "A"): ("",) * len(SCORES),
    }  # fmt: skip

    def text(value: object) -> str:
        return "" if value is None else str(value)

    table = pq.read_table(out / "gerp_annotated_variants.parquet")
    parquet = {
        (str(row["pos"]), row["alt"]): tuple(text(row[c]) for c in SCORES)
        for row in table.to_pylist()
    }
    db = sqlite3.connect(out / "gerp_annotated_variants.sqlite")
    db.row_factory = sqlite3.Row
    sqlite = {
        (str(row["pos"]), row["alt"]): tuple(text(row[c]) for c in SCORES)
        for row in db.execute("SELECT * FROM variants")
    }
    typed = db.execute(
        "SELECT typeof(revel), typeof(alphamissense_class), typeof(cadd_phred), "
        "typeof(spliceai_max) FROM variants WHERE pos = 100"
    ).fetchone()
    annotations = db.execute(
        "SELECT value FROM metadata WHERE key = 'annotations'"
    ).fetchone()[0]
    db.close()
    assert parquet == sqlite == tsv
    assert tuple(typed) == ("real", "text", "real", "real")
    assert set(annotations.split(",")) >= {
        "revel", "alphamissense", "cadd", "spliceai", "phylop", "gerp",
    }  # fmt: skip


def test_1284_review_a_score_entry_must_name_its_alt():
    """Review of issue 1284: a record split without OLD_MULTIALLELIC may keep
    another ALT's SpliceAI and fastVEP entries; they don't score this ALT."""
    info = "SpliceAI=T|GENEA|0.9|0|0|0|1|2|3|4;FV_REVEL=T|0.8"
    record = _record("chr1", "300", ".", "C", "G", "50", "PASS", info, "GT", "0/1")
    assert _scores(_rows(FASTVEP_HEADER, [record])["300", "G"]) == {}


@pytest.mark.parametrize(
    ("original_alts", "score_alleles", "expected"),
    [
        ("AT,T", "AT,T", {"spliceai_max": 0.3, "revel": 0.4}),
        ("AT,T", "T", {}),
        ("AT,G", "T", {"spliceai_max": 0.9, "revel": 0.8}),
    ],
)
def test_1284_normalized_alt_does_not_take_another_original_alts_scores(
    original_alts, score_alleles, expected
):
    splice = {"AT": "AT|GENEA|0.3|0|0|0|1|2|3|4", "T": "T|GENEA|0.9|0|0|0|1|2|3|4"}
    revel = {"AT": "AT|0.4", "T": "T|0.8"}
    alleles = score_alleles.split(",")
    info = ";".join(
        [
            f"OLD_MULTIALLELIC=chr1|299|AC|{original_alts}|1",
            "SpliceAI=" + ",".join(splice[a] for a in alleles),
            "FV_REVEL=" + ",".join(revel[a] for a in alleles),
        ]
    )
    record = _record("chr1", "300", ".", "C", "T", "50", "PASS", info, "GT", "0/1")
    assert _scores(_rows(FASTVEP_HEADER, [record])["300", "T"]) == expected


@pytestmark_tools
def test_1284_spliceai_refresh_scores_the_normalized_alt_without_reviving_stale_scores(
    tmp_path,
):
    from tests.vcf_pipeline_helpers import fast_bgzip_index_text

    header = FASTVEP_HEADER.replace(
        "#CHROM",
        '##INFO=<ID=OLD_MULTIALLELIC,Number=1,Type=String,Description="Original record">\n'
        "#CHROM",
    )
    info = (
        "OLD_MULTIALLELIC=chr1|299|AC|AT,T|1;"
        "SpliceAI=T|GENEA|0.9|0|0|0|1|2|3|4;FV_REVEL=T|0.8"
    )
    sample = fast_bgzip_index_text(
        tmp_path / "sample.vcf.gz",
        header + _record("chr1", "300", ".", "C", "T", "50", "PASS", info, "GT", "0/1"),
    )
    resource = _vcf(
        tmp_path / "spliceai.vcf.gz",
        ["300 . C T . . SpliceAI=T|GENEA|0.75|0|0|0|1|2|3|4 GT 0/1"],
        info=("SpliceAI",),
    )
    out = tmp_path / "results"
    run_wgsextract(
        "annotate", "spliceai", "--input", str(sample), "--spliceai-file", resource,
        "--outdir", str(out),
    )  # fmt: skip
    run_wgsextract(
        "vcf", "export", "--vcf-input", str(out / "spliceai_annotated.vcf.gz"),
        "--outdir", str(out), "--format", "tsv",
    )  # fmt: skip
    row = _table_tsv(out / "spliceai_annotated_variants.tsv")["300", "T"]
    assert row["spliceai_max"] == "0.75"
    assert row["revel"] == ""


@pytest.mark.parametrize(
    ("tag", "value", "column", "expected"),
    [
        ("CADD_RAW", "1.5", "cadd_raw", 1.5),
        ("am_class", "ambiguous", "alphamissense_class", "ambiguous"),
    ],
)
def test_1284_review_one_field_of_a_pair_alone_is_exported(
    tag, value, column, expected
):
    """Review of issue 1284: a VCF with only CADD_RAW (or only am_class)
    exported nothing."""
    header = (
        "##fileformat=VCFv4.2\n"
        f'##INFO=<ID={tag},Number=A,Type=String,Description="x">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    )
    rows = _rows(header, [f"chr1\t5\t.\tA\tG\t.\tPASS\t{tag}={value}\n"],
                 sample_index=None)  # fmt: skip
    assert rows["5", "G"][column] == expected


def test_1284_review_spliceai_is_the_genes_highest_else_any_genes():
    """Review of issue 1284: the row's gene's highest delta, from any of its
    entries; another gene's only when the row's gene has none."""
    csq = (
        "Allele|Consequence|SYMBOL|Feature_type|Feature|MANE_SELECT|"
        "SpliceAI_pred_DS_AG|SpliceAI_pred_DS_AL|SpliceAI_pred_DS_DG|"
        "SpliceAI_pred_DS_DL|SpliceAI_pred_SYMBOL"
    )
    header = VEP_HEADER.replace(VEP_CSQ, csq)
    chosen = "G|missense_variant|GENEA|Transcript|ENST1|NM_1|||||GENEA"
    other = "G|intron_variant|GENEA|Transcript|ENST2||0.1|0.4|0|0|GENEA"
    gene_b = "G|intron_variant|GENEB|Transcript|ENST3||0.9|0|0|0|GENEB"
    vep = _record("chr1", "100", ".", "A", "G", "50", "PASS",
                  _csq(chosen, other, gene_b), "GT", "0/1")  # fmt: skip
    assert _rows(header, [vep])["100", "G"]["spliceai_max"] == 0.4
    # SpliceAI INFO: the row's gene is unscored ('.'), so GENEB's.
    info = (
        "CSQ=G|missense_variant|MODERATE|GENEA|Transcript|ENST1|NM_1.1||;"
        "SpliceAI=G|GENEA|.|.|.|.|1|2|3|4,G|GENEB|0.7|0|0|0|1|2|3|4"
    )
    record = _record("chr1", "300", ".", "C", "G", "50", "PASS", info, "GT", "0/1")
    assert _rows(FASTVEP_HEADER, [record])["300", "G"]["spliceai_max"] == 0.7
