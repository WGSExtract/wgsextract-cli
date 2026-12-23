"""#652: a BAM whose read groups mix platforms (ONT and Illumina merged) must
not silently take one platform's defaults: commands whose model, preset or
caller depends on the platform refuse it unless told which to use, and the
others warn."""

from __future__ import annotations

import logging
import os
import random
import shutil
import struct
import subprocess
import sys
import threading
from argparse import Namespace
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests._vcf_cli_helpers import fast_run_wgsextract as run_wgsextract
from tests.htslib_helpers import needs_tools
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import UsageError, run_command

pytestmark = [
    needs_tools("samtools", "bcftools", "tabix"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

ILLUMINA = "@RG\tID:rg\tSM:S\tPL:ILLUMINA"
ONT = "@RG\tID:ont\tSM:S\tPL:ONT"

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


def _resolve_pinned_tool(tool: str) -> Path | None:
    from tests.prepared_data import cacheable_tool

    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        resolved = Path(configured).resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file():
        return None
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        return None
    return resolved


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None or not exe:
        return False
    try:
        if os.sep not in exe and "/" not in exe:
            candidate = shutil.which(exe, path=path_env)
            if not candidate:
                return False
            path = Path(candidate)
        else:
            path = Path(exe)
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            return False
        if os.name != "nt" and not os.access(resolved, os.X_OK):
            return False
        return resolved == expected
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, (str, os.PathLike)):
        return False
    raw = os.fspath(cwd)
    if not isinstance(raw, str) or not raw:
        return False
    candidate = Path(raw)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _is_bgzf_file(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            fixed = stream.read(12)
            if len(fixed) < 12 or fixed[:4] != b"\x1f\x8b\x08\x04":
                return False
            xlen = struct.unpack("<H", fixed[10:12])[0]
            extra = stream.read(xlen)
            if len(extra) < xlen:
                return False
    except OSError:
        return False
    pos = 0
    while pos + 4 <= len(extra):
        si1, si2, slen = (
            extra[pos],
            extra[pos + 1],
            struct.unpack("<H", extra[pos + 2 : pos + 4])[0],
        )
        pos += 4
        if pos + slen > len(extra):
            return False
        if si1 == ord("B") and si2 == ord("C") and slen == 2:
            return True
        pos += slen
    return False


def _is_positive_ascii_int(value: str) -> bool:
    return value.isascii() and value.isdigit() and int(value) > 0


def _synthetic_chr1_sequences() -> tuple[str, str]:
    rng = random.Random(7)
    ref = "".join(rng.choice("ACGT") for _ in range(3000))
    sample = list(ref)
    for pos in (1000, 1550):
        sample[pos - 1] = {"A": "C", "C": "G", "G": "T", "T": "A"}[ref[pos - 1]]
    return ref, "".join(sample)


def _write_fasta_and_fai(path: Path, contig: str, seq: str) -> Path:
    header = f">{contig}\n".encode("ascii")
    body = f"{seq}\n".encode("ascii")
    path.write_bytes(header + body)
    Path(f"{path}.fai").write_bytes(
        f"{contig}\t{len(seq)}\t{len(header)}\t{len(seq)}\t{len(seq) + 1}\n".encode(
            "ascii"
        )
    )
    return path


def _parse_rg_header_lines(rg_lines: Sequence[str]) -> list[dict[str, str]]:
    parsed: list[dict[str, str]] = []
    for line in rg_lines:
        entry: dict[str, str] = {}
        for field in line.split("\t")[1:]:
            key, _, val = field.partition(":")
            if key:
                entry[key] = val
        parsed.append(entry)
    return parsed


def _write_indexed_bam(
    bam_path: Path,
    sample_seq: str,
    rg_lines: Sequence[str],
    read_rg_ids: Sequence[str],
) -> None:
    pysam = _get_pysam()
    if pysam is not None:
        header_dict = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [{"SN": "chr1", "LN": len(sample_seq)}],
            "RG": _parse_rg_header_lines(rg_lines),
        }
        quals = pysam.qualitystring_to_array("I" * 100)
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                header = pysam.AlignmentHeader.from_dict(header_dict)
                with pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
                    for i, start in enumerate(range(500, 2400, 5)):
                        seq = sample_seq[start - 1 : start + 99]
                        flag = 16 if i % 2 else 0
                        for rg_id in read_rg_ids:
                            seg = pysam.AlignedSegment(header)
                            seg.query_name = f"r{i}"
                            seg.flag = flag
                            seg.reference_id = 0
                            seg.reference_start = start - 1
                            seg.mapping_quality = 60
                            seg.cigar = [(0, 100)]
                            seg.query_sequence = seq
                            seg.query_qualities = quals
                            seg.set_tag("RG", rg_id)
                            out.write(seg)
                pysam.index(str(bam_path))
            finally:
                pysam.set_verbosity(prev)
        return

    samtools = get_tool_path("samtools")
    assert samtools is not None
    sam_lines = [
        "@HD\tVN:1.6\tSO:coordinate",
        f"@SQ\tSN:chr1\tLN:{len(sample_seq)}",
        *rg_lines,
    ]
    qual_str = "I" * 100
    for i, start in enumerate(range(500, 2400, 5)):
        seq = sample_seq[start - 1 : start + 99]
        flag = 16 if i % 2 else 0
        for rg_id in read_rg_ids:
            sam_lines.append(
                f"r{i}\t{flag}\tchr1\t{start}\t60\t100M\t*\t0\t0\t"
                f"{seq}\t{qual_str}\tRG:Z:{rg_id}"
            )
    sam_path = bam_path.with_suffix(".sam")
    sam_path.write_bytes(("\n".join(sam_lines) + "\n").encode("ascii"))
    run_command([samtools, "sort", "-o", str(bam_path), str(sam_path)])
    run_command([samtools, "index", str(bam_path)])
    sam_path.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _fast_mixed_platforms_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
    from tests.session_probe_cache import install_session_probe_cache
    from wgsextract_cli.core import process_registry

    install_cached_build_parser(monkeypatch)
    samtools_expected = _resolve_pinned_tool("samtools")
    trusted: list[Any] = []
    if _get_pysam() is not None and samtools_expected is not None:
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
                if (
                    isinstance(env, Mapping)
                    and isinstance(env.get("PATH"), str)
                    and _matches_tool(command[0], samtools_expected, env["PATH"])
                ):
                    str_args: list[str] = []
                    for part in command[1:]:
                        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
                        if not isinstance(raw, str):
                            str_args = []
                            break
                        str_args.append(raw)
                    out_text: str | None = None
                    pysam = _get_pysam()
                    if pysam is not None and str_args:
                        if (
                            len(str_args) == 4
                            and str_args[:3] == ["quickcheck", "-v", "-u"]
                            and not str_args[3].startswith("-")
                            and Path(str_args[3]).is_file()
                            and _is_bgzf_file(Path(str_args[3]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.quickcheck("-v", "-u", str_args[3])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            str_args[0] == "idxstats"
                            and (
                                (len(str_args) == 2 and not str_args[1].startswith("-"))
                                or (
                                    len(str_args) == 4
                                    and str_args[1] == "-@"
                                    and _is_positive_ascii_int(str_args[2])
                                    and not str_args[3].startswith("-")
                                )
                            )
                            and Path(str_args[-1]).is_file()
                            and Path(f"{str_args[-1]}.bai").is_file()
                            and _is_bgzf_file(Path(str_args[-1]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.idxstats(str_args[-1])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                        elif (
                            len(str_args) == 8
                            and str_args[:5]
                            == ["bedcov", "-j", "-d", "1", "--reference"]
                            and all(not p.startswith("-") for p in str_args[5:])
                            and Path(str_args[5]).is_file()
                            and Path(str_args[6]).is_file()
                            and Path(str_args[7]).is_file()
                            and Path(f"{str_args[7]}.bai").is_file()
                            and _is_bgzf_file(Path(str_args[7]))
                        ):
                            with _PYSAM_LOCK:
                                prev = pysam.set_verbosity(0)
                                try:
                                    out_text = pysam.bedcov(*str_args[1:])
                                except (OSError, ValueError, pysam.SamtoolsError):
                                    out_text = None
                                finally:
                                    pysam.set_verbosity(prev)
                    if out_text is not None:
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
                            "",
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _CompletedProcess(
                            [str(part) for part in command],
                            0,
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


@pytest.fixture(scope="module")
def _cached_mixed_reads(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, "mixed-platforms-reads")
    cache_dir.mkdir(parents=True, exist_ok=True)
    expected = (
        "ref.fa",
        "ref.fa.fai",
        "s.bam",
        "s.bam.bai",
        "mixed.bam",
        "mixed.bam.bai",
    )
    ready = cache_dir / ".ready"
    if not ready.is_file() or not all(
        (cache_dir / name).is_file() for name in expected
    ):
        with build_lock(str(cache_dir / "build.lock")):
            if not ready.is_file() or not all(
                (cache_dir / name).is_file() for name in expected
            ):
                stage = cache_dir / f".stage.{os.getpid()}.{threading.get_ident()}"
                stage.mkdir(parents=True, exist_ok=True)
                try:
                    ref_seq, sample_seq = _synthetic_chr1_sequences()
                    _write_fasta_and_fai(stage / "ref.fa", "chr1", ref_seq)
                    _write_indexed_bam(stage / "s.bam", sample_seq, [ILLUMINA], ["rg"])
                    _write_indexed_bam(
                        stage / "mixed.bam",
                        sample_seq,
                        [ILLUMINA, ONT],
                        ["rg", "ont"],
                    )
                    for name in expected:
                        os.replace(stage / name, cache_dir / name)
                    ready_stage = stage / ".ready"
                    ready_stage.write_bytes(b"ok\n")
                    os.replace(ready_stage, ready)
                finally:
                    try:
                        shutil.rmtree(stage)
                    except FileNotFoundError:
                        pass
    return cache_dir


@pytest.fixture
def reads(tmp_path: Path, _cached_mixed_reads: Path) -> Namespace:
    """An Illumina sample, and the same reads merged with an ONT read group."""
    work = tmp_path / "illumina"
    work.mkdir()
    for name in ("ref.fa", "ref.fa.fai", "s.bam", "s.bam.bai"):
        shutil.copy2(_cached_mixed_reads / name, work / name)
    for name in ("mixed.bam", "mixed.bam.bai"):
        shutil.copy2(_cached_mixed_reads / name, tmp_path / name)
    return Namespace(
        ref=str(work / "ref.fa"),
        bam=str(work / "s.bam"),
        mixed=str(tmp_path / "mixed.bam"),
    )


def warning_codes(result):
    return [warning.code for warning in result.warnings]


def test_info_reports_the_mixed_platforms(reads, tmp_path):
    result = api.inspect.inspect(
        api.InspectParams(input=Path(reads.mixed), ref=Path(reads.ref), outdir=tmp_path)
    )
    assert result.metrics["platforms"] == "illumina,ont"
    assert result.details["platforms"] == ["illumina", "ont"]
    assert "mixed_platforms" in warning_codes(result)
    assert "Mixed: illumina, ont" in result.text


def test_info_on_one_platform_is_unchanged(reads, tmp_path):
    result = api.inspect.inspect(
        api.InspectParams(input=Path(reads.bam), ref=Path(reads.ref), outdir=tmp_path)
    )
    assert "platforms" not in result.metrics
    assert "platforms" not in result.details
    assert "mixed_platforms" not in warning_codes(result)


def test_bcftools_calling_warns_and_still_calls(reads, tmp_path):
    result = api.call.small(
        api.CallSmallParams(
            input=Path(reads.mixed), ref=Path(reads.ref), outdir=tmp_path, ploidy="2"
        )
    )
    [warning] = [w for w in result.warnings if w.code == "mixed_platforms"]
    assert warning.details["platforms"] == "illumina,ont"
    assert any(o.role == "snps" for o in result.outputs)


def test_bcftools_calling_on_one_platform_does_not_warn(reads, tmp_path):
    result = api.call.small(
        api.CallSmallParams(
            input=Path(reads.bam), ref=Path(reads.ref), outdir=tmp_path, ploidy="2"
        )
    )
    assert "mixed_platforms" not in warning_codes(result)


def test_sv_calling_refuses_to_pick_a_caller(reads, tmp_path):
    with pytest.raises(UsageError, match="--caller") as error:
        run_wgsextract(
            "call", "sv", "--input", reads.mixed, "--ref", reads.ref,
            "--outdir", str(tmp_path),
        )  # fmt: skip
    assert "illumina, ont" in str(error.value)


def test_smn_typing_refuses_mixed_platforms_with_one_message(reads, tmp_path):
    # SMNCopyNumberCaller is short-read only: no option can pick a platform.
    with pytest.raises(UsageError, match="short-read") as error:
        run_wgsextract(
            "health", "smn", "--input", reads.mixed, "--ref", reads.ref,
            "--outdir", str(tmp_path),
        )  # fmt: skip
    assert "illumina, ont" in str(error.value)
    assert "samtools split" in str(error.value)
    assert not list(tmp_path.glob("*.smn.*"))


@pytest.mark.parametrize("command", ["align", "realign"])
def test_alignment_refuses_to_pick_a_preset(reads, tmp_path, command):
    reads_option = "--r1" if command == "align" else "--input"
    with pytest.raises(UsageError, match="--platform") as error:
        run_wgsextract(
            "reads", command, reads_option, reads.mixed, "--ref", reads.ref,
            "--outdir", str(tmp_path),
        )  # fmt: skip
    assert "illumina, ont" in str(error.value)


def test_read_groups_differing_only_in_pl_case_are_one_platform(tmp_path):
    ref_seq, sample_seq = _synthetic_chr1_sequences()
    ref = _write_fasta_and_fai(tmp_path / "ref.fa", "chr1", ref_seq)
    bam = tmp_path / "s.bam"
    _write_indexed_bam(
        bam,
        sample_seq,
        ["@RG\tID:rg\tSM:S\tPL:PacBio", "@RG\tID:b\tSM:S\tPL:PACBIO"],
        ["rg"],
    )
    result = api.inspect.inspect(api.InspectParams(input=bam, ref=ref, outdir=tmp_path))
    assert "platforms" not in result.metrics
    assert "mixed_platforms" not in warning_codes(result)


def test_sv_calling_on_a_missing_input_gives_the_missing_path_error(
    tmp_path, caplog, monkeypatch
):
    """The mixed-platform check must not read a missing file's header first."""
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support

    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    caplog.set_level(logging.DEBUG)
    missing = tmp_path / "missing.bam"
    result = api.call.sv(api.CallSvParams(input=missing, outdir=tmp_path), check=False)
    assert result.exit_code and "missing.bam" in result.error.message
    assert "Could not check the alignment header" not in result.error.message
    assert "samtools view -H" not in caplog.text
