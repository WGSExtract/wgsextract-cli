"""Annotation regressions for BCF inputs (#1904)."""

from __future__ import annotations

import gzip
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_htslib, reference_for_vcf
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.commands.vcf.annotation_helpers import annotate_vcf
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_SAMPLE_VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000>\n"
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allele depths">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    "chr1\t10\t.\tA\tG,T\t.\tPASS\t.\tGT:AD\t1/2:10,2,8\n"
)
_RESOURCE_VCF = (
    "##fileformat=VCFv4.2\n"
    "##contig=<ID=chr1,length=1000>\n"
    '##INFO=<ID=MARK,Number=A,Type=String,Description="Allele annotation">\n'
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "chr1\t10\t.\tA\tG\t.\tPASS\tMARK=one\n"
    "chr1\t10\t.\tA\tT\t.\tPASS\tMARK=two\n"
)


def _resolve_tool(tool: str) -> Path | None:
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


def _run_bcf_pysam_query(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    args = [str(a) if isinstance(a, (str, os.PathLike)) else None for a in cmd[1:]]
    if any(a is None for a in args):
        return None
    str_args = [a for a in args if a is not None]

    if _matches_tool(exe, bcftools_expected, path_env):
        if (len(str_args) == 3 and str_args[0] == "view" and str_args[1] == "-h") or (
            len(str_args) == 4
            and str_args[0] == "view"
            and str_args[1] == "--no-version"
            and str_args[2] == "-h"
        ):
            target = str_args[-1]
            if target == "-" or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if (
            len(str_args) == 3
            and str_args[0] == "index"
            and str_args[1] in ("-s", "--nrecords")
        ):
            target = str_args[2]
            tbi = Path(f"{target}.tbi")
            csi = Path(f"{target}.csi")
            if (
                target == "-"
                or target.startswith("-")
                or not Path(target).is_file()
                or not tbi.is_file()
                or csi.is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if str_args[1] == "--nrecords":
                        with _pysam.TabixFile(target) as tbx:
                            total = sum(
                                sum(1 for _ in tbx.fetch(chrom))
                                for chrom in tbx.contigs
                            )
                        return (0, f"{total}\n", "")
                    with (
                        _pysam.VariantFile(target) as vf,
                        _pysam.TabixFile(target) as tbx,
                    ):
                        lines: list[str] = []
                        for chrom in tbx.contigs:
                            count = sum(1 for _ in tbx.fetch(chrom))
                            if count <= 0:
                                continue
                            contig = vf.header.contigs.get(chrom)
                            length = (
                                str(contig.length)
                                if contig is not None and contig.length is not None
                                else "."
                            )
                            lines.append(f"{chrom}\t{length}\t{count}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        if (len(str_args) == 4 and str_args[:3] == ["-f", "-p", "vcf"]) or (
            len(str_args) == 3 and str_args[:2] == ["-p", "vcf"]
        ):
            force = str_args[0] == "-f"
            target = str_args[-1]
            tbi = Path(f"{target}.tbi")
            if (
                not target
                or target.startswith("-")
                or not Path(target).is_file()
                or (not force and tbi.exists())
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=force)
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
    return None


def _install_fast_bcf_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    if _pysam is None:
        return None
    bcftools_expected = _resolve_tool("bcftools")
    tabix_expected = _resolve_tool("tabix")
    if bcftools_expected is None and tabix_expected is None:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: Any,
        name: str,
        cmd: Any,
        *,
        factory: Any = subprocess.Popen,
        **kwargs: Any,
    ) -> Any:
        if (
            factory is subprocess.Popen
            and isinstance(cmd, Sequence)
            and not isinstance(cmd, (str, bytes))
            and cmd
            and isinstance(cmd[0], str)
        ):
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            if (
                same_cwd
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_bcf_pysam_query(
                    cmd,
                    bcftools_expected=bcftools_expected,
                    tabix_expected=tabix_expected,
                    path_env=env["PATH"],
                )
                if handled is not None:
                    rc, out_text, err_text = handled
                    text_mode = bool(
                        kwargs.get("text")
                        or kwargs.get("universal_newlines")
                        or kwargs.get("encoding") is not None
                    )
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        out_text,
                        text=text_mode,
                        fallback_stream=sys.stdout,
                    )
                    err_stream, err_data = _deliver_stream(
                        kwargs.get("stderr"),
                        err_text,
                        text=text_mode,
                        fallback_stream=sys.stderr,
                    )
                    return _CompletedProcess(
                        [str(item) for item in cmd],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_bcf_input_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_bcf_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


@pytest.fixture(scope="module")
def _cached_bcf_inputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def _build(root: Path) -> None:
        sample = fast_bgzip_index_text(root / "sample.vcf.gz", _SAMPLE_VCF)
        run_command(["bcftools", "view", "-Ob", "-o", str(root / "sample.bcf"), sample])
        fast_bgzip_index_text(root / "resource.vcf.gz", _RESOURCE_VCF)
        reference_for_vcf(root / "ref.fa.gz", sample)

    tools = tuple(
        tool
        for name in ("bcftools", "bgzip", "tabix", "samtools")
        if (tool := get_tool_path(name))
    )
    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "vcf-bcf-inputs"),
        (_SAMPLE_VCF + "\0" + _RESOURCE_VCF).encode("utf-8"),
        source_files=(Path(__file__),),
        tools=tools,
        names=(
            "sample.bcf",
            "resource.vcf.gz",
            "resource.vcf.gz.tbi",
            "ref.fa.gz",
            "ref.fa.gz.fai",
            "ref.fa.gz.gzi",
        ),
        build=_build,
    )


def _format_annotated_rows(vcf_gz: str | Path) -> list[str]:
    rows: list[str] = []
    with gzip.open(vcf_gz, "rt", encoding="utf-8") as handle:
        for line in handle:
            if not line or line.startswith("#"):
                continue
            fields = line.rstrip("\r\n").split("\t")
            alt = fields[4]
            info_map = dict(
                item.split("=", 1) for item in fields[7].split(";") if "=" in item
            )
            mark = info_map.get("MARK", ".")
            fmt_keys = fields[8].split(":")
            sample_vals = dict(zip(fmt_keys, fields[9].split(":"), strict=True))
            rows.append(
                f"{alt}:{mark}:{sample_vals['GT']}:{sample_vals['AD']}:{sample_vals['WGSE_AD_TOTAL']}"
            )
    return rows


@needs_htslib
@pytest.mark.parametrize("mode", ["no-reference", "reference", "symlink-parent"])
def test_1904_bcf_annotation_preserves_alleles_and_depths(
    tmp_path: Path, mode: str, _cached_bcf_inputs: Path
) -> None:
    bcf = tmp_path / "sample.bcf"
    if mode == "symlink-parent":
        actual = tmp_path / "actual"
        nested = actual / "nested"
        nested.mkdir(parents=True)
        link = tmp_path / "link"
        try:
            link.symlink_to(nested, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                pytest.skip("Directory symlinks require Windows developer mode")
            raise
        shutil.copy2(_cached_bcf_inputs / "sample.bcf", actual / "sample.bcf")
        bcf = link / ".." / bcf.name
    else:
        shutil.copy2(_cached_bcf_inputs / "sample.bcf", bcf)

    resource_path = tmp_path / "resource.vcf.gz"
    shutil.copy2(_cached_bcf_inputs / "resource.vcf.gz", resource_path)
    shutil.copy2(
        _cached_bcf_inputs / "resource.vcf.gz.tbi",
        tmp_path / "resource.vcf.gz.tbi",
    )
    resource = str(resource_path)

    reference: str | None = None
    if mode != "no-reference":
        ref_path = tmp_path / "ref.fa.gz"
        shutil.copy2(_cached_bcf_inputs / "ref.fa.gz", ref_path)
        shutil.copy2(_cached_bcf_inputs / "ref.fa.gz.fai", tmp_path / "ref.fa.gz.fai")
        shutil.copy2(_cached_bcf_inputs / "ref.fa.gz.gzi", tmp_path / "ref.fa.gz.gzi")
        reference = str(ref_path)

    output = str(tmp_path / "annotated.vcf.gz")
    annotate_vcf(
        str(bcf), resource, "INFO/MARK", output, str(tmp_path), "Test resource",
        threads=1, reference=reference,
    )  # fmt: skip

    assert _format_annotated_rows(output) == [
        "G:one:1/0:10,2:20",
        "T:two:0/1:10,8:20",
    ]
