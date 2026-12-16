"""Trio assembly validation with real bcftools."""

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.test_trio_vcfs import HEADER, _ids, _run_trio, _vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip_index_text, read_vcf_info
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    real_registry_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _real_processes(processes: Sequence[Any]) -> list[Any]:
        return [
            proc
            for proc in processes
            if isinstance(pid := getattr(proc, "pid", None), int) and pid > 0
        ]

    def _safe_registry_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_registry_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_registry_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)


def _matches_resolved_tool(
    exe: object,
    expected: Path | None,
    *,
    path_env: str | None = None,
) -> bool:
    if not isinstance(exe, str) or expected is None:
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


class _ContextCompletedProcess(_CompletedProcess):
    def __enter__(self) -> "_ContextCompletedProcess":
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                stream.close()


def _run_pysam_bcftools_query(cmd_list: list[Any]) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd_list) < 4:
        return None
    args = [str(part) for part in cmd_list[1:]]
    if len(args) == 3 and args[0] == "view" and args[1] == "-H":
        target = args[2]
        if target == "-" or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(target) as vf:
                    return (0, "".join(str(rec) for rec in vf), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    if (
        len(args) in (5, 7)
        and args[0] == "query"
        and args[1] == "--allow-undef-tags"
        and args[2] == "-f"
        and args[3] == "%POS\t%ALT\t%INFO/END\n"
    ):
        region: str | None = None
        if len(args) == 7:
            if args[4] != "-r":
                return None
            region = args[5]
            target = args[6]
        else:
            target = args[4]
        if target == "-" or not Path(target).is_file():
            return None
        if region is not None and not Path(f"{target}.tbi").is_file():
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.VariantFile(target) as vf:
                    if region is not None:
                        chrom = region.split(":", 1)[0]
                        if chrom not in vf.header.contigs:
                            return (0, "", "")
                        records = vf.fetch(region=region)
                    else:
                        records = vf
                    lines: list[str] = []
                    for rec in records:
                        cols = str(rec).rstrip("\r\n").split("\t")
                        end_val = read_vcf_info(cols).get("END", ".") or "."
                        lines.append(f"{cols[1]}\t{cols[4]}\t{end_val}\n")
                    return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)
    return None


@pytest.fixture(autouse=True)
def _fast_trio_assembly_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate_trees(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    if _pysam is None:
        return
    configured = get_tool_path("bcftools")
    if not configured or not cacheable_tool(configured):
        return
    try:
        bcftools_expected = Path(configured).resolve()
    except OSError:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = list(cmd)
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        env = kwargs.get("env")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if len(cmd_list) >= 4 and same_cwd and compatible_stdin:
            path_env = env.get("PATH") if isinstance(env, Mapping) else None
            if _matches_resolved_tool(
                cmd_list[0], bcftools_expected, path_env=path_env
            ):
                result = _run_pysam_bcftools_query(cmd_list)
                if result is not None:
                    code, stdout_text, stderr_text = result
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stdout_text += stderr_text
                        stderr_text = ""
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        kwargs.get("stdout"),
                        stdout_text,
                        text=text,
                        fallback_stream=None,
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target,
                        stderr_text,
                        text=text,
                        fallback_stream=None,
                    )
                    return _ContextCompletedProcess(
                        [str(part) for part in cmd_list],
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.mark.parametrize(
    ("child_dict", "mother_dict", "message"),
    [
        ("length=248956422", "length=249250621", "Reference build mismatch"),
        ("length=100000", "length=99999", "contig lengths differ"),
        ("length=100000", "", "Cannot verify a common reference assembly"),
        (
            "length=100000,md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "length=100000,MD5=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "contig MD5 digests differ",
        ),
        (
            "length=100000,assembly=38",
            "length=100000,assembly=37",
            "Reference build mismatch",
        ),
    ],
)
def test_1897_trio_refuses_mismatched_or_unverifiable_assemblies(
    tmp_path: Path, child_dict: str, mother_dict: str, message: str
) -> None:
    files = []
    for role, chrom, contig, gt in (
        ("proband", "chr1", child_dict, "0/1"),
        ("mother", "1", mother_dict, "0/0"),
        ("father", "chr1", child_dict, "0/0"),
    ):
        attributes = f"ID={chrom}" + (f",{contig}" if contig else "")
        text = (
            HEADER.replace("ID=chr1,length=100000", attributes)
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + f"{chrom}\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t{gt}:99\n"
        )
        files.append(fast_bgzip_index_text(tmp_path / f"{role}.vcf.gz", text))
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match=message):
        _run_trio(files, out)
    assert not (out / "trio_denovo.vcf.gz").exists()


@pytest.mark.parametrize("mixed_alias", [False, True])
def test_1897_hg19p13_distinct_mitochondrial_contigs_keep_their_names(
    tmp_path: Path, mixed_alias: bool
) -> None:
    dual_mito = "##contig=<ID=chr1,length=249250621>\n##contig=<ID=chrM,length=16571>\n"
    rcrs_only = "##contig=<ID=1,length=249250621>\n"
    files = []
    for role, genotype in (("proband", "0/1"), ("mother", "0/0"), ("father", "0/0")):
        unprefixed = mixed_alias and role == "mother"
        files.append(
            _vcf(
                tmp_path / f"{role}.vcf.gz",
                [f"100 {role} A G {genotype}:99"],
                header=rcrs_only if unprefixed else dual_mito,
                chrom="MT" if unprefixed else "chrMT",
                length=16569,
            )
        )
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz", "chrMT") == ["proband;mother;father"]


@pytest.mark.parametrize("extra_header", ["", "##contig=<ID=chr2,length=242193529>\n"])
def test_1897_plain_vcfs_with_known_build_can_omit_contig_lines(
    tmp_path: Path, extra_header: str
) -> None:
    files = []
    for role, chrom, gt in (
        ("proband", "chr1", "0/1"),
        ("mother", "1", "0/0"),
        ("father", "chr1", "0/0"),
    ):
        plain = tmp_path / f"{role}.vcf"
        plain.write_text(
            HEADER.replace("##contig=<ID=chr1,length=100000>", "##assembly=38")
            + extra_header
            + f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{role}\n"
            + f"{chrom}\t100\tcandidate\tA\tG\t50\tPASS\t.\tGT:GQ\t{gt}:99\n",
            encoding="utf-8",
        )
        files.append(str(plain))
    out = tmp_path / "out"
    _run_trio(files, out)
    assert _ids(out / "trio_denovo.vcf.gz") == ["candidate"]
