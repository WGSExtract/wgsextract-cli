"""Preflight and execution parity tests for ``reads/extract`` (YFull preset)."""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import T2T_CONTIGS, needs_tools, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool
from tests.server_contract_validation import validate
from tests.server_preflight_client import _serve
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.commands._readiness_tools import command_tools
from wgsextract_cli.commands.reads import _yfull as _extract_yfull
from wgsextract_cli.core import (
    dependencies,
    process_registry,
    read_scope,
    yfull_realign,
)
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.ref_library.assets import reference_dict_path
from wgsextract_cli.core.utils import UsageError, run_command

_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL: Any = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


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


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw_cwd = os.fspath(cwd)
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return False
    candidate = Path(raw_cwd)
    try:
        return candidate.is_dir() and candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_HG38_HEADER = [
    "@HD\tVN:1.6\tSO:coordinate",
    "@SQ\tSN:chr1\tLN:248956422",
    "@SQ\tSN:chrY\tLN:57227415",
    "@SQ\tSN:chrM\tLN:16569",
]
_T2T_HEADER = ["@HD\tVN:1.6\tSO:coordinate"] + [
    f"@SQ\tSN:{name}\tLN:{length}" for name, length in T2T_CONTIGS.items()
]
_T2T_STANDIN_FASTA = (
    b">chr1\n"
    + b"A" * 200
    + b"\n>chrY\n"
    + b"C" * 200
    + b"\n>chrM\n"
    + b"G" * 200
    + b"\n"
)


def _resolve_tool(tool: str) -> Path | None:
    configured = dependencies.get_tool_path(tool)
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


def _run_yfull_preflight_samtools_query(
    cmd: Sequence[Any],
    *,
    pysam_mod: Any,
    samtools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    if pysam_mod is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if any(not isinstance(item, (str, os.PathLike)) for item in cmd[1:]):
        return None
    if not _matches_tool(exe, samtools_expected, path_env):
        return None
    args = [str(item) for item in cmd[1:]]
    sub = args[0]

    # samtools view -H <bam>
    if sub == "view" and len(args) == 3 and args[1] == "-H":
        target = args[2]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(target, "rb") as af:
                    return (0, str(af.header), "")
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools quickcheck -u -- <bam>
    if sub == "quickcheck" and len(args) == 4 and args[1:3] == ["-u", "--"]:
        target = args[3]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.quickcheck("-u", target)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    # samtools head -h 0 -n 1 -- <bam>
    if sub == "head" and len(args) == 7 and args[1:6] == ["-h", "0", "-n", "1", "--"]:
        target = args[6]
        if (
            not target
            or target.startswith("-")
            or not target.lower().endswith(".bam")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = pysam_mod.set_verbosity(0)
            try:
                with pysam_mod.AlignmentFile(target, "rb") as af:
                    first = next(iter(af), None)
                    return (
                        0,
                        f"{first.to_string()}\n" if first is not None else "",
                        "",
                    )
            except (OSError, ValueError):
                return None
            finally:
                pysam_mod.set_verbosity(prev)

    # samtools faidx <fasta>
    if sub == "faidx" and len(args) == 2:
        target = args[1]
        if not target or target.startswith("-") or not Path(target).is_file():
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.faidx(target)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    # samtools dict <fasta> -o <out>
    if sub == "dict" and len(args) == 4 and args[2] == "-o":
        target, dest = args[1], args[3]
        if (
            not target
            or target.startswith("-")
            or not dest
            or dest.startswith("-")
            or not Path(target).is_file()
        ):
            return None
        with _PYSAM_LOCK:
            try:
                pysam_mod.dict(target, "-o", dest)
                return (0, "", "")
            except (pysam_mod.SamtoolsError, OSError, ValueError):
                return None

    return None


def _install_fast_yfull_preflight_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> Any | None:
    pysam_mod = _load_pysam()
    if pysam_mod is None:
        return None
    samtools_expected = _resolve_tool("samtools")
    if samtools_expected is None:
        return None
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: Any,
        key: str,
        command: Any,
        *,
        new_group: bool = True,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            factory in (None, subprocess.Popen)
            and isinstance(command, Sequence)
            and not isinstance(command, (str, bytes))
            and command
            and isinstance(command[0], str)
        ):
            stdin = kwargs.get("stdin")
            env = kwargs.get("env")
            if (
                _same_cwd(kwargs.get("cwd"))
                and stdin in (None, subprocess.DEVNULL)
                and isinstance(env, Mapping)
                and isinstance(env.get("PATH"), str)
            ):
                handled = _run_yfull_preflight_samtools_query(
                    command,
                    pysam_mod=pysam_mod,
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
                        [str(item) for item in command],
                        rc,
                        stdout=out_stream,
                        stderr=err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
        return prev_spawn(
            self, key, command, new_group=new_group, factory=factory, **kwargs
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _fast_yfull_preflight_tools(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    hook = _install_fast_yfull_preflight_queries(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(hook,) if hook is not None else (),
    )


def _cached_t2t_genomes(
    tmp_path_factory: pytest.TempPathFactory,
    fasta_bytes: bytes,
    cache_name: str,
) -> Path | None:
    tool_stamps: list[str] = []
    for name in ("bgzip", "samtools"):
        resolved = _resolve_tool(name)
        if resolved is None:
            return None
        tool_stamps.append(f"{name}={resolved}:{file_stamp(resolved)}")
    key_material = "\n".join(
        [hashlib.sha256(fasta_bytes).hexdigest(), *tool_stamps]
    ).encode("utf-8")
    digest = hashlib.sha256(key_material).hexdigest()[:16]
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_root = shared_basetemp_cache(tmp_path_factory, cache_name)
    entry = cache_root / digest
    ready = entry / ".ready"
    genomes = entry / "genomes"
    if ready.is_file() and genomes.is_dir():
        return genomes
    cache_root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if ready.is_file() and genomes.is_dir():
            return genomes
        if entry.exists():
            shutil.rmtree(entry)
        genomes.mkdir(parents=True)
        try:
            plain = entry / "chm13v2.0.fa"
            plain.write_bytes(fasta_bytes)
            t2t_gz = genomes / "chm13v2.0.fa.gz"
            with t2t_gz.open("wb") as out_fh:
                run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
            run_command(["samtools", "faidx", str(t2t_gz)])
            run_command(
                ["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)]
            )
            plain.unlink()
            ready.touch()
        except BaseException:
            with suppress(FileNotFoundError):
                shutil.rmtree(entry)
            raise
    return genomes


def _install_t2t_library(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory | None = None,
) -> Path:
    """Install a valid BGZF-compressed, indexed T2T CHM13 v2.0 stand-in."""
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    cached = (
        _cached_t2t_genomes(tmp_path_factory, _T2T_STANDIN_FASTA, "yfull-preflight-t2t")
        if tmp_path_factory is not None
        else None
    )
    if cached is not None:
        shutil.copytree(cached, genomes, copy_function=shutil.copy2)
    else:
        genomes.mkdir(parents=True, exist_ok=True)
        plain = tmp_path / "chm13v2.0.fa"
        plain.write_bytes(_T2T_STANDIN_FASTA)
        t2t_gz = genomes / "chm13v2.0.fa.gz"
        with t2t_gz.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
        run_command(["samtools", "faidx", str(t2t_gz)])
        run_command(
            ["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)]
        )
    monkeypatch.setattr(
        yfull_realign,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )
    return ref_lib


def _tool_hider(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """Return a mutable set of tool names reported missing by ``get_tool_path``."""
    missing: set[str] = set()
    original = dependencies.get_tool_path

    def fake_get_tool_path(name: str, *, fresh: bool = False) -> str | None:
        return None if name in missing else original(name, fresh=fresh)

    monkeypatch.setattr(dependencies, "get_tool_path", fake_get_tool_path)
    return missing


def _cram_from_bam(bam: str, fasta: Path, cram: Path) -> Path:
    run_command(["samtools", "view", "-C", "-T", str(fasta), "-o", str(cram), bam])
    run_command(["samtools", "index", str(cram)])
    return cram


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
@pytest.mark.parametrize("route", ["/estimate", "/estimate?check_dependencies=1"])
@pytest.mark.parametrize("as_cram", [False, True])
def test_2188_yfull_t2t_ont_blocks_when_minimap2_missing(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    as_cram: bool,
) -> None:
    """Non-T2T ONT BAM/CRAM blocks Start when minimap2 is missing, even with T2T installed."""
    _install_t2t_library(tmp_path, monkeypatch, tmp_path_factory)
    source_fasta = write_fasta(
        tmp_path / "src.fa",
        {"chr1": "A" * 500, "chrY": "C" * 500, "chrM": "G" * 500},
    )
    run_command(["samtools", "faidx", str(source_fasta)])
    run_command(
        ["samtools", "dict", str(source_fasta), "-o", reference_dict_path(source_fasta)]
    )
    ont_bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:500",
            "@SQ\tSN:chrY\tLN:500",
            "@SQ\tSN:chrM\tLN:500",
            "@RG\tID:ont1\tSM:s1\tPL:ONT",
            f"ont_read_1\t0\tchrY\t10\t60\t100M\t*\t0\t0\t{'C' * 100}\t{'I' * 100}\tRG:Z:ont1",
        ],
        tmp_path / "ont.bam",
    )
    alignment = (
        str(_cram_from_bam(ont_bam, source_fasta, tmp_path / "ont.cram"))
        if as_cram
        else ont_bam
    )

    # command_tools() includes minimap2 for non-T2T ONT --t2t.
    assert "minimap2" in command_tools(
        Namespace(
            _command="reads extract",
            region="ymt",
            input=Path(alignment),
            ref=source_fasta if as_cram else None,
            t2t=True,
        )
    )

    hidden = _tool_hider(monkeypatch)
    hidden.add("minimap2")
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        params: dict[str, object] = {
            "region": "ymt",
            "input": alignment,
            "outdir": str(tmp_path),
            "t2t": True,
        }
        if as_cram:
            params["ref"] = str(source_fasta)
        status, blocked = client.request(
            "POST", route, {"op": "reads/extract", "params": params}
        )
        assert status == 200 and not blocked["ready"], blocked
        validate(blocked, "Estimate")
        missing = [d for d in blocked["diagnostics"] if d["code"] == "tool_missing"]
        assert len(missing) == 1
        assert missing[0]["severity"] == "error"
        assert missing[0]["tool"] == "minimap2"
        assert client.request("GET", "/jobs")[1]["jobs"] == []

        # With minimap2 present (even if bwa is missing), ONT T2T preflight is ready.
        hidden.clear()
        hidden.add("bwa")
        status, ready = client.request(
            "POST", route, {"op": "reads/extract", "params": params}
        )
        assert status == 200 and ready["ready"], ready


@needs_tools("samtools", "bgzip", "bwa", "minimap2")
def test_2188_yfull_t2t_mapper_selection_across_read_types(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """YFull T2T preflight checks bwa for short/paired/Ultima reads and minimap2 for ONT/SE PacBio."""
    _install_t2t_library(tmp_path, monkeypatch, tmp_path_factory)

    # 1. Short paired-end BAM -> needs bwa (not minimap2).
    short_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:rg1\tSM:s1\tPL:ILLUMINA",
            f"p1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
            f"p1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:rg1",
        ],
        tmp_path / "short.bam",
    )
    # 2. ONT BAM without @RG PL, identified by ONT UUID read name -> needs minimap2.
    ont_qname_bam = sam_to_bam(
        _HG38_HEADER
        + [
            f"01234567-89ab-cdef-0123-456789abcdef\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}",
        ],
        tmp_path / "ont_qname.bam",
    )
    # 3. Single-end PacBio BAM -> needs minimap2.
    pb_se_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb1\tSM:s1\tPL:PACBIO",
            f"m64001_1/1/ccs\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb1",
        ],
        tmp_path / "pb_se.bam",
    )
    # 4. Paired PacBio-labelled BAM -> realign falls back to short-read bwa.
    pb_pe_bam = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:pb2\tSM:s1\tPL:PACBIO",
            f"pe1\t99\tchrY\t10\t60\t50M\t=\t100\t140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
            f"pe1\t147\tchrY\t100\t60\t50M\t=\t10\t-140\t{'A' * 50}\t{'I' * 50}\tRG:Z:pb2",
        ],
        tmp_path / "pb_pe.bam",
    )

    hidden = _tool_hider(monkeypatch)
    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for bam, required_mapper, other_mapper in (
            (short_bam, "bwa", "minimap2"),
            (ont_qname_bam, "minimap2", "bwa"),
            (pb_se_bam, "minimap2", "bwa"),
            (pb_pe_bam, "bwa", "minimap2"),
        ):
            body = {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            }
            hidden.clear()
            hidden.add(required_mapper)
            if required_mapper == "minimap2":
                hidden.add("pbmm2")
            status, blocked = client.request(
                "POST", "/estimate?check_dependencies=1", body
            )
            assert status == 200 and not blocked["ready"], (bam, blocked)
            assert any(
                d["code"] == "tool_missing" and d.get("tool") == required_mapper
                for d in blocked["diagnostics"]
            ), (bam, blocked)

            hidden.clear()
            hidden.add(other_mapper)
            status, ready = client.request(
                "POST", "/estimate?check_dependencies=1", body
            )
            assert status == 200 and ready["ready"], (bam, ready)


@needs_tools("samtools")
def test_2188_yfull_non_realign_paths_do_not_require_t2t_or_mappers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Already-T2T (t2t=True) and non-T2T (t2t=False) only need samtools, not T2T FASTA or mappers."""
    empty_lib = tmp_path / "empty_refs"
    (empty_lib / "genomes").mkdir(parents=True)
    monkeypatch.setattr(
        yfull_realign,
        "resolve_reference_library",
        lambda _ref=None: str(empty_lib),
    )
    hidden = _tool_hider(monkeypatch)
    hidden.update({"bwa", "minimap2"})

    t2t_bam = sam_to_bam(_T2T_HEADER, tmp_path / "already_t2t.bam")
    hg38_bam = sam_to_bam(_HG38_HEADER, tmp_path / "hg38.bam")

    assert command_tools(
        Namespace(_command="reads extract", region="ymt", input=Path(t2t_bam), t2t=True)
    ) == ["samtools"]
    assert command_tools(
        Namespace(
            _command="reads extract", region="ymt", input=Path(hg38_bam), t2t=False
        )
    ) == ["samtools"]

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for bam, use_t2t in ((t2t_bam, True), (hg38_bam, False)):
            status, report = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "reads/extract",
                    "params": {
                        "region": "ymt",
                        "input": bam,
                        "outdir": str(tmp_path),
                        "t2t": use_t2t,
                    },
                },
            )
            assert status == 200 and report["ready"], (bam, use_t2t, report)


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_preflight_blocks_index_sort_contigs_and_read_mismatches(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unindexed, unsorted, mixed-platform, unpaired-short, ARM64-Ultima, and no-Y inputs block Start."""
    _install_t2t_library(tmp_path, monkeypatch, tmp_path_factory)

    # Unindexed BAM (missing .bai).
    unindexed = Path(sam_to_bam(_HG38_HEADER, tmp_path / "unindexed.bam"))
    Path(f"{unindexed}.bai").unlink()

    # Unsorted BAM.
    unsorted_sam = tmp_path / "unsorted.sam"
    unsorted_sam.write_text(
        "@HD\tVN:1.6\tSO:unsorted\n@SQ\tSN:chr1\tLN:248956422\n"
        "@SQ\tSN:chrY\tLN:57227415\n@SQ\tSN:chrM\tLN:16569\n",
        encoding="utf-8",
    )
    unsorted = tmp_path / "unsorted.bam"
    run_command(["samtools", "view", "-b", "-o", str(unsorted), str(unsorted_sam)])

    # Mixed platforms (@RG PL:ONT + @RG PL:ILLUMINA).
    mixed = sam_to_bam(
        _HG38_HEADER + ["@RG\tID:r1\tSM:s1\tPL:ONT", "@RG\tID:r2\tSM:s1\tPL:ILLUMINA"],
        tmp_path / "mixed.bam",
    )

    # Single-end short reads (flag 0, no ONT/PacBio/Ultima platform).
    unpaired = sam_to_bam(
        _HG38_HEADER + [f"se_1\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}"],
        tmp_path / "unpaired.bam",
    )

    # Single-end Ultima reads (flag 0, @RG PL:ULTIMA).
    ultima = sam_to_bam(
        _HG38_HEADER
        + [
            "@RG\tID:u1\tSM:s1\tPL:ULTIMA",
            f"ug_1\t0\tchrY\t10\t60\t50M\t*\t0\t0\t{'A' * 50}\t{'I' * 50}\tRG:Z:u1",
        ],
        tmp_path / "ultima.bam",
    )

    # Non-T2T BAM with no Y chromosome contig in @SQ.
    no_y_hg38 = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248956422",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "no_y_hg38.bam",
    )
    # Already-T2T BAM with no Y chromosome contig in @SQ (primary scope works on chrM).
    no_y_t2t = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:248387328",
            "@SQ\tSN:chrM\tLN:16569",
        ],
        tmp_path / "no_y_t2t.bam",
    )

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        for params, expected_code in (
            ({"input": str(unindexed), "t2t": True}, "index_missing"),
            ({"input": str(unindexed), "t2t": False}, "index_missing"),
            (
                {"input": str(unsorted), "t2t": True},
                "alignment_not_coordinate_sorted",
            ),
            ({"input": str(mixed), "t2t": True}, "mixed_platforms"),
            ({"input": str(unpaired), "t2t": True}, "unpaired_short_reads"),
            ({"input": str(no_y_hg38), "t2t": True}, "missing_y_contig"),
            (
                {"input": str(no_y_hg38), "t2t": False, "y_scope": "associated"},
                "missing_y_contig",
            ),
        ):
            status, report = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "reads/extract",
                    "params": {"region": "ymt", "outdir": str(tmp_path), **params},
                },
            )
            assert status == 200 and not report["ready"], (expected_code, report)
            validate(report, "Estimate")
            assert any(
                d["code"] == expected_code and d["severity"] == "error"
                for d in report["diagnostics"]
            ), (expected_code, report)

        # Primary-scope extraction without chrY stays ready (already-T2T or t2t=False).
        for params in (
            {"input": str(no_y_t2t), "t2t": True},
            {"input": str(no_y_hg38), "t2t": False, "y_scope": "primary"},
        ):
            status, ok = client.request(
                "POST",
                "/estimate?check_dependencies=1",
                {
                    "op": "reads/extract",
                    "params": {"region": "ymt", "outdir": str(tmp_path), **params},
                },
            )
            assert status == 200 and ok["ready"], (params, ok)

        # Single-end Ultima is NOT blocked as unpaired short reads; ARM64 GATK block is honored.
        monkeypatch.setattr(
            "wgsextract_cli.server.preflight_yfull.tool_unsupported_reason",
            lambda _tool: None,
        )
        status, ultima_ok = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": ultima,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and ultima_ok["ready"], ultima_ok

        monkeypatch.setattr(
            "wgsextract_cli.server.preflight_yfull.tool_unsupported_reason",
            lambda tool: "GATK unsupported on Linux ARM64" if tool == "gatk" else None,
        )
        status, ultima_arm64 = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": ultima,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not ultima_arm64["ready"], ultima_arm64
        assert any(
            d["code"] == "platform_unsupported" for d in ultima_arm64["diagnostics"]
        )


@needs_tools("samtools", "bgzip", "bwa")
def test_2188_yfull_preflight_ref_mismatches_for_bam_and_cram(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clashing BAM --ref and unindexed CRAM --ref with Y-associated contigs block Start."""
    _install_t2t_library(tmp_path, monkeypatch, tmp_path_factory)

    # BAM with explicit indexed FASTA whose chr1 length clashes -> reference_mismatch.
    hg38_bam = sam_to_bam(_HG38_HEADER, tmp_path / "hg38.bam")
    wrong_fasta = write_fasta(tmp_path / "wrong.fa", {"chr1": "A" * 500})
    run_command(["samtools", "faidx", str(wrong_fasta)])

    # GRCh38 CRAM with chrY_KI270740v1_random and unindexed explicit source FASTA.
    ki_header = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:248956422",
        "@SQ\tSN:chrY\tLN:57227415",
        "@SQ\tSN:chrM\tLN:16569",
        "@SQ\tSN:chrY_KI270740v1_random\tLN:37240\tM5:69e42252aead509bf56f1ea6fda91405",
    ]
    ki_bam = sam_to_bam(ki_header, tmp_path / "ki.bam")
    src_fa = write_fasta(
        tmp_path / "ki_src.fa",
        {"chr1": "A" * 100, "chrY": "C" * 100, "chrM": "G" * 100},
    )
    run_command(["samtools", "faidx", str(src_fa)])
    ki_cram = _cram_from_bam(ki_bam, src_fa, tmp_path / "ki.cram")
    Path(f"{src_fa}.fai").unlink()

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, bam_clash = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": hg38_bam,
                    "ref": str(wrong_fasta),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not bam_clash["ready"], bam_clash
        assert any(
            d["code"] == "reference_mismatch" and d["severity"] == "error"
            for d in bam_clash["diagnostics"]
        )

        status, cram_unindexed_ref = client.request(
            "POST",
            "/estimate",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": str(ki_cram),
                    "ref": str(src_fa),
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and not cram_unindexed_ref["ready"], cram_unindexed_ref
        assert any(
            d["code"] == "reference_metadata_unavailable" and d["severity"] == "error"
            for d in cram_unindexed_ref["diagnostics"]
        )


@needs_tools("samtools", "bgzip", "bwa")
@pytest.mark.usefixtures("reference_memory_capacity")
def test_2188_yfull_t2t_female_sample_ready_in_preflight_and_extracts_mtdna(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Female samples (0 chrY reads, paired chrM reads) pass preflight and extract mtDNA on T2T."""
    rng = random.Random(19)
    seqs = {
        c: "".join(rng.choice("ACGT") for _ in range(3000))
        for c in ("chr1", "chrY", "chrM")
    }
    fasta_bytes = "".join(f">{c}\n{seq}\n" for c, seq in seqs.items()).encode("utf-8")
    ref_lib = tmp_path / "refs"
    genomes = ref_lib / "genomes"
    cached = _cached_t2t_genomes(
        tmp_path_factory, fasta_bytes, "yfull-preflight-female-t2t"
    )
    if cached is not None:
        shutil.copytree(cached, genomes, copy_function=shutil.copy2)
    else:
        genomes.mkdir(parents=True)
        plain = write_fasta(tmp_path / "chm13v2.0.fa", seqs)
        t2t_gz = genomes / "chm13v2.0.fa.gz"
        with t2t_gz.open("wb") as out_fh:
            run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
        run_command(["samtools", "faidx", str(t2t_gz)])
        run_command(
            ["samtools", "dict", str(t2t_gz), "-o", reference_dict_path(t2t_gz)]
        )
    monkeypatch.setattr(
        yfull_realign,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        "@SQ\tSN:chr1\tLN:3000",
        "@SQ\tSN:chrY\tLN:3000",
        "@SQ\tSN:chrM\tLN:3000",
    ]
    mt = seqs["chrM"]
    for i, start in enumerate(range(100, 1500, 300)):
        mate = start + 200
        lines += [
            f"mt_{i}\t99\tchrM\t{start + 1}\t60\t100M\t=\t{mate + 1}\t300\t"
            f"{mt[start : start + 100]}\t{'I' * 100}",
            f"mt_{i}\t147\tchrM\t{mate + 1}\t60\t100M\t=\t{start + 1}\t-300\t"
            f"{mt[mate : mate + 100]}\t{'I' * 100}",
        ]
    female_bam = sam_to_bam(lines, tmp_path / "female.bam")
    run_wgsextract("library", "facts", "set", "--input", female_bam, "--sex", "Female")

    with _serve(tmp_path, [tmp_path], network="off", in_process=True) as client:
        status, report = client.request(
            "POST",
            "/estimate?check_dependencies=1",
            {
                "op": "reads/extract",
                "params": {
                    "region": "ymt",
                    "input": female_bam,
                    "outdir": str(tmp_path),
                    "t2t": True,
                },
            },
        )
        assert status == 200 and report["ready"], report

    out = tmp_path / "out_female"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "ymt",
        "--input",
        female_bam,
        "--outdir",
        str(out),
        "--t2t",
        "--threads",
        "2",
    )
    final = out / "female_Y_MT_T2T.bam"
    assert final.is_file()
    names = {
        line.split("\t")[0]
        for line in run_command(
            ["samtools", "view", str(final)], capture_output=True
        ).stdout.splitlines()
    }
    assert names and all(name.startswith("mt_") for name in names)


@needs_tools("samtools", "bgzip")
def test_2188_yfull_t2t_execution_respects_read_scope_for_symlinked_fasta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a server job's read scope, T2T execution refuses a T2T FASTA symlinked outside."""
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    # Build a real T2T FASTA in ``outside`` and symlink it into ``allowed``'s reference library.
    plain = outside / "chm13v2.0.fa"
    plain.write_text(">chrY\n" + "C" * 200 + "\n", encoding="utf-8")
    outside_t2t = outside / "chm13v2.0.fa.gz"
    with outside_t2t.open("wb") as out_fh:
        run_command(["bgzip", "-c", str(plain)], stdout=out_fh)
    run_command(["samtools", "faidx", str(outside_t2t)])
    run_command(
        ["samtools", "dict", str(outside_t2t), "-o", reference_dict_path(outside_t2t)]
    )

    ref_lib = allowed / "refs"
    genomes = ref_lib / "genomes"
    genomes.mkdir(parents=True)
    link_fasta = genomes / "chm13v2.0.fa.gz"
    link_dir = allowed / "escape_ref_dir"
    try:
        link_fasta.symlink_to(outside_t2t)
        link_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")

    monkeypatch.setattr(
        yfull_realign,
        "resolve_reference_library",
        lambda _ref=None: str(ref_lib),
    )

    bam = sam_to_bam(_HG38_HEADER, allowed / "hg38.bam")

    # Outside a limited read scope (normal CLI), the symlink resolves.
    assert _extract_yfull.find_t2t_reference(None) == link_fasta
    assert _extract_yfull.find_t2t_reference(link_dir) == link_dir / "chm13v2.0.fa.gz"

    # Inside read_scope.limited_to_folders([allowed]), neither the symlinked FASTA
    # nor a symlinked --ref directory outside ``allowed`` may be followed.
    with read_scope.limited_to_folders([allowed]):
        assert _extract_yfull.find_t2t_reference(None) is None
        assert _extract_yfull.find_t2t_reference(link_dir) is None
        with pytest.raises(UsageError, match="T2T CHM13 v2.0"):
            run_wgsextract(
                "reads",
                "extract",
                "--region",
                "ymt",
                "--input",
                bam,
                "--outdir",
                str(allowed / "out"),
                "--t2t",
            )
