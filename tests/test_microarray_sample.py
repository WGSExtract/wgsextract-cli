from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_htslib
from tests.prepared_data import cacheable_tool
from tests.test_microarray_simulation import LENGTH, _library, _rows
from tests.test_microarray_simulation import (
    _synthetic_templates_only as _synthetic_templates_only,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_bytes,
    fast_bgzip_index_text,
    fast_run_wgsextract,
)
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import CommandResult, collecting

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

_PYSAM_LOCK = threading.Lock()


def _pre_resolved_tool(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_pre_resolved(exe: str, expected: Path | None, *, has_env: bool) -> bool:
    if expected is None:
        return False
    is_abs = os.path.isabs(exe)
    if has_env and not is_abs:
        return False
    if not is_abs and (os.sep in exe or (bool(os.altsep) and os.altsep in exe)):
        return False
    candidate = exe if is_abs else shutil.which(exe)
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _run_pysam_htslib(
    cmd: list[str],
    *,
    bcftools_path: Path | None,
    tabix_path: Path | None,
    bgzip_path: Path | None,
    has_env: bool,
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args == ["--version"]:
        return None

    if _matches_pre_resolved(cmd[0], bcftools_path, has_env=has_env):
        if (len(args) == 3 and args[0] == "view" and args[1] == "-h") or (
            len(args) == 4
            and args[0] == "view"
            and set(args[1:3]) == {"--no-version", "-h"}
        ):
            target = args[-1]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        return (0, str(vf.header), "")
                except (OSError, ValueError, NotImplementedError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if len(args) == 3 and args[0] == "query" and args[1] == "-l":
            target = args[2]
            if target == "-" or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.VariantFile(target) as vf:
                        samples = list(vf.header.samples)
                    return (0, "\n".join(samples) + "\n" if samples else "", "")
                except (OSError, ValueError, NotImplementedError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if len(args) == 3 and args[0] == "index" and args[1] in ("-s", "--nrecords"):
            target = args[2]
            if (
                target == "-"
                or not Path(target).is_file()
                or not Path(f"{target}.tbi").is_file()
                or Path(f"{target}.csi").is_file()
            ):
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    if args[1] == "--nrecords":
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

    if _matches_pre_resolved(cmd[0], tabix_path, has_env=has_env):
        if len(args) == 2 and args[0] == "-l":
            target = args[1]
            if not Path(target).is_file() or not Path(f"{target}.tbi").is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.TabixFile(target) as tbx:
                        contigs = list(tbx.contigs)
                    return (0, "\n".join(contigs) + "\n" if contigs else "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if args in (["-f", "-p", "vcf", args[-1]], ["-p", "vcf", args[-1]]):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(target, preset="vcf", force=args[0] == "-f")
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

        if (len(args) == 8 and args[:7] == ["-f", "-s", "1", "-b", "2", "-e", "2"]) or (
            len(args) == 5 and args[:4] == ["-f", "-s1", "-b2", "-e2"]
        ):
            target = args[-1]
            if not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    _pysam.tabix_index(
                        target, seq_col=0, start_col=1, end_col=1, force=True
                    )
                    return (0, "", "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
        return None

    if _matches_pre_resolved(cmd[0], bgzip_path, has_env=has_env):
        if (
            len(args) == 4 and args[0] == "-@" and args[1].isdigit() and args[2] == "-f"
        ) or (len(args) == 2 and args[0] == "-f"):
            target = Path(args[-1])
            if args[-1] == "-" or not target.is_file():
                return None
            raw = target.read_bytes()
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.BGZFile(f"{target}.gz", "wb") as sink:
                        sink.write(raw)
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)
            target.unlink()
            return (0, "", "")

    return None


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    prev_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            prev_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate)

    if _pysam is None:
        return
    bcftools_path = _pre_resolved_tool("bcftools")
    tabix_path = _pre_resolved_tool("tabix")
    bgzip_path = _pre_resolved_tool("bgzip")
    if bcftools_path is None and tabix_path is None and bgzip_path is None:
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
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        has_env = kwargs.get("env") is not None
        if (
            same_cwd
            and stdin in (None, subprocess.DEVNULL)
            and cmd_list
            and not (has_env and not os.path.isabs(cmd_list[0]))
        ):
            result = _run_pysam_htslib(
                cmd_list,
                bcftools_path=bcftools_path,
                tabix_path=tabix_path,
                bgzip_path=bgzip_path,
                has_env=has_env,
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
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def _shared_reference_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "microarray-sample-ref")
    root = cache_dir / "hg19-v1"
    complete = root / "complete"
    fasta = root / "reference" / "genomes" / "hg19.fa"
    if complete.is_file() and fasta.is_file():
        return root / "reference"
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(root) + ".lock"):
        if complete.is_file() and fasta.is_file():
            return root / "reference"
        staging = cache_dir / f"hg19-v1.{os.getpid()}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        try:
            _library(staging / "reference")
            (staging / "complete").touch()
            if root.exists():
                shutil.rmtree(root)
            staging.rename(root)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return root / "reference"


@pytest.fixture
def _reference_fasta(tmp_path: Path, _shared_reference_template: Path) -> str:
    dest = tmp_path / "reference"
    shutil.copytree(_shared_reference_template, dest)
    return str(dest / "genomes" / "hg19.fa")


def _run_microarray(vcf: str, fasta: str, outdir: Path, *extra: str) -> None:
    fast_run_wgsextract(
        "microarray",
        "make",
        *("--input", vcf, "--ref", fasta, "--outdir", str(outdir)),
        *("--formats", "23andme_v3,ftdna_v2", "--threads", "2"),
        *extra,
    )


@pytest.mark.parametrize(
    "layout",
    [
        "plain",
        "bgzf",
        "indexed-bgzf",
        "indexed-alias-bgzf",
        "gzip",
        "unsorted",
        "unsorted-bgzf",
        "partial",
        "off-target",
        "region",
        "gvcf",
    ],
)
def test_issue_1341_selects_sample_with_undeclared_contigs(
    tmp_path, caplog, _reference_fasta, layout
):
    fasta = _reference_fasta
    records = [
        "1 1000 . A C 50 PASS . GT:DP:GQ 0/0:30:60 0/1:30:60",
        "1 2000 . A C 50 PASS . GT:DP:GQ 0/1:30:60 1/1:30:60",
        "X 1000 . A G 50 PASS . GT:DP:GQ 0/0:30:60 0/1:30:60",
    ]
    if layout.startswith("unsorted"):
        records.reverse()
        records.insert(-1, "1 1000 . A G 50 PASS . GT:DP:GQ 0/0:30:60 1/1:30:60")
    if layout == "off-target":
        records.insert(0, "1 1000 . A G 50 PASS . GT:DP:GQ 0/0:30:60 1/1:30:60")
        records.append("1 999 . A G 50 PASS . GT:DP:GQ 0/0:30:60 1/1:30:60")
    extra_headers = ""
    if layout == "gvcf":
        extra_headers = (
            '##INFO=<ID=END,Number=1,Type=Integer,Description="End position">\n'
            '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
        )
        records.insert(
            2,
            "1 2500 . A <NON_REF> . PASS END=3500 GT:GQ:MIN_DP 0/0:60:2 0/0:60:30",
        )
    kits = []
    for kind, declared in [
        ("complete", ("1", "X")),
        ("incomplete", ("X", "chr1") if layout == "partial" else ()),
    ]:
        if layout == "indexed-alias-bgzf":
            declared += ("chr1", "chrX")
        vcf_text = (
            "##fileformat=VCFv4.2\n"
            + "".join(f"##contig=<ID={c},length={LENGTH}>\n" for c in declared)
            + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            + '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
            + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
            + extra_headers
            + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tOTHER\tPICK\n"
            + "".join(r.replace(" ", "\t") + "\n" for r in records)
        )
        vcf = tmp_path / f"{kind}.vcf"
        if "bgzf" in layout:
            compressed = vcf.with_suffix(".vcf.gz")
            if layout.startswith("indexed"):
                fast_bgzip_index_text(compressed, vcf_text)
            else:
                fast_bgzip_bytes(compressed, vcf_text.encode("utf-8"))
            vcf = compressed
        elif layout == "gzip":
            compressed = vcf.with_suffix(".vcf.gz")
            compressed.write_bytes(gzip.compress(vcf_text.encode("utf-8")))
            vcf = compressed
        else:
            vcf.write_text(vcf_text, encoding="utf-8")
        outdir = tmp_path / kind
        region = ("--region", "1") if layout == "region" else ()
        caplog.clear()
        with caplog.at_level(logging.INFO):
            _run_microarray(str(vcf), fasta, outdir, "--sample", "PICK", *region)
        # Sorted BGZF can get the contig names from its index instead of scanning.
        assert ("missing VCF contig declarations" in caplog.text) == (
            kind == "incomplete" and not layout.startswith("indexed")
        )
        kits.append(_rows(outdir / f"{kind}_PICK_CombinedKit.txt"))
    assert kits[0] == kits[1]
    assert kits[1]["rsHet"][-1] == "AC"
    assert kits[1]["rsAlt"][-1] == "CC"
    if layout == "region":
        assert "rsX" not in kits[1]
    else:
        assert kits[1]["rsX"][-1] == "AG"
    if layout == "gvcf":
        assert kits[1]["rsRef"][-1] == "AA"


def test_issue_1341_stale_no_call_sample_kit_is_regenerated(tmp_path, _reference_fasta):
    fasta = _reference_fasta
    vcf = tmp_path / "cohort.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=1,length=5000>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tOTHER\tPICK\n"
        "1\t1000\t.\tA\tC\t50\tPASS\t.\tGT:DP:GQ\t0/0:30:60\t0/1:30:60\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"

    def run():
        with collecting(CommandResult(command="microarray")):
            _run_microarray(str(vcf), fasta, outdir, "--sample", "PICK")

    run()
    kit = outdir / "cohort_PICK_CombinedKit.txt"
    assert _rows(kit)["rsHet"][-1] == "AC"
    stamp = kit.stat()
    kit.write_text(
        kit.read_text(encoding="utf-8").replace(
            "rsHet\t1\t1000\tAC", "rsHet\t1\t1000\t--"
        ),
        encoding="utf-8",
    )
    # Match the saved output identity: the reuse policy is the only stale input.
    os.utime(kit, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert _rows(kit)["rsHet"][-1] == "--"
    assert (outdir / f"{kit.name}.inputs.json").is_file()
    for receipt in outdir.glob("*.inputs.json"):
        data = json.loads(receipt.read_text(encoding="utf-8"))
        data["inputs"].pop("vcf_sample_preparation_policy", None)
        receipt.write_text(json.dumps(data), encoding="utf-8")
    run()
    assert _rows(kit)["rsHet"][-1] == "AC"
