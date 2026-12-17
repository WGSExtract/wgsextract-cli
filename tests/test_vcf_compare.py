"""Issue #1295: local allele agreement is not genotype or reference agreement."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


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


def _run_compare_pysam_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    samtools_expected: Path | None,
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
        # Intercept `bcftools view --no-version -h <path>` only (delegate plain `-h`).
        if (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[3]
            if not target or target.startswith("-") or not Path(target).is_file():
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
            if not target or target.startswith("-") or not Path(target).is_file():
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
            if not target or target.startswith("-") or not Path(target).is_file():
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

        # Intercept CSI indexing on BGZF VCFs only (never `-n`/`--nrecords`/`-s`).
        if (len(str_args) == 2 and str_args[0] == "index") or (
            len(str_args) == 3 and str_args[0] == "index" and str_args[1] == "--csi"
        ):
            target = str_args[-1]
            if (
                not target
                or target.startswith("-")
                or not target.endswith((".vcf.gz", ".vcf.bgz"))
                or not Path(target).is_file()
                or not is_bgzf(target)
                or Path(f"{target}.csi").exists()
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.tabix_index(target, preset="vcf", csi=True, force=False)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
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
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, samtools_expected, path_env):
        if len(str_args) == 2 and str_args[0] == "faidx":
            target = str_args[1]
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or is_bgzf(target)
            ):
                return None
            with _PYSAM_LOCK:
                prev = pysam.set_verbosity(0)
                try:
                    pysam.faidx(target)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_vcf_compare_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests.vcf_pipeline_helpers import install_cached_build_parser

    install_cached_build_parser(monkeypatch)
    bcftools_expected = _resolve_pinned_tool("bcftools")
    tabix_expected = _resolve_pinned_tool("tabix")
    samtools_expected = _resolve_pinned_tool("samtools")
    trusted: list[Any] = []
    if _get_pysam() is not None and (
        bcftools_expected or tabix_expected or samtools_expected
    ):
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
                    result = _run_compare_pysam_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        tabix_expected=tabix_expected,
                        samtools_expected=samtools_expected,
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


def _vcf(path, records, *, chrom="chr1", length=80, metadata="", samples=("NA",)):
    header = (
        "##fileformat=VCFv4.2\n" + metadata + f"##contig=<ID={chrom},length={length}>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">\n'
        '##FORMAT=<ID=FT,Number=1,Type=String,Description="Genotype filter">\n'
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">\n'
        '##INFO=<ID=CSQ,Number=.,Type=String,Description="Format: Allele|Consequence|SYMBOL|ALLELE_NUM">\n'
        '##FILTER=<ID=LowQual,Description="Low quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
    )
    path.write_text(
        header + "".join(f"{chrom}\t{row}\n" for row in records),
        encoding="utf-8",
        newline="\n",
    )
    return path


def _rows(path):
    with path.open(encoding="utf-8") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def _inputs(a, b):
    return (f"a={a}", f"b={b}")


@pytest.fixture
def callsets(tmp_path):
    build = "##reference=GRCh38\n"
    a = _vcf(
        tmp_path / "caller-a.vcf",
        [
            "10\t.\tA\tG,T\t.\tPASS\tCSQ=G|missense_variant|GENE1|1,T|synonymous_variant|GENE2|2\tGT\t1/2\t0/0",
            "20\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\t0/0",
            "30\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\t0/0",
            "40\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\t0/0",
            "50\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\t0/0",
            "60\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\t0/0",
            "70\t.\tA\tC\t.\tPASS\t.\tGT\t0/1\t0/0",
        ],
        metadata=build,
        samples=("NA", "OTHER"),
    )
    b = _vcf(
        tmp_path / "caller-b.vcf",
        [
            "10\t.\tA\tG\t.\tPASS\t.\tGT\t0|1",
            "10\t.\tA\tT\t.\tPASS\t.\tGT\t1/1",
            "20\t.\tA\tG\t.\tPASS\t.\tGT\t0/0",
            "30\t.\tA\t.\t.\tPASS\t.\tGT\t./.",
            "55\t.\tA\tG\t.\tPASS\t.\tGT\t1",
            "60\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            "70\t.\tA\tC\t.\tLowQual\t.\tGT\t0/1",
        ],
        chrom="1",
        metadata=build,
    )
    gvcf = _vcf(
        tmp_path / "caller-b.g.vcf",
        [
            "25\t.\tA\t<NON_REF>\t.\tPASS\tEND=34\tGT:MIN_DP:GQ\t0/0:30:60",
            "35\t.\tA\t<NON_REF>\t.\tPASS\tEND=45\tGT:MIN_DP:GQ\t0/0:30:60",
            "47\t.\tA\t<NON_REF>\t.\tPASS\tEND=51\tGT:MIN_DP:GQ\t0/0:1:60",
        ],
        chrom="1",
        metadata=build + "##source=HaplotypeCaller\n",
    )
    return a, b, gvcf


def test_compare_1295_counts_carried_alt_and_genotype_separately(callsets, tmp_path):
    a, b, _ = callsets
    outdir = tmp_path / "comparison"
    run_wgsextract(
        "vcf",
        "compare",
        "--callset",
        f"a={a}",
        "--callset",
        f"b={b}",
        "--sample",
        "a=NA",
        "--emit-variants",
        "--emit-vcf",
        "--outdir",
        str(outdir),
    )
    summary = json.loads((outdir / "compare.summary.json").read_text(encoding="utf-8"))
    total = next(row for row in summary["pairs"] if row["variant_type"] == "all")
    assert (
        total["shared_alt"],
        total["a_only_observed"],
        total["b_only_observed"],
    ) == (2, 6, 2)
    assert (total["gt_compared"], total["gt_equal"], total["gt_concordance"]) == (
        2,
        1,
        0.5,
    )
    states = {
        r["pos"]: r["b_state"]
        for r in _rows(outdir / "compare.variants.tsv")
        if r["alt"] == "C"
    }
    assert states == {
        "30": "no_call",
        "40": "absent",
        "50": "absent",
        "60": "other_alt",
        "70": "filtered",
    }
    anchor = outdir / "compare.anchor.vcf.gz"
    assert (outdir / "compare.anchor.vcf.gz.csi").is_file()
    indexed = run_command(
        [
            "bcftools",
            "query",
            "-r",
            "chr1:10",
            "-f",
            "%ALT\t%WGSE_COMPARE_STATE\n",
            anchor,
        ],
        capture_output=True,
    ).stdout
    assert indexed.splitlines() == ["G\tcarried,carried", "T\tcarried,carried"]
    table = api.vcf.export(api.VcfExportParams(vcf_input=anchor, outdir=outdir))
    exported = _rows(
        Path(
            next(
                record.path
                for record in table.outputs
                if record.role == "variant_table"
            )
        )
    )
    assert {r["alt"]: r["gene"] for r in exported if r["pos"] == "10"} == {
        "G": "GENE1",
        "T": "GENE2",
    }


def test_compare_1295_strict_exclusion_requires_callable_gvcf(callsets, tmp_path):
    a, b, g = callsets
    strict = tmp_path / "strict"
    opts = api.VcfCompareParams(
        callset=_inputs(a, b),
        sample=("a=NA",),
        mode="unique",
        include=("a",),
        exclude=("b",),
        reference_evidence="gvcf",
        emit_vcf=True,
        outdir=strict,
    )
    result = api.vcf.compare(replace(opts, gvcf=(f"b={g}",)))
    rows = {row["pos"]: row for row in _rows(strict / "compare.variants.tsv")}
    assert [
        (rows[pos]["b_state"], rows[pos]["decision"])
        for pos in ("20", "30", "40", "50")
    ] == [
        ("uncovered", "inconclusive"),
        ("no_call", "inconclusive"),
        ("callable_reference", "retained"),
        ("low_quality_reference", "inconclusive"),
    ]
    manifest = json.loads(result.manifest_path().read_text(encoding="utf-8"))
    assert {r["role"] for r in manifest["inputs"] if r.get("fingerprint")} == {
        "callset:a",
        "callset:b",
        "gvcf:b",
    }
    assert manifest["metrics"]["retained"] == 1
    no_evidence = tmp_path / "no-evidence"
    result = api.vcf.compare(replace(opts, outdir=no_evidence))
    rows = {row["pos"]: row for row in _rows(no_evidence / "compare.variants.tsv")}
    assert rows["20"]["b_state"] == "not_called"
    assert rows["40"]["b_state"] == "not_assessed"
    assert rows["20"]["decision"] == rows["40"]["decision"] == "inconclusive"
    assert {"vcf_compare_no_reference_evidence"} <= {
        warning.code for warning in result.warnings
    }


def test_compare_1295_concordance_counts_callable_one_sided_alleles(callsets, tmp_path):
    a, b, gvcf = callsets
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            sample=("a=NA",),
            reference_evidence="gvcf",
            gvcf=(f"b={gvcf}",),
            outdir=tmp_path,
        )
    )
    totals = next(
        row
        for row in _rows(tmp_path / "compare.summary.tsv")
        if row["variant_type"] == "all"
    )
    assert (totals["a_only_observed"], totals["a_only_callable"]) == ("6", "1")


def test_compare_1295_companion_cannot_mask_overlapping_primary_alt(tmp_path):
    build = "##reference=GRCh38\n"
    a = _vcf(
        tmp_path / "a.vcf",
        [
            "11\t.\tC\tG\t.\tPASS\t.\tGT\t0/1",
            "20\t.\tAC\tA\t.\tPASS\t.\tGT\t0/1",
            "30\t.\tA\tAT\t.\tPASS\t.\tGT\t0/1",
            "40\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            "50\t.\tAC\tA\t.\tPASS\t.\tGT\t0/1",
            "60\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            "70\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
        ],
        metadata=build,
    )
    b = _vcf(
        tmp_path / "b.vcf",
        [
            "10\t.\tAC\tA\t.\tPASS\t.\tGT\t0/1",
            "21\t.\tC\tG\t.\tPASS\t.\tGT\t0/1",
            "31\t.\tC\tG\t.\tLowQual\t.\tGT\t0/1",
            "51\t.\tC\t.\t.\tPASS\t.\tGT\t./.",
            "58\t.\tA\t<NON_REF>\t.\tPASS\tEND=62\tGT\t./.",
            "68\t.\tA\t.\t.\tLowQual\tEND=72\tGT\t0/0",
        ],
        chrom="1",
        metadata=build,
    )
    g = _vcf(
        tmp_path / "b.g.vcf",
        ["1\t.\tA\t<NON_REF>\t.\tPASS\tEND=80\tGT:MIN_DP:GQ\t0/0:30:60"],
        chrom="1",
        metadata=build + "##source=HaplotypeCaller\n",
    )
    outdir = tmp_path / "comparison"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            gvcf=(f"b={g}",),
            mode="unique",
            include=("a",),
            exclude=("b",),
            reference_evidence="gvcf",
            outdir=outdir,
        )
    )
    rows = _rows(outdir / "compare.variants.tsv")
    assert [
        (row["pos"], row["b_state"], row["decision"])
        for row in rows
        if row["a_state"] == "carried"
    ] == [
        ("11", "variant_evidence", "inconclusive"),
        ("20", "variant_evidence", "inconclusive"),
        ("30", "filtered", "inconclusive"),
        ("40", "callable_reference", "retained"),
        ("50", "no_call", "inconclusive"),
        ("60", "no_call", "inconclusive"),
        ("70", "filtered", "inconclusive"),
    ]


def test_compare_1295_unverified_override_does_not_bypass_known_mismatch(tmp_path):
    row = ["10\t.\tA\tC\t.\tPASS\t.\tGT\t0/1"]
    a = _vcf(tmp_path / "a.vcf", row)
    b = _vcf(tmp_path / "b.vcf", row)
    outdir = tmp_path / "comparison"
    result = api.vcf.compare(
        api.VcfCompareParams(callset=_inputs(a, b), outdir=outdir), check=False
    )
    assert result.exit_code == 2
    assert "unverified-build" in result.error.message
    assert not (outdir / "compare.summary.json").exists()
    result = api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b), outdir=outdir, allow_unverified_build=True
        )
    )
    assert result.details["allow_unverified_build"]
    assert "vcf_compare_unverified_build" in {
        warning.code for warning in result.warnings
    }
    _vcf(a, row, metadata="##reference=GRCh38\n")
    _vcf(b, row, metadata="##reference=GRCh37\n")
    for override in (False, True):
        result = api.vcf.compare(
            api.VcfCompareParams(
                callset=_inputs(a, b), outdir=outdir, allow_unverified_build=override
            ),
            check=False,
        )
        assert result.exit_code == 2
        assert "build mismatch" in result.error.message


def test_compare_1295_bed_is_applied_after_left_alignment(tmp_path):
    ref = tmp_path / "reference.fa"
    seq = "C" + "A" * 79
    ref.write_bytes(f">chr1\n{seq}\n".encode("ascii"))
    run_command(["samtools", "faidx", ref])
    md5 = hashlib.md5(seq.encode()).hexdigest()
    a = _vcf(tmp_path / "shifted.vcf", ["7\t.\tAA\tA\t.\tPASS\t.\tGT\t0/1"])
    b = _vcf(tmp_path / "aligned.vcf", ["1\t.\tCA\tC\t.\tPASS\t.\tGT\t0/1"], chrom="1")
    for path in (a, b):
        path.write_text(
            path.read_text(encoding="utf-8").replace(
                "length=80>", f"length=80,md5={md5}>"
            ),
            encoding="utf-8",
            newline="\n",
        )
    bed = tmp_path / "panel.bed"
    bed.write_text("1\t0\t1\n", encoding="utf-8", newline="\n")
    outdir = tmp_path / "panel"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            mode="shared",
            include=("a", "b"),
            ref=ref,
            bed=bed,
            outdir=outdir,
            emit_vcf=True,
        )
    )
    assert [
        (r["chrom"], r["pos"], r["ref"], r["alt"], r["decision"])
        for r in _rows(outdir / "compare.variants.tsv")
    ] == [("chr1", "1", "CA", "C", "retained")]
    expected = _vcf(tmp_path / "expected.vcf", ["1\t.\tCA\tC\t.\tPASS\t.\tGT\t0/1"])
    oracle = tmp_path / "expected.vcf.gz"
    run_command(["bcftools", "view", "-Oz", "-o", oracle, expected])
    run_command(["bcftools", "index", oracle])
    intersection = run_command(
        # contract: exact REF and ALT identity, not just position or allele type.
        [
            "bcftools",
            "isec",
            "-c",
            "none",
            "-n",
            "=2",
            outdir / "compare.anchor.vcf.gz",
            oracle,
        ],
        capture_output=True,
    ).stdout
    assert intersection.splitlines() == ["chr1\t1\tCA\tC\t11"]


def test_compare_1582_atomizes_mnps_without_losing_original_dosage(tmp_path):
    ref = tmp_path / "GRCh38.fa"
    ref.write_bytes((">chr1\nCAAAAAAA" + "AC" * 36 + "\n").encode("ascii"))
    run_command(["samtools", "faidx", ref])
    build = "##reference=GRCh38\n"
    a = _vcf(
        tmp_path / "a.vcf",
        [
            "7\t.\tAA\tA\t.\tPASS\t.\tGT\t0/1",
            "9\t.\tAC\tGT,GG\t.\tPASS\tCSQ=GT|missense_variant|GENE|1\tGT\t1|2",
            "13\t.\tAC\tGT,<NON_REF>\t.\tPASS\t.\tGT\t1/2",
            "17\t.\tAC\tGT\t.\tPASS\t.\tGT:FT\t0/1:LowQual",
        ],
        metadata=build,
    )
    b = _vcf(
        tmp_path / "b.vcf",
        [
            "1\t.\tCA\tC\t.\tPASS\t.\tGT\t0/1",
            "9\t.\tA\tG\t.\tPASS\t.\tGT\t1/1",
            "10\t.\tC\tG,T\t.\tPASS\t.\tGT\t1/2",
            "13\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
            "14\t.\tC\tT\t.\tPASS\t.\tGT\t0/1",
            "17\t.\tA\tG\t.\tPASS\t.\tGT\t0/1",
        ],
        chrom="1",
        metadata=build,
    )
    outdir = tmp_path / "comparison"
    params = api.VcfCompareParams(
        callset=_inputs(a, b),
        outdir=outdir,
        emit_vcf=True,
        emit_variants=True,
        ref=ref,
        allow_unverified_build=True,
    )
    api.vcf.compare(params)
    table = outdir / "compare.variants.tsv"
    assert [(r["pos"], r["alt"]) for r in _rows(table) if r["support"] == "2"] == [
        ("1", "C")
    ]
    result = api.vcf.compare(replace(params, atomize=True))
    assert result.details["normalization"] == "atomize_left_align"
    assert [
        (r["pos"], r["alt"], r["a_state"], r["a_dosage"], r["b_dosage"])
        for r in _rows(table)
    ] == [
        ("1", "C", "carried", "1", "1"),
        ("9", "G", "carried", "2", "2"),
        ("10", "G", "carried", "1", "1"),
        ("10", "T", "carried", "1", "1"),
        ("13", "G", "partial_alt", "1", "1"),
        ("14", "T", "partial_alt", "1", "1"),
        ("17", "G", "filtered", "", "1"),
    ]
    summary = json.loads((outdir / "compare.summary.json").read_text(encoding="utf-8"))
    total = next(r for r in summary["pairs"] if r["variant_type"] == "all")
    assert (total["shared_alt"], total["gt_compared"], total["gt_equal"]) == (6, 4, 4)
    anchor = outdir / "compare.anchor.vcf.gz"
    projected = run_command(
        ["bcftools", "query", "-r", "chr1:9-10", "-f", "%POS\t%CSQ[\t%GT]\n", anchor],
        capture_output=True,
    ).stdout
    assert projected.splitlines() == ["9\t.\t1|1", "10\t.\t.|1", "10\t.\t1|."]


def test_compare_1582_does_not_carry_primitives_from_uncalled_alts(tmp_path):
    ref = tmp_path / "GRCh38.fa"
    ref.write_bytes((">chr1\n" + "AC" * 40 + "\n").encode("ascii"))
    run_command(["samtools", "faidx", ref])
    a = _vcf(tmp_path / "a.vcf", ["9\t.\tAC\tG,GTC\t.\tPASS\t.\tGT\t0/1"])
    b = _vcf(tmp_path / "b.vcf", ["9\t.\tA\tAT\t.\tPASS\t.\tGT\t0/1"])
    outdir = tmp_path / "comparison"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            atomize=True,
            allow_unverified_build=True,
            emit_partition_vcfs=True,
            outdir=outdir,
            ref=ref,
        )
    )
    query = run_command(
        [
            "bcftools",
            "query",
            "-f",
            "%POS\t%REF\t%ALT\n",
            outdir / "compare.only_b.vcf.gz",
        ],
        capture_output=True,
    ).stdout
    assert query.splitlines() == ["9\tA\tAT"]


def test_compare_1582_partition_vcfs_follow_observed_pairs(callsets, tmp_path):
    a, b, gvcf = callsets
    outdir = tmp_path / "comparison"
    params = api.VcfCompareParams(
        callset=_inputs(a, b),
        sample=("a=NA",),
        reference_evidence="gvcf",
        gvcf=(f"b={gvcf}",),
        emit_partition_vcfs=True,
        outdir=outdir,
    )
    result = api.vcf.compare(params)
    expected = {
        "shared": ["10\tG\tcarried,carried", "10\tT\tcarried,carried"],
        "only_a": [
            "20\tG\tcarried,uncovered",
            "30\tC\tcarried,no_call",
            "40\tC\tcarried,callable_reference",
            "50\tC\tcarried,low_quality_reference",
            "60\tC\tcarried,other_alt",
            "70\tC\tcarried,filtered",
        ],
        "only_b": ["55\tG\tnot_assessed,carried", "60\tG\tother_alt,carried"],
    }
    roles = {output.role for output in result.outputs}
    for name, rows in expected.items():
        path = outdir / f"compare.{name}.vcf.gz"
        assert {f"compare_{name}", f"compare_{name}_index"} <= roles
        query = run_command(
            [
                "bcftools",
                "query",
                "-r",
                "chr1:1-80",
                "-f",
                "%POS\t%ALT\t%WGSE_COMPARE_STATE\n",
                path,
            ],
            capture_output=True,
        ).stdout
        assert query.splitlines() == rows
        assert not run_command(
            ["bcftools", "query", "-l", path], capture_output=True
        ).stdout
    assert not (outdir / "compare.anchor.vcf.gz").exists()
    api.vcf.compare(replace(params, emit_partition_vcfs=False))
    assert not list(outdir.glob("compare.*.vcf.gz*"))


def test_compare_1582_atomized_sites_use_intact_gvcf_blocks(tmp_path):
    ref = tmp_path / "GRCh38.fa"
    ref.write_bytes((">chr1\n" + "AC" * 40 + "\n").encode("ascii"))
    run_command(["samtools", "faidx", ref])
    build = "##reference=GRCh38\n"
    a = _vcf(tmp_path / "a.vcf", ["9\t.\tAC\tGT\t.\tPASS\t.\tGT\t0/1"], metadata=build)
    b = _vcf(
        tmp_path / "b.g.vcf",
        ["1\t.\tA\t<NON_REF>\t.\tPASS\tEND=80\tGT:MIN_DP:GQ\t0/0:30:60"],
        metadata=build + "##source=HaplotypeCaller\n",
    )
    outdir = tmp_path / "comparison"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            ref=ref,
            atomize=True,
            outdir=outdir,
            allow_unverified_build=True,
            mode="unique",
            include=("a",),
            exclude=("b",),
            reference_evidence="gvcf",
            region="chr1:10",
        )
    )
    assert [
        (r["pos"], r["b_state"], r["decision"])
        for r in _rows(outdir / "compare.variants.tsv")
    ] == [("10", "callable_reference", "retained")]


def test_compare_1295_truncated_bed_reports_invalid_scope(callsets, tmp_path):
    a, b, _ = callsets
    bed = tmp_path / "panel.bed.gz"
    bed.write_bytes(gzip.compress(b"chr1\t0\t10\n")[:-4])
    outdir = tmp_path / "comparison"
    result = api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b), sample=("a=NA",), bed=bed, outdir=outdir
        ),
        check=False,
    )
    assert result.exit_code == 2
    assert "Invalid comparison scope" in result.error.message
    assert not (outdir / "compare.summary.tsv").exists()


def test_compare_1295_nway_parquet_excludes_conflicting_duplicates_from_support(
    tmp_path,
):
    parquet = pytest.importorskip("pyarrow.parquet")
    build = "##reference=GRCh38\n"
    first = "10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1"
    second = "20\t.\tA\tC\t.\tPASS\t.\tGT\t0/1"
    a = _vcf(
        tmp_path / "a.vcf", [first, first, second, second[:-3] + "1/1"], metadata=build
    )
    b = _vcf(tmp_path / "b.vcf", [first[:-3] + "1/.", second], metadata=build)
    c = _vcf(tmp_path / "c.vcf", [first[:-3] + "1"], metadata=build)
    outdir = tmp_path / "comparison"
    result = api.vcf.compare(
        api.VcfCompareParams(
            callset=(*_inputs(a, b), f"c={c}"),
            table_format="parquet",
            emit_variants=True,
            outdir=outdir,
        )
    )
    rows = parquet.read_table(outdir / "compare.variants.parquet").to_pylist()
    assert [(r["support"], r["a_state"], r["b_state"]) for r in rows] == [
        (3, "carried", "partial_alt"),
        (1, "conflicting_records", "carried"),
    ]
    pairs = parquet.read_table(outdir / "compare.summary.parquet").to_pylist()
    a_c = next(
        row
        for row in pairs
        if (row["a"], row["b"], row["variant_type"]) == ("a", "c", "all")
    )
    assert (a_c["shared_alt"], a_c["ploidy_mismatch"], a_c["gt_concordance"]) == (
        1,
        1,
        None,
    )
    assert "vcf_compare_conflicting_records" in {
        warning.code for warning in result.warnings
    }


def test_compare_1295_gvcf_scopes_normalized_insertion_with_adjacent_base(tmp_path):
    seq = "A" * 80
    ref = tmp_path / "ref.fa"
    ref.write_bytes(f">chr1\n{seq}\n".encode("ascii"))
    run_command(["samtools", "faidx", ref])
    first = _vcf(tmp_path / "a.vcf", ["10\t.\tA\tAT\t.\tPASS\t.\tGT\t0/1"])
    second = _vcf(
        tmp_path / "b.g.vcf",
        [
            "1\t.\tA\t<NON_REF>\t.\tPASS\tEND=10\tGT:MIN_DP:GQ\t0/0:30:60",
            "11\t.\tA\t<NON_REF>\t.\tPASS\tEND=80\tGT:MIN_DP:GQ\t0/0:1:60",
        ],
        chrom="1",
    )
    outdir = tmp_path / "comparison"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(first, second),
            allow_unverified_build=True,
            ref=ref,
            mode="unique",
            include=("a",),
            exclude=("b",),
            reference_evidence="gvcf",
            region="1:10",
            outdir=outdir,
        )
    )
    rows = _rows(outdir / "compare.variants.tsv")
    assert [(r["pos"], r["b_state"], r["decision"]) for r in rows] == [
        ("10", "low_quality_reference", "inconclusive"),
    ]


def test_compare_1295_missing_gzi_does_not_modify_input_reference(tmp_path):
    fasta = tmp_path / "reference.fa"
    fasta.write_bytes((">chr1\n" + "A" * 80 + "\n").encode("ascii"))
    ref = tmp_path / "reference.fasta.bgzf"
    with ref.open("wb") as compressed:
        run_command(["bgzip", "-c", fasta], stdout=compressed)
    run_command(["samtools", "faidx", ref])
    gzi = Path(f"{ref}.gzi")
    gzi.unlink()
    row = ["10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1"]
    a = _vcf(tmp_path / "a.vcf", row)
    b = _vcf(tmp_path / "b.vcf", row)
    result = api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            ref=ref,
            outdir=tmp_path / "comparison",
            allow_unverified_build=True,
        ),
        check=False,
    )
    assert result.exit_code == 2
    assert ".gzi" in result.error.message
    assert not gzi.exists()


def test_compare_1295_region_keeps_same_position_evidence_for_exclusions(tmp_path):
    build = "##reference=GRCh38\n"
    a = _vcf(tmp_path / "a.vcf", ["10\t.\tAC\tA\t.\tPASS\t.\tGT\t0/1"], metadata=build)
    b = _vcf(tmp_path / "b.vcf", ["10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1"], metadata=build)
    outdir = tmp_path / "comparison"
    api.vcf.compare(
        api.VcfCompareParams(
            callset=_inputs(a, b),
            mode="unique",
            include=("a",),
            exclude=("b",),
            region="chr1:11",
            outdir=outdir,
        )
    )
    rows = _rows(outdir / "compare.variants.tsv")
    assert [(row["ref"], row["b_state"], row["decision"]) for row in rows] == [
        ("AC", "other_alt", "inconclusive"),
    ]


# PR #1581 review: the guard missed the manifest's new place in manifests/.
@pytest.mark.parametrize(
    "name", ["compare.summary.tsv", "manifests/compare.manifest.json"]
)
def test_compare_1295_output_does_not_replace_bed(tmp_path, name):
    build = "##reference=GRCh38\n"
    row = ["10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1"]
    a = _vcf(tmp_path / "a.vcf", row, metadata=build)
    b = _vcf(tmp_path / "b.vcf", row, metadata=build)
    bed = tmp_path / name
    bed.parent.mkdir(exist_ok=True)
    intervals = b"chr1\t9\t10\n"
    bed.write_bytes(intervals)
    result = api.vcf.compare(
        api.VcfCompareParams(callset=_inputs(a, b), bed=bed, outdir=tmp_path),
        check=False,
    )
    assert result.exit_code == 2
    assert "would replace an input" in result.error.message
    assert bed.read_bytes() == intervals


@pytest.mark.parametrize(
    ("ref", "is_conflict"), [("AC", False), ("NC", False), ("TC", True)]
)
def test_compare_1295_rejects_conflicting_bases_without_fasta(
    tmp_path, ref, is_conflict
):
    build = "##reference=GRCh38\n"
    a = _vcf(tmp_path / "a.vcf", ["10\t.\tA\tG\t.\tPASS\t.\tGT\t0/1"], metadata=build)
    b = _vcf(
        tmp_path / "b.vcf", [f"10\t.\t{ref}\tT\t.\tPASS\t.\tGT\t0/1"], metadata=build
    )
    outdir = tmp_path / "comparison"
    result = api.vcf.compare(
        api.VcfCompareParams(callset=_inputs(a, b), outdir=outdir), check=False
    )
    if is_conflict:
        assert result.exit_code == 2
        assert "Conflicting REF bases" in result.error.message
        assert "chr1:10" in result.error.message
        assert not (outdir / "compare.summary.json").exists()
    else:
        assert result.exit_code == 0
        assert result.metrics["alleles"] == 2
