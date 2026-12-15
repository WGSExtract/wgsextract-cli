"""Trio gVCF reference blocks and symbolic variant spans with real bcftools."""

from __future__ import annotations

import hashlib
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
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.session_probe_cache import install_session_probe_cache
from tests.test_trio_vcfs import _ids, _run_trio, _vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import read_vcf_gt, read_vcf_rows
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

_PYSAM_LOCK = threading.Lock()

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]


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


def _run_trio_gvcf_pysam_query(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    tabix_expected: Path | None,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    args = [str(item) for item in cmd[1:]]

    if _matches_tool(exe, bcftools_expected, path_env):
        # bcftools view [-h | --no-version -h | -H] <path>
        if (len(args) == 3 and args[0] == "view" and args[1] in ("-h", "-H")) or (
            len(args) == 4
            and args[0] == "view"
            and args[1] == "--no-version"
            and args[2] == "-h"
        ):
            target = args[-1]
            if target == "-" or target.startswith("-") or not Path(target).is_file():
                return None
            header_only = args[-2] == "-h"
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        out = (
                            str(vf.header)
                            if header_only
                            else "".join(str(rec) for rec in vf)
                        )
                        return (0, out, "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # bcftools index --nrecords <path>
        if len(args) == 3 and args[0] == "index" and args[1] == "--nrecords":
            target = args[2]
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
                    with _pysam.TabixFile(target) as tbx:
                        total = sum(
                            sum(1 for _ in tbx.fetch(chrom)) for chrom in tbx.contigs
                        )
                    return (0, f"{total}\n", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        # bcftools query --allow-undef-tags -f "%POS\t%ALT\t%INFO/END\n" [-r REGION] <path>
        if (
            len(args) in (5, 7)
            and args[0] == "query"
            and args[1] == "--allow-undef-tags"
            and args[2] == "-f"
            and args[3] == "%POS\t%ALT\t%INFO/END\n"
        ):
            region: str | None = None
            if len(args) == 7:
                if args[4] != "-r" or not args[5] or args[5].startswith("-"):
                    return None
                region = args[5]
                target = args[6]
            else:
                target = args[4]
            if target == "-" or target.startswith("-") or not Path(target).is_file():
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
                            raw_info = str(rec).split("\t", 8)[7]
                            end = "."
                            for tok in raw_info.split(";"):
                                if tok.startswith("END="):
                                    end = tok[4:]
                                    break
                            alts = ",".join(rec.alts) if rec.alts else "."
                            lines.append(f"{rec.pos}\t{alts}\t{end}\n")
                        return (0, "".join(lines), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_tool(exe, tabix_expected, path_env):
        if (len(args) == 4 and args[:3] == ["-f", "-p", "vcf"]) or (
            len(args) == 3 and args[:2] == ["-p", "vcf"]
        ):
            force = args[0] == "-f"
            target = args[-1]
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

    if _matches_tool(exe, samtools_expected, path_env):
        # samtools dict <fasta>
        if len(args) == 2 and args[0] == "dict":
            target = args[1]
            if not target or target.startswith("-") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                try:
                    return (0, str(_pysam.dict(target)), "")
                except (_pysam.SamtoolsError, OSError, ValueError):
                    return None
    return None


def _install_fast_trio_gvcf_queries(monkeypatch: pytest.MonkeyPatch) -> Any | None:
    if _pysam is None:
        return None
    bcftools_expected = _resolve_tool("bcftools")
    tabix_expected = _resolve_tool("tabix")
    samtools_expected = _resolve_tool("samtools")
    if (
        bcftools_expected is None
        and tabix_expected is None
        and samtools_expected is None
    ):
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
                handled = _run_trio_gvcf_pysam_query(
                    cmd,
                    bcftools_expected=bcftools_expected,
                    tabix_expected=tabix_expected,
                    samtools_expected=samtools_expected,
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
def _fast_trio_gvcf_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_trio_gvcf_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


@pytest.mark.parametrize(
    "reference", ["matching", "matching_no_alt", "wrong_length", "wrong_md5"]
)
def test_1899_gvcf_parent_block_covers_child_site_even_without_alt_declaration(
    tmp_path: Path, reference: str
) -> None:
    """With a reference, gVCFs merge with --gvcf: the mother's block (100-1000)
    gives her 0/0 at the child's site 500 rather than a missing genotype."""
    ref_sequence = "T" * (1300 if reference == "wrong_length" else 1200)
    if reference == "wrong_md5":
        ref_sequence = "C" + ref_sequence[1:]
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": ref_sequence})
    child = _vcf(
        tmp_path / "child.vcf.gz",
        ["500 dn T A 0/1:50"],
        length=1200,
        md5=hashlib.md5(b"T" * 1200, usedforsecurity=False).hexdigest(),
    )
    alt, block = (
        (".", "")
        if reference == "matching_no_alt"
        else ("<*>", '##ALT=<Description="Any other allele",ID=*>\n')
    )
    mother = _vcf(
        tmp_path / "mother.vcf.gz",
        [f"100 . T {alt} 0/0:40|END=1000"],
        header=block,
        chrom="1",
        length=1200,
    )
    father = _vcf(
        tmp_path / "father.vcf.gz",
        ["500 . T . 0/0:50", "900 inh T A 0/1:50"],
        length=1200,
    )
    out = tmp_path / "out"
    regional_args = ("--ref", str(ref), "--region", "chr1:500-500")
    if reference.startswith("wrong_"):
        detail = "lengths" if reference == "wrong_length" else "MD5 digests"
        with pytest.raises(
            WGSExtractError, match=f"gVCF reference.*contig {detail} differ"
        ):
            _run_trio((child, mother, father), out, *regional_args)
        assert not (out / "trio_denovo.vcf.gz").exists()
        return
    _run_trio((child, mother, father), out, *regional_args)

    assert _ids(out / "trio_denovo.vcf.gz") == ["dn"]
    rows = read_vcf_rows(out / "trio_denovo.vcf.gz")
    genotypes = [
        read_vcf_gt(row, sample_index)
        for row in rows
        for sample_index in range(len(row) - 9)
    ]
    assert genotypes[:2] == ["0/1", "0/0"]


@pytest.mark.parametrize("region_args", [(), ("--region", "1:500-500")])
def test_1899_trio_refuses_to_drop_symbolic_deletion_span_during_gvcf_merge(
    tmp_path: Path,
    region_args: tuple[str, ...],
) -> None:
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "T" * 1200})
    files = (
        _vcf(tmp_path / "child.vcf.gz", ["500 dn T A 0/1:50"], length=1200),
        _vcf(tmp_path / "mother.vcf.gz", ["100 . T . 0/0:40|END=1000"], length=1200),
        _vcf(
            tmp_path / "father.vcf.gz", ["200 del T <DEL> 0/1:50|END=900"], length=1200
        ),
    )
    out = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="discard their INFO/END"):
        _run_trio(files, out, "--ref", str(ref), *region_args)
    assert not list(out.glob("trio_*.vcf.gz"))
