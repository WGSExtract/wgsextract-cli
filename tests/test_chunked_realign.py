"""#431: realign long reads in chunks of the input, resuming an interrupted
run at its first unfinished chunk, with the records of a single pass."""

import contextlib
import gzip
import hashlib
import json
import math
import os
import platform
import random
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from tests.cli_helpers import run_wgsextract
from tests.fakes.in_process_cli import (
    install_spawn_hooks,
    run_cli_in_process,
    spawn_hooks_context,
)
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.http_server import serving
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.alignment import splice as alignment_splice
from wgsextract_cli.core.alignment.cram_staging import cram_version
from wgsextract_cli.core.chunked_alignment import ChunkPlan, chunked_disk
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.resource_estimates import GIB
from wgsextract_cli.core.results import CommandResult, collecting
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "reference_memory_capacity")

_PYSAM_LOCK = threading.Lock()
_SAMTOOLS_DICT_MEM: dict[str, str] = {}
_DICT_CACHE_DIR: Path | None = None


def _load_pysam() -> Any:
    try:
        import pysam
    except ImportError:
        return None
    return pysam


def _resolve_command_path(
    exe: str,
    path_env: str | None = None,
    *,
    cwd: str | os.PathLike[str] | None = None,
) -> Path | None:
    try:
        base_dir = Path(cwd) if cwd is not None else Path.cwd()
        has_sep = os.sep in exe or "/" in exe or (bool(os.altsep) and os.altsep in exe)
        if not has_sep:
            path_val = os.environ.get("PATH", "") if path_env is None else path_env
            if not path_val:
                return None
            rebased_entries: list[str] = []
            for entry in path_val.split(os.pathsep):
                rebased = (
                    str(base_dir / (entry or "."))
                    if not Path(entry).is_absolute()
                    else entry
                )
                if os.pathsep in rebased:
                    return None
                rebased_entries.append(rebased)
            resolved_path = os.pathsep.join(rebased_entries)
            found = shutil.which(exe, path=resolved_path)
            if not found:
                return None
            candidate = Path(found)
        else:
            raw = Path(exe)
            candidate = raw if raw.is_absolute() else (base_dir / raw)
        resolved = candidate.resolve(strict=True)
        if not (resolved.is_file() and os.access(resolved, os.X_OK)):
            return None
        return resolved
    except OSError:
        return None


def _cached_samtools_dict(
    real_samtools: Path,
    samtools_stamp: tuple[int, int],
    fasta: Path,
    cache_dir: Path | None,
) -> str | None:
    resolved_fasta = fasta.resolve()
    fasta_stamp = file_stamp(resolved_fasta)
    if fasta_stamp is None:
        return None
    key = json.dumps(
        [
            str(real_samtools),
            list(samtools_stamp),
            str(resolved_fasta),
            list(fasta_stamp),
        ]
    )
    cached = _SAMTOOLS_DICT_MEM.get(key)
    if cached is not None:
        return cached
    entry: Path | None = None
    if cache_dir is not None:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        entry = cache_dir / f"{digest}.json"
        if entry.is_file():
            try:
                payload = json.loads(entry.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and payload.get("key") == key:
                    val = payload.get("stdout")
                    if isinstance(val, str):
                        _SAMTOOLS_DICT_MEM[key] = val
                        return val
            except (OSError, ValueError):
                pass
    done = subprocess.run(
        [str(real_samtools), "dict", str(resolved_fasta)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode != 0:
        return None
    _SAMTOOLS_DICT_MEM[key] = done.stdout
    if entry is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with build_lock(str(entry) + ".lock"):
            if not entry.is_file():
                tmp = entry.with_name(
                    f".{entry.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                try:
                    tmp.write_bytes(
                        json.dumps({"key": key, "stdout": done.stdout}).encode("utf-8")
                    )
                    os.replace(tmp, entry)
                finally:
                    tmp.unlink(missing_ok=True)
    return done.stdout


def _install_fast_samtools_queries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory | None = None,
) -> Any:
    """Accelerate strictly matched read-only ``samtools dict`` calls."""
    global _DICT_CACHE_DIR
    if os.name == "nt":
        return None
    from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
    from tests.prepared_data import cacheable_tool
    from wgsextract_cli.core.dependencies import get_tool_path

    if tmp_path_factory is not None:
        from tests.vep_pgs_helpers import shared_basetemp_cache

        _DICT_CACHE_DIR = shared_basetemp_cache(
            tmp_path_factory, "chunked-realign-dict"
        )
    dict_cache_dir = _DICT_CACHE_DIR
    configured = get_tool_path("samtools")
    if not configured or not cacheable_tool(configured):
        return None
    real_samtools = _resolve_command_path(configured)
    if real_samtools is None:
        return None
    samtools_stamp = file_stamp(real_samtools)
    if samtools_stamp is None:
        return None

    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            os.name == "nt"
            or factory is not None
            or kwargs.get("shell")
            or kwargs.get("executable") is not None
            or kwargs.get("stdout") != subprocess.PIPE
        ):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        stdin = kwargs.get("stdin")
        if stdin not in (None, subprocess.DEVNULL):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        cmd_list = [os.fspath(part) for part in cmd]
        if len(cmd_list) != 3 or cmd_list[1] != "dict" or cmd_list[2].startswith("-"):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        cwd = kwargs.get("cwd")
        env = kwargs.get("env")
        path_env = env.get("PATH", "") if isinstance(env, Mapping) else None
        if _resolve_command_path(cmd_list[0], path_env, cwd=cwd) != real_samtools:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)

        base_dir = Path(cwd) if cwd is not None else Path.cwd()
        target = (
            Path(cmd_list[2])
            if os.path.isabs(cmd_list[2])
            else (base_dir / cmd_list[2])
        )
        if not target.is_file():
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        stdout_text = _cached_samtools_dict(
            real_samtools, samtools_stamp, target, dict_cache_dir
        )
        if stdout_text is None:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)

        text = bool(kwargs.get("text") or kwargs.get("encoding"))
        stderr_target = kwargs.get("stderr")
        if stderr_target == subprocess.STDOUT:
            stderr_target = None
        out_stream, out_data = _deliver_stream(
            kwargs.get("stdout"), stdout_text, text=text, fallback_stream=None
        )
        err_stream, err_data = _deliver_stream(
            stderr_target, "", text=text, fallback_stream=None
        )
        return _CompletedProcess(
            cmd_list,
            0,
            out_stream,
            err_stream,
            stdout_data=out_data,
            stderr_data=err_data,
        )

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
    return _spawn


@pytest.fixture(autouse=True)
def _cache_minimap2_indexes(
    reuse_tool_versions: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    del reuse_tool_versions
    from tests._vcf_cli_helpers import install_cached_build_parser
    from tests.session_probe_cache import install_session_probe_cache

    samtools_spawn = _install_fast_samtools_queries(monkeypatch, tmp_path_factory)
    install_spawn_hooks(
        monkeypatch, cache_minimap2_index=True, in_process_chunk_groups=True
    )
    install_cached_build_parser(monkeypatch)
    trusted = (samtools_spawn,) if samtools_spawn is not None else ()
    install_session_probe_cache(monkeypatch, tmp_path_factory, trusted_spawns=trusted)


COMP = str.maketrans("ACGT", "TGCA")
MODS = "MM:Z:C+m?,0,1;\tML:B:C,250,10"
MAPPING = r"^minimap2 .*\.mmi -$"
GROUP_SORT = r"^samtools sort .*group-[0-9]+\.sort"
INDEXING = r"^(samtools|sambamba) index .*assembly\.bam$"
CONTIGS = {"chr1": 2_400_000, "chr2": 300_000, "chr3": 60_000}


def _revcomp(seq: str) -> str:
    return seq.translate(COMP)[::-1]


def _session_cache_entry(
    tmp_path_factory: pytest.TempPathFactory,
    namespace: str,
    key: str,
    names: tuple[str, ...],
    build: Callable[[Path], None],
    *,
    in_place: bool = False,
) -> Path:
    """Build or reuse a session-local fixture directory atomically across workers.

    Pass ``in_place=True`` when outputs embed absolute paths from the build
    directory (such as a CRAM's ``@SQ UR:`` pointing at its FASTA) so the
    final published path is written directly under ``build_lock`` before
    publishing the ``complete`` marker.
    """
    from tests.vep_pgs_helpers import shared_basetemp_cache

    cache_dir = shared_basetemp_cache(tmp_path_factory, namespace)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    entry = cache_dir / digest

    def _ready(root: Path) -> bool:
        return (root / "complete").is_file() and all(
            (root / name).exists() for name in names
        )

    if _ready(entry):
        return entry
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(entry) + ".lock"):
        if not _ready(entry):
            if in_place:
                if entry.exists():
                    shutil.rmtree(entry)
                entry.mkdir(parents=True)
                try:
                    build(entry)
                    marker_tmp = entry / f"complete.{os.getpid()}.tmp"
                    marker_tmp.touch()
                    os.replace(marker_tmp, entry / "complete")
                except BaseException:
                    if entry.exists():
                        shutil.rmtree(entry, ignore_errors=True)
                    raise
            else:
                staging = cache_dir / f"{digest}.{os.getpid()}.staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir(parents=True)
                try:
                    build(staging)
                    (staging / "complete").touch()
                    if entry.exists():
                        shutil.rmtree(entry)
                    staging.rename(entry)
                except BaseException:
                    if staging.exists():
                        shutil.rmtree(staging, ignore_errors=True)
                    raise
    return entry


@pytest.fixture(scope="module")
def ont(tmp_path_factory):
    """A three-contig genome and an old, coordinate-sorted ONT alignment of
    it: reads on both strands with MM/ML tags, a chimeric read, a secondary
    and a supplementary record, unmapped reads, and pairs of identical reads
    stored at different places (their new records tie)."""

    def _build(root: Path) -> None:
        rng = random.Random(431)
        genome = {
            name: "".join(rng.choices("ACGT", k=n)) for name, n in CONTIGS.items()
        }
        ref = write_fasta(root / "ref.fa", genome)
        names = list(genome)
        records = []

        def read(contig, pos, seq, flag=0, cigar=None, name=None):
            name = name or str(uuid.UUID(int=rng.getrandbits(128)))
            stored = _revcomp(seq) if flag & 16 else seq
            cigar = cigar or f"{len(seq)}M"
            records.append(
                (contig, pos, f"{name}\t{flag}\t{contig}\t{pos}\t60\t{cigar}\t*\t0\t0"
                 f"\t{stored}\t{'5' * len(seq)}\tRG:Z:r\t{MODS}\tMN:i:{len(seq)}")
            )  # fmt: skip
            return name

        for _ in range(240):
            contig = rng.choices(names, weights=list(CONTIGS.values()))[0]
            length = rng.randint(800, 3000)
            pos = rng.randint(1, CONTIGS[contig] - length)
            seq = genome[contig][pos - 1 : pos - 1 + length]
            flag = rng.choice([0, 16])
            read(contig, pos, _revcomp(seq) if flag else seq, flag)
        # The same chr2 sequence, also stored (misaligned) early on chr1.
        for pos in (1_000, 50_000):
            seq = genome["chr2"][150_000 + pos : 152_000 + pos]
            read("chr1", 1_200_000 + pos, seq)
            read("chr2", 150_001 + pos, seq)
        chimera = genome["chr1"][9_000:11_000] + genome["chr3"][20_000:22_000]
        name = read("chr1", 9_001, chimera, cigar="2000M2000S")
        records.append(
            ("chr3", 20_001, f"{name}\t2048\tchr3\t20001\t60\t2000H2000M\t*\t0\t0"
             f"\t{genome['chr3'][20_000:22_000]}\t{'5' * 2000}\tRG:Z:r")
        )  # fmt: skip
        records.append(
            ("chr2", 7_001, f"{name}\t256\tchr2\t7001\t0\t4000M\t*\t0\t0\t*\t*\tRG:Z:r")
        )
        records.sort(key=lambda r: (names.index(r[0]), r[1]))
        unmapped = [
            f"{uuid.UUID(int=rng.getrandbits(128))}\t4\t*\t0\t0\t*\t*\t0\t0\t{s}"
            f"\t{'5' * len(s)}\tRG:Z:r\t{MODS}\tMN:i:{len(s)}"
            for s in ("".join(rng.choices("ACGT", k=1500)) for _ in range(6))
        ]
        header = [
            "@HD\tVN:1.6\tSO:coordinate",
            *(f"@SQ\tSN:{n}\tLN:{length}" for n, length in CONTIGS.items()),
            "@RG\tID:r\tPL:ONT\tSM:HG002",
        ]
        # sam_to_bam supplies the BAI needed by region reads and _serving().
        bam = sam_to_bam([*header, *(r[2] for r in records), *unmapped], root / "x.bam")
        # Small CRAM slices split contigs in the index and can span two contigs.
        cram = str(root / "x.cram")
        run_command(["samtools", "view", "-C", "-T", ref,
                     "--output-fmt-option", "seqs_per_slice=20",
                     "--output-fmt-option", "multi_seq_per_slice=1",
                     "-o", cram, bam])  # fmt: skip
        run_command(["samtools", "index", cram])

    root = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-ont",
        "ont-v1",
        ("ref.fa", "ref.fa.fai", "x.bam", "x.bam.bai", "x.cram", "x.cram.crai"),
        _build,
        in_place=True,
    )
    return {
        "ref": str(root / "ref.fa"),
        "bam": str(root / "x.bam"),
        "cram": str(root / "x.cram"),
    }


def _chunk_size(source):
    """A chunk size splitting ``source`` into about eight chunks, some
    within a contig."""
    return str(os.path.getsize(source) // 8)


def _two_chunks(source: str | Path) -> str:
    """A chunk size splitting ``source`` into two or three chunks (still
    multi-chunk, fewer subprocess rounds where exact 8-chunk counts aren't needed)."""
    return str(os.path.getsize(source) // 2)


def _realign(source, ref, out, *extra):
    run_wgsextract(
        "reads", "realign", "--input", str(source), "--ref", str(ref), "--outdir", str(out),
        "--platform", "ont", "--threads", "1", "--memory", "256M",
        "--no-preflight", *extra,
    )  # fmt: skip


def _view(*argv):
    return run_command(["samtools", *argv], capture_output=True).stdout


def _idxstats(path):
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                return pysam.idxstats(str(path))
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    return _view("idxstats", str(path))


def _count_reads(
    path,
    *,
    ref=None,
    exclude_flag: int = 0,
    require_flag: int = 0,
    region: str | None = None,
) -> int:
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                kwargs = {"reference_filename": str(ref)} if ref is not None else {}
                with pysam.AlignmentFile(str(path), **kwargs) as af:
                    it = (
                        af.fetch(region=region)
                        if region is not None
                        else af.fetch(until_eof=True)
                    )
                    return sum(
                        1
                        for rec in it
                        if (rec.flag & exclude_flag) == 0
                        and (rec.flag & require_flag) == require_flag
                    )
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    argv = ["view", "-c"]
    if exclude_flag:
        argv += ["-F", hex(exclude_flag)]
    if require_flag:
        argv += ["-f", hex(require_flag)]
    if ref is not None:
        argv += ["-T", str(ref)]
    argv.append(str(path))
    if region is not None:
        argv.append(region)
    return int(_view(*argv))


def _records(path, ref):
    """The alignment's records, and its header without @PG lines (a chunked
    run's minimap2 @PG names its index, not the FASTA)."""
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(path), reference_filename=str(ref)) as af:
                    header = [h for h in af.text.splitlines() if h[:3] != "@PG"]
                    recs = "".join(
                        rec.to_string() + "\n" for rec in af.fetch(until_eof=True)
                    )
                    return header, recs
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    header = [h for h in _view("view", "-H", path).splitlines() if h[:3] != "@PG"]
    return header, _view("view", "-T", ref, path)


@pytest.fixture(scope="module")
def whole_realign(ont, tmp_path_factory):
    """One-pass baselines for BAM (from BAM) and CRAM (from CRAM) outputs."""

    def _build(root: Path) -> None:
        from tests._vcf_cli_helpers import install_cached_build_parser

        baselines = {}
        with pytest.MonkeyPatch.context() as mp:
            _install_fast_samtools_queries(mp, tmp_path_factory)
            with spawn_hooks_context(cache_minimap2_index=True):
                install_tool_version_cache(mp)
                install_cached_build_parser(mp)
                for source, output in (("bam", "BAM"), ("cram", "CRAM")):
                    ext = output.lower()
                    out = root / ext
                    _realign(
                        ont[source],
                        ont["ref"],
                        out,
                        "--format",
                        output,
                        "--chunk-size",
                        "0",
                    )
                    aligned = str(out / f"x_aligned.{ext}")
                    header, recs = _records(aligned, ont["ref"])
                    baselines[output] = {
                        "header": header,
                        "records": recs,
                        "idxstats": _idxstats(aligned),
                    }
        (root / "baselines.json").write_bytes(json.dumps(baselines).encode("utf-8"))

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-whole",
        json.dumps(ont, sort_keys=True),
        ("baselines.json",),
        _build,
    )
    raw = json.loads((entry / "baselines.json").read_text(encoding="utf-8"))
    return {
        output: ((item["header"], item["records"]), item["idxstats"])
        for output, item in raw.items()
    }


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("source", ["bam", "cram"])
@pytest.mark.parametrize("output", ["BAM", "CRAM"])
def test_chunked_realign_writes_the_records_of_a_single_pass(
    tmp_path, ont, whole_realign, source, output
):
    ref = ont["ref"]
    ext = output.lower()
    _realign(ont[source], ref, tmp_path / "chunked", "--format", output,
             "--chunk-size", _two_chunks(ont[source]))  # fmt: skip

    chunked = str(tmp_path / "chunked" / f"x_aligned.{ext}")
    expected_records, expected_idxstats = whole_realign[output]
    header, records = _records(chunked, ref)
    assert (header, records) == expected_records
    lines = records.splitlines()
    primary = [r for r in lines if not int(r.split("\t")[1]) & 0x900]
    # Each read once, the chimera's supplementary record, modification tags.
    assert len(primary) == 240 + 4 + 1 + 6
    assert any(int(r.split("\t")[1]) & 0x800 for r in lines)
    assert all("MM:Z:C+m?,0,1;" in r for r in primary)
    _view("quickcheck", chunked)
    index = chunked + (".crai" if output == "CRAM" else ".bai")
    assert os.path.isfile(index)
    assert _idxstats(chunked) == expected_idxstats
    assert not (tmp_path / "chunked" / f"x_aligned.{ext}.chunks").exists()


def _cram_records(path, ref):
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(path), reference_filename=str(ref)) as af:
                    rows = (
                        rec.to_string().split("\t") for rec in af.fetch(until_eof=True)
                    )
                    return [(*row[:11], tuple(sorted(row[11:]))) for row in rows]
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    lines = _view("view", "-T", ref, str(path)).splitlines()
    rows = (line.split("\t") for line in lines)
    return [(*row[:11], tuple(sorted(row[11:]))) for row in rows]


@pytest.fixture(scope="module")
def default_chunked_cram(ont, tmp_path_factory):
    def _build(root: Path) -> None:
        from tests._vcf_cli_helpers import install_cached_build_parser

        source = ont["bam"]
        with pytest.MonkeyPatch.context() as mp:
            _install_fast_samtools_queries(mp, tmp_path_factory)
            with spawn_hooks_context(
                cache_minimap2_index=True, in_process_chunk_groups=True
            ):
                install_tool_version_cache(mp)
                install_cached_build_parser(mp)
                _realign(source, ont["ref"], root, "--format", "CRAM",
                         "--chunk-size", _two_chunks(source))  # fmt: skip
        output = root / "x_aligned.cram"
        data = {
            "records": _cram_records(output, ont["ref"]),
            "size": output.stat().st_size,
        }
        (root / "default_cram.json").write_bytes(json.dumps(data).encode("utf-8"))

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-default-cram",
        json.dumps([ont["bam"], ont["ref"]]),
        ("default_cram.json",),
        _build,
    )
    raw = json.loads((entry / "default_cram.json").read_text(encoding="utf-8"))
    records = [(*row[:11], tuple(row[11])) for row in raw["records"]]
    return records, raw["size"]


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("profile", ["archive", "calling", "fast"])
def test_691_chunked_profiles_keep_supplementary_sequence_qualities_and_modifications(
    tmp_path, ont, default_chunked_cram, profile
):
    ref, source = ont["ref"], ont["bam"]
    _realign(source, ref, tmp_path / profile, "--output-profile", profile,
             "--chunk-size", _two_chunks(source))  # fmt: skip
    output = tmp_path / profile / "x_aligned.cram"
    assert cram_version(str(output)) == (3, 0 if profile == "calling" else 1)
    expected, default_size = default_chunked_cram
    actual = _cram_records(output, ref)
    assert actual == expected
    supplementary = [r for r in actual if int(r[1]) & 0x800]
    assert supplementary and all(len(r[9]) == len(r[10]) == 4000 for r in supplementary)
    assert all(any(tag.startswith("MM:Z:") for tag in r[11]) for r in supplementary)
    _view("quickcheck", str(output))
    if profile == "archive":
        assert output.stat().st_size < default_size


def _lines(ont, region):
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(ont["bam"]) as af:
                    return [rec.to_string() + "\n" for rec in af.fetch(region)]
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    return _view("view", ont["bam"], region).splitlines(keepends=True)


def _header_text(path):
    pysam = _load_pysam()
    if pysam is not None:
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.AlignmentFile(str(path)) as af:
                    return af.text
            except (OSError, ValueError):
                pass
            finally:
                pysam.set_verbosity(prev)
    return _view("view", "-H", path)


@pytest.fixture(scope="module")
def unplaced_cram_slice2(ont, tmp_path_factory):
    """Cached ``seqs_per_slice=2`` CRAM+CRAI referencing ``ont['ref']``."""

    def _build(root: Path) -> None:
        cram = str(root / "x.cram")
        run_command(["samtools", "view", "-C", "-T", ont["ref"],
                     "--output-fmt-option", "seqs_per_slice=2",
                     "--output-fmt-option", "multi_seq_per_slice=0",
                     "-o", cram, ont["bam"]])  # fmt: skip
        run_command(["samtools", "index", cram])

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-slice2",
        json.dumps([ont["bam"], ont["ref"]]),
        ("x.cram", "x.cram.crai"),
        _build,
        in_place=True,
    )
    return entry / "x.cram", entry / "x.cram.crai"


@pytest.fixture(scope="module")
def small_ont_cram(ont, tmp_path_factory):
    """Tiny indexed CRAM (chr3 reads) referencing ``ont['ref']``."""

    def _build(root: Path) -> None:
        cram = str(root / "x.cram")
        run_command(
            ["samtools", "view", "-C", "-T", ont["ref"], "-o", cram, ont["bam"], "chr3"]
        )
        run_command(["samtools", "index", cram])

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-small-cram",
        json.dumps([ont["bam"], ont["ref"]]),
        ("x.cram", "x.cram.crai"),
        _build,
        in_place=True,
    )
    return entry / "x.cram"


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("within_a_slice", [False, True], ids=["across", "within"])
def test_a_cram_out_of_order_despite_its_header_loses_no_reads(
    tmp_path, ont, within_a_slice
):
    """#431: a CRAM sliced by region with chrM before chrY still said
    SO:coordinate. Read by region, its chunks missed every chrY read; it is
    now realigned in one pass, every read included. #578 review: also when
    the disorder lies within one slice, whose index rows share its offsets."""
    ref = ont["ref"]
    sam = tmp_path / "unsorted.sam"
    header = _header_text(ont["bam"])
    chr1, chr2, chr3 = (_lines(ont, name) for name in ("chr1", "chr2", "chr3"))
    if within_a_slice:
        # One slice holds chr1's last reads, chr3's first, then chr2's only.
        records = chr1[:18] + chr3[:1] + chr2[:1] + chr3[1:]
    else:
        # A slice holds chr3's last reads and chr2's first: read by region,
        # htslib stops at chr3's and returns none of chr2's.
        records = chr1 + chr3 + chr2
    sam.write_bytes((header + "".join(records)).encode("utf-8"))
    cram = str(tmp_path / "unsorted.cram")
    run_command(["samtools", "view", "-C", "-T", ref,
                 "--output-fmt-option", "seqs_per_slice=20",
                 "--output-fmt-option", "multi_seq_per_slice=1",
                 "-o", cram, str(sam)])  # fmt: skip
    run_command(["samtools", "index", cram])
    _realign(cram, ref, tmp_path / "out", "--chunk-size", _chunk_size(cram))

    aligned = str(tmp_path / "out" / "unsorted_aligned.bam")
    source = _count_reads(cram, ref=ref, exclude_flag=0x900)
    assert _count_reads(aligned, exclude_flag=0x900) == source


@needs_tools("samtools", "minimap2")
def test_a_plain_text_crai_plans_chunks(tmp_path, ont, whole_realign):
    """#578 review: a .crai may be uncompressed; planning read it as gzip
    and the default chunked realign failed."""
    cram = tmp_path / "x.cram"
    shutil.copy2(ont["cram"], cram)
    with gzip.open(ont["cram"] + ".crai", "rb") as handle:
        (tmp_path / "x.cram.crai").write_bytes(handle.read())
    size = _chunk_size(str(cram))
    _realign(cram, ont["ref"], tmp_path / "chunked", "--chunk-size", size)
    assert (
        _records(str(tmp_path / "chunked/x_aligned.bam"), ont["ref"])
        == whole_realign["BAM"][0]
    )


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("multi_ref", ["0", "1"])
def test_a_cram_with_unplaced_reads_in_several_containers_keeps_them_all(
    tmp_path, ont, unplaced_cram_slice2, multi_ref
):
    """#655: chunked realign read a CRAM's unplaced reads with region ``*``,
    which htslib 1.24 answers from its index wrongly, missing containers of
    them (2 of the 6 here). Every unmapped read must reach the output."""
    ref = ont["ref"]
    cram = str(tmp_path / "x.cram")
    if multi_ref == "0":
        cached_cram, cached_crai = unplaced_cram_slice2
        shutil.copy2(cached_cram, cram)
        shutil.copy2(cached_crai, cram + ".crai")
    else:
        run_command(["samtools", "view", "-C", "-T", ref,
                     "--output-fmt-option", "seqs_per_slice=2",
                     "--output-fmt-option", f"multi_seq_per_slice={multi_ref}",
                     "-o", cram, ont["bam"]])  # fmt: skip
        run_command(["samtools", "index", cram])
    _realign(cram, ref, tmp_path / "out", "--chunk-size", _two_chunks(cram))

    aligned = str(tmp_path / "out" / "x_aligned.bam")
    for exclude_flag, require_flag in ((0x900, 0), (0, 4)):
        source = _count_reads(
            cram, ref=ref, exclude_flag=exclude_flag, require_flag=require_flag
        )
        assert (
            _count_reads(aligned, exclude_flag=exclude_flag, require_flag=require_flag)
            == source
        )


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("dropped", ["first", "all"])
def test_an_index_missing_unplaced_containers_fails_before_aligning(
    tmp_path, ont, unplaced_cram_slice2, dropped
):
    """#655: unplaced reads the index doesn't lead to stop the realign, also
    when it lists none of them (no chunk would read them), and before any
    chunk is aligned rather than after the mapped ones' hours."""
    ref = ont["ref"]
    cached_cram, cached_crai = unplaced_cram_slice2
    cram = str(tmp_path / "x.cram")
    shutil.copy2(cached_cram, cram)
    shutil.copy2(cached_crai, cram + ".crai")
    with gzip.open(cram + ".crai", "rt", encoding="utf-8") as handle:
        rows = handle.read().splitlines(keepends=True)
    unplaced = [i for i, row in enumerate(rows) if row.startswith("-1\t")]
    gone = set(unplaced[:1] if dropped == "first" else unplaced)
    with gzip.open(cram + ".crai", "wb") as handle:
        handle.write(
            "".join(r for i, r in enumerate(rows) if i not in gone).encode("utf-8")
        )
    with pytest.raises(WGSExtractError, match="has 6 unplaced unmapped reads"):
        _realign(cram, ref, tmp_path / "out", "--chunk-size", _chunk_size(cram))
    state = json.loads((tmp_path / "out/x_aligned.bam.chunks/state.json").read_text(encoding="utf-8"))  # fmt: skip
    assert state["chunks"] == {}


@needs_tools("samtools", "minimap2")
def test_a_realign_journalled_before_the_unplaced_fix_reruns(
    tmp_path, ont, clean_chunked_resume, caplog
):
    """#655 review: a CRAM realigned before the fix may lack unplaced reads;
    its journal must not let a rerun skip the alignment."""
    ref, out = ont["ref"], tmp_path / "out"
    shutil.copytree(clean_chunked_resume[3], out)
    argv = ("--chunk-size", _chunk_size(ont["cram"]))
    journal = out / "x_aligned.bam.steps.json"
    steps = json.loads(journal.read_text(encoding="utf-8"))
    # As the release before the fix wrote it: version 1, keyed with it.
    steps["steps"]["align"].update(version=1, key="0" * 64)
    journal.write_bytes(json.dumps(steps).encode("utf-8"))
    with caplog.at_level("INFO"):
        _realign(ont["cram"], ref, out, *argv)
    assert "Running step align: the step's definition changed" in caplog.text


@needs_tools("samtools", "minimap2")
def test_the_sr_preset_still_marks_duplicates(tmp_path, ont):
    """#578 review: with --preset sr minimap2 output has its duplicates
    marked in one pass; the chunks didn't. sr now aligns in one pass."""
    for out, size in (("whole", "0"), ("chunked", _chunk_size(ont["bam"]))):
        _realign(ont["bam"], ont["ref"], tmp_path / out, "--preset", "sr",
                 "--chunk-size", size)  # fmt: skip
    chunked = str(tmp_path / "chunked/x_aligned.bam")
    assert _records(chunked, ont["ref"]) == _records(
        str(tmp_path / "whole/x_aligned.bam"), ont["ref"]
    )
    # The identical reads stored on chr1 and chr2: one of each pair.
    assert _count_reads(chunked, require_flag=0x400) >= 2


@pytest.mark.skipif(platform.system() == "Windows", reason="POSIX permissions")
@needs_tools("samtools", "minimap2")
def test_a_read_only_reference_without_fai_aligns_in_chunks(tmp_path, ont):
    """#578 review: chunked realign wrote a .fai beside --ref, failing for a
    reference in a read-only directory that one pass aligns to."""
    library = tmp_path / "library"
    library.mkdir()
    ref = library / "ref.fa"
    shutil.copy(ont["ref"], ref)
    library.chmod(0o555)
    try:
        _realign(ont["bam"], ref, tmp_path / "out",
                 "--chunk-size", _two_chunks(ont["bam"]))  # fmt: skip
    finally:
        library.chmod(0o755)
    assert sorted(p.name for p in library.iterdir()) == ["ref.fa"]
    _view("quickcheck", str(tmp_path / "out/x_aligned.bam"))


def test_disk_for_an_input_naming_contigs_differently_counts_the_largest_group():
    """#578 review: realigning GRCh37 names (1, 2, ...) to hs38's (chr1, ...)
    matched no input contig to an output group, so the preflight left out the
    largest group sorted beside the output: about 24 GiB short of 200 GiB."""
    reference = [(f"chr{n}", 100_000_000) for n in range(1, 25)]
    sizes = {f"chr{n}": 4 * GIB for n in range(1, 25)}
    plan = ChunkPlan([], [], sizes)
    renamed = ChunkPlan([], [], {name[3:]: size for name, size in sizes.items()})
    output, spill = 200 * GIB, 300 * GIB

    def group_spill(share: float) -> int:
        return math.ceil(spill * share)

    same = chunked_disk(output, output, group_spill, GIB, plan, reference)
    assert chunked_disk(output, output, group_spill, GIB, renamed, reference) >= same
    assert same[0] > output * (1 + 1 / 25) and same[1] > spill / 25


def _dying_tools(tmp_path, die, after, *, tools: Sequence[str] | None = None):
    """samtools and minimap2 shims logging each call that kill the run (its
    process group and their own, as an OOM kill or power cut would) on the
    ``after``-th call whose argv matches the regex ``die``."""
    shims = tmp_path / "shims"
    shims.mkdir()
    log = tmp_path / "calls.log"
    candidates = (
        tuple(tools) if tools is not None else ("samtools", "minimap2", "sambamba")
    )
    for tool in candidates:
        real = shutil.which(tool)
        if real is None:
            continue
        script = shims / tool
        script.write_bytes(
            (
                "#!/usr/bin/env bash\n"
                f'echo "{tool} $*" >> "{log}"\n'
                f"die={shlex.quote(die)}\n"
                f'if [ -f "{tmp_path}/die" ] && [[ "{tool} $*" =~ $die ]]; then\n'
                f'  n=$(( $(cat "{tmp_path}/count" 2>/dev/null || echo 0) + 1 ))\n'
                f'  echo $n > "{tmp_path}/count"\n'
                f"  if [ $n -ge {after} ]; then\n"
                f'    rm -f "{tmp_path}/die"\n'
                f'    "{real}" "$@" | head -c 4096\n'
                f'    kill -9 -- "-$(cat "{tmp_path}/run.pid")"\n'
                "    kill -9 0\n"
                "  fi\n"
                "fi\n"
                f'exec "{real}" "$@"\n'
            ).encode()
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return shims, log


def _realign_cli(tmp_path, shims, argv, die, cwd=None):
    (tmp_path / "count").unlink(missing_ok=True)
    if die:
        (tmp_path / "die").write_bytes(b"")
    cli_argv = ["reads", "realign", *argv]
    env = {**os.environ, "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}"}
    with subprocess.Popen(
        [sys.executable, "-m", "wgsextract_cli.main", *cli_argv],
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    ) as run:
        (tmp_path / "run.pid").write_bytes(str(run.pid).encode("utf-8"))
        stdout, stderr = run.communicate()
    return subprocess.CompletedProcess(run.args, run.returncode, stdout, stderr)


_LOGGED_TOOLS = frozenset({"samtools", "minimap2", "sambamba"})


def _realign_in_process(argv, *, cwd=None):
    """Run ``reads realign`` in-process, recording tool spawns and stderr."""
    from tests._vcf_cli_helpers import install_cached_build_parser

    calls: list[str] = []

    def record_spawn(cmd: list[str]) -> None:
        if cmd:
            tool = Path(cmd[0]).name
            if tool in _LOGGED_TOOLS:
                calls.append(f"{tool} {' '.join(cmd[1:])}")

    with pytest.MonkeyPatch.context() as mp:
        _install_fast_samtools_queries(mp)
        with spawn_hooks_context(
            cache_minimap2_index=True,
            in_process_chunk_groups=True,
            on_spawn=record_spawn,
        ):
            install_tool_version_cache(mp)
            install_cached_build_parser(mp)
            cli_argv = ["reads", "realign", *argv]
            returncode, stdout, stderr = run_cli_in_process(cli_argv, cwd=cwd)
    return (
        subprocess.CompletedProcess(
            [sys.executable, "-m", "wgsextract_cli.main", *cli_argv],
            returncode,
            stdout,
            stderr,
        ),
        calls,
    )


def _resume_chunk_size(source: str) -> str:
    """Keep three mapped chunks for interruption, plus the unplaced reads."""
    return str(os.path.getsize(source) // 4)


def _chunked_argv(ont, out):
    return ["--input", ont["cram"], "--ref", ont["ref"], "--outdir", str(out),
            "--platform", "ont", "--threads", "1", "--memory", "256M",
            "--chunk-size", _resume_chunk_size(ont["cram"])]  # fmt: skip


@pytest.fixture(scope="module")
def clean_chunked_resume(ont, tmp_path_factory):
    def _build(root: Path) -> None:
        out = root / "out"
        clean, calls = _realign_in_process(_chunked_argv(ont, out) + ["--no-preflight"])
        assert clean.returncode == 0, clean.stderr
        bam = str(out / "x_aligned.bam")
        header, recs = _records(bam, ont["ref"])
        meta = {
            "header": header,
            "records": recs,
            "idxstats": _idxstats(bam),
            "calls": calls,
        }
        (root / "meta.json").write_bytes(json.dumps(meta).encode("utf-8"))

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-clean-resume",
        json.dumps([ont["cram"], ont["ref"], _resume_chunk_size(ont["cram"])]),
        ("meta.json", "out"),
        _build,
    )
    meta = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
    return (
        (meta["header"], meta["records"]),
        meta["idxstats"],
        meta["calls"],
        entry / "out",
    )


_CHILD_FAST_BOOTSTRAP = """\
import io, json, os, runpy, shutil, signal, subprocess, sys, threading, traceback
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.dependencies import tool_versions
from wgsextract_cli.core.pixi_lock import file_stamp
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream

spec = json.loads(Path(sys.argv.pop(1)).read_text(encoding="utf-8"))
for item in spec.get("tool_versions", ()):
    exe = Path(item["exe"])
    stamp = file_stamp(exe)
    if stamp is not None:
        tool_versions[tuple(item["cmd_key"])] = ((exe, stamp, None), item["version"])

dict_spec = spec.get("dict")
real_py = Path(sys.executable).resolve(strict=True)
pinned_samtools = Path(dict_spec["exe"]) if dict_spec and "exe" in dict_spec else None
prev_spawn = process_registry.ProcessRegistry.spawn


def _resolve_exe(exe, path_env=None, cwd=None):
    try:
        base_dir = Path(cwd) if cwd is not None else Path.cwd()
        has_sep = os.sep in exe or "/" in exe or (bool(os.altsep) and os.altsep in exe)
        if not has_sep:
            path_val = os.environ.get("PATH", "") if path_env is None else path_env
            if not path_val:
                return None
            rebased_entries = []
            for entry in path_val.split(os.pathsep):
                rebased = (
                    str(base_dir / (entry or "."))
                    if not Path(entry).is_absolute()
                    else entry
                )
                if os.pathsep in rebased:
                    return None
                rebased_entries.append(rebased)
            resolved_path = os.pathsep.join(rebased_entries)
            found = shutil.which(exe, path=resolved_path)
            if not found:
                return None
            cand = Path(found)
        else:
            raw = Path(exe)
            cand = raw if raw.is_absolute() else (base_dir / raw)
        resolved = cand.resolve(strict=True)
        if not (resolved.is_file() and os.access(resolved, os.X_OK)):
            return None
        return resolved
    except OSError:
        return None


class _ChunkThread:
    def __init__(self, args, in_fd, err_fd, manifest, number, ref, fmt, opts, threads):
        self.args = args
        self.pid = 0x7FFFFFFF
        self.returncode = None
        self.stdin = self.stdout = self.stderr = None
        self._done = threading.Event()
        self._cancel = threading.Event()
        self._term_code = None
        self._in_fd = in_fd
        self._err_fd = err_fd
        self._lock = threading.Lock()
        self._t = threading.Thread(
            target=self._run,
            args=(manifest, number, ref, fmt, opts, threads),
            daemon=True,
        )
        self._t.start()

    def _run(self, manifest, number, ref, fmt, opts, threads):
        from wgsextract_cli.core.alignment._chunk_groups import (
            SplitCancelled,
            split_groups,
        )
        code, err_text = 0, ""
        fd = self._in_fd
        self._in_fd = None
        try:
            with os.fdopen(fd, "rb") as stream:
                split_groups(
                    manifest, number, ref, fmt, opts, threads,
                    source_stream=stream, cancel_event=self._cancel,
                )
        except SplitCancelled:
            code = -signal.SIGTERM
        except BaseException:
            if not self._cancel.is_set():
                code = 1
                err_text = traceback.format_exc()
        finally:
            if err_text and self._err_fd is not None:
                with suppress(OSError):
                    os.write(self._err_fd, err_text.encode("utf-8", errors="replace"))
            if self._err_fd is not None:
                efd, self._err_fd = self._err_fd, None
                with suppress(OSError):
                    os.close(efd)
            with self._lock:
                if self.returncode is None:
                    self.returncode = (
                        self._term_code
                        if self._cancel.is_set() and self._term_code is not None
                        else code
                    )
            self._done.set()

    def poll(self):
        return self.returncode

    def _internal_poll(self, *_a, **_kw):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        self._t.join()
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.wait(timeout=timeout)
        return None, None

    def terminate(self):
        with self._lock:
            if self.returncode is None and self._term_code is None:
                self._term_code = -signal.SIGTERM
        self._cancel.set()

    def kill(self):
        with self._lock:
            if self.returncode is None:
                self._term_code = -getattr(signal, "SIGKILL", signal.SIGTERM)
        self._cancel.set()


def _hooked_spawn(self, key, command, *, factory=None, **kwargs):
    if (
        os.name == "nt"
        or factory is not None
        or kwargs.get("shell")
        or kwargs.get("executable") is not None
        or kwargs.get("stdout") != subprocess.PIPE
    ):
        return prev_spawn(self, key, command, factory=factory, **kwargs)
    cmd = [os.fspath(p) for p in command]
    if not cmd:
        return prev_spawn(self, key, command, factory=factory, **kwargs)
    cwd = kwargs.get("cwd")
    env = kwargs.get("env")
    path_env = env.get("PATH", "") if isinstance(env, Mapping) else None
    stdin = kwargs.get("stdin")
    if (
        len(cmd) == 9
        and cmd[1:3] == ["-m", "wgsextract_cli.core.alignment._chunk_groups"]
        and (cwd is None or Path(cwd).resolve() == Path.cwd().resolve())
        and stdin is not None
        and not isinstance(stdin, int)
        and callable(getattr(stdin, "fileno", None))
        and _resolve_exe(cmd[0], path_env, cwd) == real_py
    ):
        try:
            opts = json.loads(cmd[6])
            threads, number = int(cmd[7]), int(cmd[8])
            duped = os.dup(int(stdin.fileno()))
        except (OSError, ValueError, TypeError, io.UnsupportedOperation):
            duped = None
        if duped is not None:
            err_fd = None
            se = kwargs.get("stderr")
            if se is not None and not isinstance(se, int) and callable(getattr(se, "fileno", None)):
                with suppress(OSError, ValueError, io.UnsupportedOperation):
                    err_fd = os.dup(int(se.fileno()))
            return _ChunkThread(cmd, duped, err_fd, Path(cmd[3]), number, cmd[4], cmd[5], opts, threads)
    if (
        dict_spec
        and pinned_samtools is not None
        and stdin in (None, subprocess.DEVNULL)
        and len(cmd) == 3
        and cmd[1] == "dict"
        and not cmd[2].startswith("-")
        and _resolve_exe(cmd[0], path_env, cwd) == pinned_samtools
    ):
        base_dir = Path(cwd) if cwd is not None else Path.cwd()
        fa = Path(cmd[2]) if os.path.isabs(cmd[2]) else (base_dir / cmd[2])
        if fa.is_file() and str(fa.resolve()) == dict_spec["fasta"]:
            st = file_stamp(fa.resolve())
            if st is not None and list(st) == dict_spec["stamp"]:
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                se = None if kwargs.get("stderr") == subprocess.STDOUT else kwargs.get("stderr")
                os_, od = _deliver_stream(kwargs.get("stdout"), dict_spec["stdout"], text=text, fallback_stream=None)
                es, ed = _deliver_stream(se, "", text=text, fallback_stream=None)
                return _CompletedProcess(cmd, 0, os_, es, stdout_data=od, stderr_data=ed)
    return prev_spawn(self, key, command, factory=factory, **kwargs)


process_registry.ProcessRegistry.spawn = _hooked_spawn
runpy.run_module("wgsextract_cli.main", run_name="__main__")
"""


def _matching_shim_tools(die: str) -> tuple[str, ...]:
    matched = tuple(
        tool for tool in ("samtools", "minimap2", "sambamba") if tool in die
    )
    return matched or ("samtools", "minimap2", "sambamba")


def _kill_chunked_subprocess_fast(
    tmp_path: Path,
    argv: Sequence[str],
    die: str,
    after: int,
    *,
    cwd: Path | None = None,
    ref_fasta: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ``reads realign`` in a real subprocess with bash kill-9 shims,
    enabling in-process chunk-group splitting and cached tool versions."""
    from tests.prepared_data import cacheable_tool
    from wgsextract_cli.core import dependency_checks

    shim_tools = _matching_shim_tools(die)
    shims, _ = _dying_tools(tmp_path, die, after, tools=shim_tools)
    (tmp_path / "count").unlink(missing_ok=True)
    (tmp_path / "die").write_bytes(b"")

    version_entries: list[dict[str, Any]] = []
    for tool in ("samtools", "minimap2", "sambamba"):
        real_exe = shutil.which(tool)
        if not real_exe:
            continue
        version = dependency_checks.get_tool_version(tool, full_banner=True)
        if not version or version.startswith("Error:"):
            continue
        shim_exe = shims / tool
        target_exe = str(shim_exe) if shim_exe.is_file() else real_exe
        version_entries.append(
            {"cmd_key": [tool, target_exe], "exe": target_exe, "version": version}
        )
        if target_exe != real_exe:
            version_entries.append(
                {"cmd_key": [tool, real_exe], "exe": real_exe, "version": version}
            )

    spec: dict[str, Any] = {"tool_versions": version_entries}
    if ref_fasta is not None:
        resolved_ref = Path(ref_fasta).resolve()
        ref_stamp = file_stamp(resolved_ref)
        if ref_stamp is not None:
            real_samtools = _resolve_command_path("samtools")
            if real_samtools is not None and cacheable_tool(str(real_samtools)):
                st_stamp = file_stamp(real_samtools)
                if st_stamp is not None:
                    dict_out = _cached_samtools_dict(
                        real_samtools, st_stamp, resolved_ref, _DICT_CACHE_DIR
                    )
                    if dict_out is not None:
                        spec["dict"] = {
                            "exe": str(real_samtools),
                            "fasta": str(resolved_ref),
                            "stamp": list(ref_stamp),
                            "stdout": dict_out,
                        }

    spec_file = tmp_path / "_child_cache.json"
    spec_file.write_bytes(json.dumps(spec).encode("utf-8"))

    cli_argv = ["reads", "realign", *argv]
    repo_root = str(Path(__file__).resolve().parents[1])
    existing_pythonpath = os.environ.get("PYTHONPATH")
    pythonpath = (
        f"{repo_root}{os.pathsep}{existing_pythonpath}"
        if existing_pythonpath
        else repo_root
    )
    env = {
        **os.environ,
        "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": pythonpath,
    }
    with subprocess.Popen(
        [sys.executable, "-c", _CHILD_FAST_BOOTSTRAP, str(spec_file), *cli_argv],
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    ) as run:
        (tmp_path / "run.pid").write_bytes(str(run.pid).encode("utf-8"))
        stdout, stderr = run.communicate()
    return subprocess.CompletedProcess(run.args, run.returncode, stdout, stderr)


@pytest.fixture(scope="module")
def killed_chunked_states(ont, tmp_path_factory):
    """Build reusable SIGKILL chunked-realign snapshots once per kill point."""
    if platform.system() == "Windows":
        return {}

    def _build(root: Path) -> None:
        mid_chunk = root / "mid-chunk"
        work_chunk = root / "work-chunk"
        work_chunk.mkdir()
        killed = _kill_chunked_subprocess_fast(
            work_chunk,
            [*_chunked_argv(ont, mid_chunk), "--no-preflight"],
            MAPPING,
            3,
            ref_fasta=ont["ref"],
        )
        assert killed.returncode == -signal.SIGKILL, killed.stderr

        mid_assembly = root / "mid-assembly"
        shutil.copytree(mid_chunk, mid_assembly)
        work_asm = root / "work-asm"
        work_asm.mkdir()
        killed = _kill_chunked_subprocess_fast(
            work_asm,
            [*_chunked_argv(ont, mid_assembly), "--no-preflight"],
            GROUP_SORT,
            2,
            ref_fasta=ont["ref"],
        )
        assert killed.returncode == -signal.SIGKILL, killed.stderr

        mid_index = root / "mid-index"
        shutil.copytree(mid_assembly, mid_index)
        work_idx = root / "work-idx"
        work_idx.mkdir()
        killed = _kill_chunked_subprocess_fast(
            work_idx,
            [*_chunked_argv(ont, mid_index), "--no-preflight"],
            INDEXING,
            1,
            ref_fasta=ont["ref"],
        )
        assert killed.returncode == -signal.SIGKILL, killed.stderr

    entry = _session_cache_entry(
        tmp_path_factory,
        "chunked-realign-killed",
        json.dumps([ont["cram"], ont["ref"], _resume_chunk_size(ont["cram"])]),
        ("mid-chunk", "mid-assembly", "mid-index"),
        _build,
    )
    return {
        (MAPPING, 3): entry / "mid-chunk",
        (GROUP_SORT, 2): entry / "mid-assembly",
        (INDEXING, 1): entry / "mid-index",
    }


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize(
    "die, after",
    [
        # Killed aligning the third chunk: the first two are kept.
        (MAPPING, 3),
        # Killed sorting the second output group, after appending the first.
        (GROUP_SORT, 2),
        # Killed indexing the completed assembly, before publication.
        (INDEXING, 1),
    ],
    ids=["mid-chunk", "mid-assembly", "mid-index"],
)
def test_a_killed_chunked_realign_resumes_with_identical_output(
    tmp_path, ont, clean_chunked_resume, killed_chunked_states, die, after
):
    """#431: a whole-genome ONT realign runs for days, and a run killed in
    its last day started over. Now it resumes at its first unfinished chunk
    or output group, and writes the same alignment."""
    records, idxstats, clean_calls, _ = clean_chunked_resume
    out = tmp_path / "out"
    argv = [*_chunked_argv(ont, out), "--no-preflight"]
    if (die, after) in killed_chunked_states:
        shutil.copytree(killed_chunked_states[(die, after)], out)
    else:
        shims, _ = _dying_tools(tmp_path, die, after)
        killed = _realign_cli(tmp_path, shims, argv, True)
        assert killed.returncode != 0
    workdir = out / "x_aligned.bam.chunks"
    assembly = workdir / "assembly.bam"
    if assembly.is_file() and die != INDEXING:
        with open(assembly, "ab") as handle:
            handle.write(os.urandom(5000))

    resumed, calls = _realign_in_process(argv)
    assert resumed.returncode == 0, resumed.stderr
    assert "Running step align: an earlier run was interrupted" in resumed.stderr
    assert "Resuming the chunked alignment" in resumed.stderr
    # Only the unfinished work runs again; the aligner's index is kept.
    assert not [c for c in calls if " -d " in c and c.startswith("minimap2")]
    redone = [c for c in calls if re.search(die, c)]
    matching = sum(1 for c in clean_calls if re.search(die, c))
    assert len(redone) == matching - (after - 1)
    if die != MAPPING:
        assert not [c for c in calls if re.search(MAPPING, c)]
    bam = str(out / "x_aligned.bam")
    assert _records(bam, ont["ref"]) == records
    assert _idxstats(bam) == idxstats
    assert not workdir.exists()


def _kill_chunked_run(tmp_path, ont, out, die, after):
    shims, _ = _dying_tools(tmp_path, die, after)
    argv = _chunked_argv(ont, out)
    killed = _realign_cli(tmp_path, shims, [*argv, "--no-preflight"], True)
    assert killed.returncode != 0
    return argv


class _Usage(NamedTuple):
    total: float
    used: float
    free: float


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
def test_resuming_needs_only_the_disk_space_left_to_fill(
    tmp_path, ont, clean_chunked_resume, killed_chunked_states, monkeypatch
):
    """#578 review: the preflight asked a resumed run for the whole run's
    space, ignoring the chunks it had kept, so a run killed late on a nearly
    full disk could not resume."""
    out = tmp_path / "out"
    shutil.copytree(killed_chunked_states[(GROUP_SORT, 2)], out)
    argv = _chunked_argv(ont, out)
    kept = sum(f.stat().st_size for f in out.rglob("*.chunks/**/*") if f.is_file())
    assert kept
    fresh = CommandResult(command="reads realign")
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "disk_usage", lambda _path: _Usage(1, 1, 0))
        with collecting(fresh), pytest.raises(WGSExtractError, match="GiB disk on"):
            run_wgsextract(
                "reads", "realign", *argv[:5], str(tmp_path / "fresh"), *argv[6:]
            )
    assert fresh.details
    (needed,) = [d["needed_bytes"] for d in fresh.details["host_requirement"]["disk"]]
    # Too little for a fresh run, enough for the rest of this one.
    free = needed - kept / 2
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage(10 * free, 0, free))
    with pytest.raises(WGSExtractError, match="GiB disk on"):
        run_wgsextract(
            "reads", "realign", *argv[:5], str(tmp_path / "fresh"), *argv[6:]
        )

    run_wgsextract("reads", "realign", *argv)
    assert _records(str(out / "x_aligned.bam"), ont["ref"]) == clean_chunked_resume[0]


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
def test_a_one_pass_rerun_removes_chunks_only_after_explicit_restart(
    tmp_path, ont, killed_chunked_states
):
    """#578 review: rerunning an interrupted chunked realign in one pass
    (--chunk-size 0) left the chunks' files, up to the output's size, in
    <output>.chunks for good."""
    out = tmp_path / "out"
    shutil.copytree(killed_chunked_states[(MAPPING, 3)], out)
    argv = _chunked_argv(ont, out)
    assert (out / "x_aligned.bam.chunks").is_dir()

    with pytest.raises(WGSExtractError, match="completed chunks.*--force"):
        run_wgsextract("reads", "realign", *argv, "--chunk-size", "0", "--no-preflight")
    assert (out / "x_aligned.bam.chunks" / "state.json").is_file()
    run_wgsextract(
        "reads", "realign", *argv, "--chunk-size", "0", "--no-preflight", "--force"
    )
    assert not (out / "x_aligned.bam.chunks").exists()
    _view("quickcheck", str(out / "x_aligned.bam"))


@needs_tools("samtools")
@pytest.mark.parametrize("fmt", ["BAM", "CRAM", "CRAM 3.1"])
def test_spliced_pieces_are_one_valid_file(tmp_path, ont, fmt):
    """Pieces appended one at a time (core.alignment.splice) make the file
    samtools cat would, readable and indexable; a truncated piece is
    refused rather than appended."""
    ref = ont["ref"]
    ext = ".bam" if fmt == "BAM" else ".cram"
    options = ["-O", "BAM"] if fmt == "BAM" else ["-O", "CRAM", "-T", ref]
    if fmt == "CRAM 3.1":
        options += ["--output-fmt-option", "version=3.1"]
    pieces = []
    for number, region in enumerate(["chr1", "chr2", "chr3", "*"]):
        piece = str(tmp_path / f"piece{number}{ext}")
        run_command(["samtools", "view", "--no-PG", *options, "-o", piece,
                     ont["bam"], region])  # fmt: skip
        pieces.append(piece)
    target = str(tmp_path / f"spliced{ext}")
    size = 0
    for piece in pieces:
        size = alignment_splice.append(target, piece, size)
    # An append interrupted midway is cut back to its committed size.
    with open(target, "ab") as handle:
        handle.write(b"half a piece")
    alignment_splice.finish(target, size)

    _view("quickcheck", target)
    _view("index", target)
    concatenated = str(tmp_path / f"cat{ext}")
    _view("cat", "--no-PG", "-o", concatenated, *pieces)
    assert _records(target, ref)[1] == _records(concatenated, ref)[1]
    assert _count_reads(target, ref=ref, region="chr2:150000-160000") == _count_reads(
        ont["bam"], region="chr2:150000-160000"
    )
    truncated = str(tmp_path / f"truncated{ext}")
    with open(pieces[1], "rb") as handle:
        data = handle.read()
    with open(truncated, "wb") as handle:
        handle.write(data[:-10])
    with pytest.raises(alignment_splice.SpliceError, match="truncated"):
        alignment_splice.append(target, truncated, size)


def _samtools_reads_urls():
    path = shutil.which("samtools")
    if path is None:
        return False
    done = subprocess.run([path, "--version"], capture_output=True, encoding="utf-8",
                          errors="replace", check=False)  # fmt: skip
    return "libcurl=yes" in done.stdout


# Windows' samtools is built without libcurl: realign says so (check_url).
needs_url_samtools = pytest.mark.skipif(
    not _samtools_reads_urls(), reason="samtools without http(s) support"
)


@contextlib.contextmanager
def _serving(ont, source, *, etags=True):
    """A server of ``ont[source]`` and its index, with ETags as S3 sends."""
    local = Path(ont[source])
    index = Path(str(local) + (".crai" if source == "cram" else ".bai"))
    files = {local.name: local.read_bytes(), index.name: index.read_bytes()}
    with serving(None, files) as server:
        server.etags = etags
        yield server, local, server.url_for(local.name)


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
@needs_url_samtools
@pytest.mark.parametrize("source", ["bam", "cram"])
def test_a_url_realigns_in_chunks_like_the_local_file(
    tmp_path, ont, whole_realign, source
):
    """#431: the GIAB HG002 ONT CRAM is 104 GB, too big to keep beside its
    realignment on the Mac that runs it. realign now reads it over https by
    range, and resumes a run killed mid-chunk. Without --outdir the output
    goes to the current folder; only the input's index is downloaded there,
    and removed after."""
    work = tmp_path / "work"
    work.mkdir()
    with _serving(ont, source) as (server, local, url):
        size = _chunk_size(str(local))
        argv = ["--input", url, "--ref", ont["ref"], "--threads", "1",
                "--memory", "256M", "--chunk-size", size, "--no-preflight"]  # fmt: skip
        killed = _kill_chunked_subprocess_fast(
            tmp_path,
            argv,
            MAPPING,
            3,
            cwd=work,
            ref_fasta=ont["ref"],
        )
        resumed, _ = _realign_in_process(argv, cwd=work)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert resumed.returncode == 0, resumed.stderr
    assert "Detected ont reads" in resumed.stderr
    assert "Resuming the chunked alignment" in resumed.stderr

    assert _records(str(work / "x_aligned.bam"), ont["ref"]) == whole_realign["BAM"][0]
    manifest = json.loads((work / "manifests/x_aligned.bam.manifest.json").read_text(encoding="utf-8"))  # fmt: skip
    assert [i["path"] for i in manifest["inputs"] if i["role"] == "input"] == [url]
    names = (p.name for p in work.iterdir() if not p.name.startswith((".x_", ".wgse_publish-")))  # fmt: skip
    assert sorted(names) == [
        "manifests", "x_aligned.bam", "x_aligned.bam.bai", "x_aligned.bam.steps.json",
    ]  # fmt: skip


@needs_tools("samtools", "minimap2")
@needs_url_samtools
def test_a_changed_url_is_realigned_and_an_unchanged_one_is_not(tmp_path, ont):
    """#431: the step journal fingerprints a URL by its HEAD (ETag, else
    Last-Modified): a rerun skips an unchanged remote input and redoes a
    changed one."""
    out = tmp_path / "out"
    with _serving(ont, "cram") as (server, local, url):
        _realign(url, ont["ref"], out, "--chunk-size", _two_chunks(str(local)))
        journal = out / "x_aligned.bam.steps.json"
        first = json.loads(journal.read_text(encoding="utf-8"))["steps"]["align"]["run_id"]  # fmt: skip
        _realign(url, ont["ref"], out, "--chunk-size", _two_chunks(str(local)))
        assert json.loads(journal.read_text(encoding="utf-8"))["steps"]["align"]["run_id"] == first  # fmt: skip

        fewer = tmp_path / "fewer.cram"
        run_command(["samtools", "view", "-C", "-T", ont["ref"], "-o", fewer,
                     str(local), "chr2"])  # fmt: skip
        run_command(["samtools", "index", fewer])
        server.files.update(
            {local.name: fewer.read_bytes(),
             local.name + ".crai": Path(f"{fewer}.crai").read_bytes()}
        )  # fmt: skip
        _realign(url, ont["ref"], out, "--chunk-size", "0")
    assert json.loads(journal.read_text(encoding="utf-8"))["steps"]["align"]["run_id"] != first  # fmt: skip
    chroms = {
        r.split("\t")[2]
        for r in _records(str(out / "x_aligned.bam"), ont["ref"])[1].splitlines()
    }
    assert chroms <= {"chr2", "*"}


@needs_tools("samtools", "minimap2")
@needs_url_samtools
def test_a_url_without_etag_or_date_is_never_assumed_unchanged(
    tmp_path, ont, small_ont_cram
):
    """#580 review: without a validator a URL was known by its size alone, so
    a file replaced by one of the same length was skipped as done."""
    out = tmp_path / "out"
    cram = tmp_path / "x.cram"
    shutil.copy2(small_ont_cram, cram)
    shutil.copy2(f"{small_ont_cram}.crai", f"{cram}.crai")
    small = {"cram": str(cram)}
    with _serving(small, "cram", etags=False) as (_, local, url):
        _realign(url, ont["ref"], out, "--chunk-size", "0")
        journal = out / "x_aligned.bam.steps.json"
        first = json.loads(journal.read_text(encoding="utf-8"))["steps"]["align"]["run_id"]  # fmt: skip
        _realign(url, ont["ref"], out, "--chunk-size", "0")
    assert json.loads(journal.read_text(encoding="utf-8"))["steps"]["align"]["run_id"] != first  # fmt: skip


@needs_tools("samtools", "minimap2")
@needs_url_samtools
@pytest.mark.parametrize("status", [404, 500])
def test_only_a_missing_index_makes_a_url_align_in_one_pass(tmp_path, ont, status):
    """#580 review: any failure fetching the index (a timeout, a 5xx) fell
    back to one pass, losing the chunks' resume for a whole genome. Only a
    missing index (404, or S3's 403) does; other failures stop the run."""
    out = tmp_path / "out"
    with _serving(ont, "cram") as (server, local, url):
        server.statuses[local.name + ".crai"] = status
        size = _chunk_size(str(local))
        if status == 500:
            with pytest.raises(WGSExtractError, match="Can't download"):
                _realign(url, ont["ref"], out, "--chunk-size", size)
            return
        _realign(url, ont["ref"], out, "--chunk-size", size)
    reads = _count_reads(str(out / "x_aligned.bam"), exclude_flag=0x900)
    assert reads == _count_reads(ont["bam"], exclude_flag=0x900)
    assert not (out / "x_aligned.bam.chunks").exists()


@needs_tools("samtools")
@pytest.mark.parametrize(
    "suffix", ["?X-Amz-Signature=abc", "#part"], ids=["query", "fragment"]
)
def test_a_url_with_a_query_or_credentials_is_refused(tmp_path, ont, suffix):
    """#580 review: a signed URL's token would reach the manifest and
    journal, and its query hid the file's format; only public URLs are
    read."""
    with _serving(ont, "cram") as (_, _local, url):
        for address in (url + suffix, url.replace("://", "://user:pw@")):
            with pytest.raises(UsageError, match="public http"):
                run_wgsextract("reads", "realign", "--input", address, "--ref", ont["ref"],
                               "--outdir", str(tmp_path / "out"))  # fmt: skip
    assert not (tmp_path / "out").exists()


@needs_tools("samtools")
@needs_url_samtools
def test_a_url_of_short_reads_is_refused(tmp_path, ont):
    """#431: only long reads stream from a URL; short-read realign extracts
    and collates its input, which needs a local file."""
    with (
        _serving(ont, "bam") as (_, _local, url),
        pytest.raises(UsageError, match="ONT and PacBio"),
    ):
        run_wgsextract(
            "reads", "realign", "--input", url, "--ref", ont["ref"],
            "--outdir", str(tmp_path), "--platform", "illumina",
        )  # fmt: skip
    assert list(tmp_path.iterdir()) == []


SECRET = "SECRETSIG"


def _secret_urls(url):
    return [f"{url}?X-Amz-Signature={SECRET}",
            url.replace("://", f"://user:{SECRET}@")]  # fmt: skip


def _files_mentioning(directory, text):
    return [
        str(path)
        for path in Path(directory).rglob("*")
        if path.is_file() and text.encode() in path.read_bytes()
    ]


@needs_tools("samtools")
def test_a_signed_url_leaks_its_token_nowhere(tmp_path, ont):
    """#580 review: the CLI recorded a signed URL as the run's input before
    refusing it, so its token reached --json, the result file and the last
    run's state; a URL with credentials printed them in "Can't reach". The
    URL is now refused before anything records it."""
    from wgsextract_cli import api
    from wgsextract_cli.api._runtime import CommandFailed
    from wgsextract_cli.core.last_run import state_directory

    with _serving(ont, "cram") as (_, _local, url):
        for address in _secret_urls(url):
            result_file = tmp_path / "result.json"
            returncode, out_text, err_text = run_cli_in_process(
                [
                    "--json",
                    "--result-file",
                    str(result_file),
                    "reads",
                    "realign",
                    "--input",
                    address,
                    "--ref",
                    ont["ref"],
                    "--outdir",
                    str(tmp_path / "out"),
                ],
                cwd=tmp_path,
            )
            assert returncode != 0
            assert "public http" in out_text + err_text
            assert SECRET not in out_text + err_text
            assert result_file.is_file()

            params = api.ReadsRealignParams(input=address, ref=Path(ont["ref"]),
                                       outdir=tmp_path / "out")  # fmt: skip
            with pytest.raises(CommandFailed, match="public http") as failed:
                api.reads.realign(params)
            assert SECRET not in failed.value.result.to_json()
    assert _files_mentioning(tmp_path, SECRET) == []
    assert _files_mentioning(state_directory(), SECRET) == []


@needs_tools("samtools")
@needs_url_samtools
@pytest.mark.parametrize(
    "url",
    ["http://[::1]:9/x.cram", "http://127.0.0.1:99999/x.cram", "http://h:abc/x.cram"],
    ids=["ipv6", "port-out-of-range", "port-not-a-number"],
)
def test_an_unreachable_url_is_named_as_written(tmp_path, ont, url):
    """#580 review: the URL shown in records and errors was rebuilt from its
    host and port, dropping an IPv6 host's brackets, and a malformed port
    escaped as a bare ValueError instead of "Can't reach"."""
    with pytest.raises(WGSExtractError) as error:
        run_wgsextract("reads", "realign", "--input", url, "--ref", ont["ref"],
                       "--outdir", str(tmp_path / "out"))  # fmt: skip
    assert f"Can't reach {url}" in str(error.value)


_FAKE_WGSE_MINIMAP2_SH = """\
#!/usr/bin/env bash
if [ "${{1:-}}" = "capabilities" ]; then
  printf '%s\\n' {capabilities}
  exit 0
fi
gpu=0
if [ "${{1:-}}" = "--backend" ] && [ "${{2:-}}" = "auto" ]; then
  gpu=1
  shift 2
fi
# Logs each chunk's mapping (minimap2 reading the chunk from stdin), and dies
# on the third while the die file exists.
if [ "${{@: -1}}" = "-" ]; then
  if [ "$gpu" = "1" ]; then
    echo gpu >> {log}
  else
    echo cpu >> {log}
  fi
  if [ -f {die} ] && [ "$(wc -w < {log})" -eq 3 ]; then
    exit 1
  fi
fi
exec {real} "$@"
"""


@pytest.mark.skipif(platform.system() == "Windows", reason="Python PATH shims")
@needs_tools("samtools", "minimap2")
def test_a_resumed_chunked_realign_keeps_chunks_when_the_gpu_comes_back(
    tmp_path, ont, clean_chunked_resume, monkeypatch
):
    """#752 review: wgse-minimap2 --backend auto writes the CPU's records, so
    a GPU that was busy when the run was killed and is free when it resumes
    (or the reverse) must not discard the finished chunks."""
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.core import native_aligners

    monkeypatch.setattr(
        native_aligners,
        "platform",
        type("P", (), {"system": lambda: "Linux", "machine": lambda: "x86_64"}),
    )
    # #768: on a busy CI runner the GPU backend's extra 1 GiB didn't fit the
    # RAM then free, so the resume rightly ran on the CPU. Fix free RAM so the
    # test checks chunk reuse, not the runner's load.
    monkeypatch.setattr(backends, "available_memory", lambda: 64 * GIB)
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    die, log = tmp_path / "die", tmp_path / "mappings.log"
    real_minimap2 = shutil.which("minimap2")
    assert real_minimap2 is not None

    def install(cuda: bool) -> None:
        capabilities = {
            "schema_version": 1, "version": "0.4.0", "engine": "minimap2",
            "engine_version": "2.31-r1302", "qualified": False,
            "metal_available": False, "metal_hardware_supported": False,
            "cuda_available": cuda, "cuda_hardware_supported": cuda,
            "cpu_available": True,
        }  # fmt: skip
        script = bindir / "wgse-minimap2"
        script.write_bytes(
            _FAKE_WGSE_MINIMAP2_SH.format(
                capabilities=shlex.quote(json.dumps(capabilities)),
                die=shlex.quote(str(die)),
                log=shlex.quote(str(log)),
                real=shlex.quote(real_minimap2),
            ).encode("utf-8")
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)

    def realign_to(out: str) -> list[str]:
        log.unlink(missing_ok=True)
        try:
            _realign(ont["cram"], ont["ref"], tmp_path / out, *chunks)
        finally:
            mappings = log.read_text(encoding="utf-8").split() if log.exists() else []
        return mappings

    clean_records, _, clean_calls, _ = clean_chunked_resume
    expected_chunks = sum(1 for c in clean_calls if re.search(MAPPING, c))
    chunks = ("--chunk-size", _resume_chunk_size(ont["cram"]))
    install(cuda=False)
    die.write_text("", encoding="utf-8")
    with pytest.raises(WGSExtractError):
        realign_to("out")
    die.unlink()
    install(cuda=True)

    resumed = realign_to("out")

    # The two finished chunks are kept; the rest are mapped on the GPU.
    assert resumed == ["gpu"] * (expected_chunks - 2)
    bam = str(tmp_path / "out/x_aligned.bam")
    assert _records(bam, ont["ref"]) == clean_records


def test_cli15_chunk_group_output_uses_level1_bam_intermediates_for_cram_profiles(
    tmp_path: Path, ont: dict[str, Any]
) -> None:
    from wgsextract_cli.core.alignment._chunk_groups import (
        binary_group_splitter_available,
        chunk_group_output,
    )

    output = chunk_group_output(
        tmp_path,
        [["chr1"], ["chr2", "*"]],
        ont["ref"],
        "CRAM",
        "archive",
        "2",
        None,
    )
    assert output.options == ["-O", "BAM", "--output-fmt-option", "level=1"]
    if binary_group_splitter_available():
        assert output.splitter[-3:] == ["BAM", '["level=1"]', "2"]
    else:
        assert output.splitter == []


@needs_tools("minimap2", "samtools")
def test_cli15_chunked_realign_fallback_preserves_reads_with_library_rg(
    tmp_path: Path,
    ont: dict[str, Any],
    whole_realign: dict[str, tuple[tuple[list[str], str], str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the binary splitter is unavailable (e.g. Windows), the `samtools view`
    fallback writes level-1 BAM groups without `-l 1` library filtering, preserving
    every read whose `@RG` library name is not `1`."""
    from wgsextract_cli.core.alignment import _chunk_groups

    monkeypatch.setattr(_chunk_groups, "binary_group_splitter_available", lambda: False)
    out = tmp_path / "out"
    _realign(
        ont["bam"],
        ont["ref"],
        out,
        "--format",
        "BAM",
        "--chunk-size",
        _two_chunks(ont["bam"]),
    )

    aligned = str(out / "x_aligned.bam")
    header, recs = _records(aligned, ont["ref"])
    (expected_header, expected_recs), _ = whole_realign["BAM"]
    rg_lines = [line for line in header if line.startswith("@RG\t")]
    assert rg_lines and all(
        "\tLB:" in line and "\tLB:1\t" not in f"{line}\t" for line in rg_lines
    )
    assert header == expected_header
    assert recs == expected_recs
    assert _count_reads(aligned, ref=ont["ref"]) > 200


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("chunked", [False, True])
def test_realign_saved_minimap2_index_matches_private_mapping(
    tmp_path, ont, chunked, monkeypatch
):
    from wgsextract_cli import api

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    ref = tmp_path / "target.fa"
    shutil.copyfile(ont["ref"], ref)
    run_command(["samtools", "faidx", ref])
    source = ont["bam"]
    size = _two_chunks(source) if chunked else "0"

    def mapped(folder):
        _realign(
            source,
            ref,
            folder,
            "--chunk-size",
            size,
            "--format",
            "BAM",
            "--native-aligners",
            "off",
        )
        lines = _view("view", "-h", "--no-PG", folder / "x_aligned.bam").splitlines()
        return [line for line in lines if not line.startswith("@PG")], [
            line for line in lines if line.startswith("@PG")
        ]

    expected, original_programs = mapped(tmp_path / "control")
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    index = Path(f"{ref}.map-ont.mmi")
    digest = hashlib.sha256(index.read_bytes()).digest()
    assert mapped(tmp_path / "control") == (expected, original_programs)
    observed, programs = mapped(tmp_path / "saved")
    assert observed == expected
    assert f" {index} -" in "\n".join(programs)
    assert hashlib.sha256(index.read_bytes()).digest() == digest
    index.unlink()
    assert mapped(tmp_path / "saved") == (observed, programs)


@needs_tools("samtools", "minimap2")
def test_chunked_late_index_loss_checks_disk_again(tmp_path, ont, monkeypatch):
    from wgsextract_cli import api
    from wgsextract_cli.commands.reads import align

    target = tmp_path / "target.fa"
    shutil.copyfile(ont["ref"], target)
    api.ref.index(api.RefIndexParams(ref=target, aligner="minimap2", preset="map-ont"))
    index = Path(f"{target}.map-ont.mmi")
    mapper = align.align_minimap2

    def lose_saved(job, **kwargs):
        index.unlink()
        usage = shutil.disk_usage(tmp_path)._replace(free=0)
        monkeypatch.setattr(shutil, "disk_usage", lambda p: usage)
        mapper(job, **kwargs)

    monkeypatch.setattr(align, "align_minimap2", lose_saved)
    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        ref=target,
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path / "out",
        chunk_size=_two_chunks(ont["bam"]),
        threads=1,
        memory="64M",
        format="BAM",
        native_aligners="off",
    )
    with pytest.raises(api.CommandFailed, match="disk space.*private minimap2 index"):
        api.reads.realign(params)
    assert not (tmp_path / "out/x_aligned.bam").exists()


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("chunked", [False, True])
def test_saved_ont_realign_bounds_batches_only_when_memory_is_short(
    tmp_path, ont, monkeypatch, chunked
):
    from wgsextract_cli import api
    from wgsextract_cli.core.alignment import memory

    ref = tmp_path / "ref.fa"
    shutil.copyfile(ont["ref"], ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    monkeypatch.setattr(
        memory, "windows_commit_limits", lambda: memory.WindowsCommitLimits(None)
    )

    def mapped(gib):
        monkeypatch.setattr(memory, "available_memory", lambda: gib * GIB)
        folder = tmp_path / str(gib)
        api.reads.realign(
            api.ReadsRealignParams(
                input=Path(ont["bam"]),
                ref=ref,
                platform="ont",
                aligner="minimap2",
                outdir=folder,
                chunk_size=_two_chunks(ont["bam"]) if chunked else "0",
                threads=1,
                memory="64M",
                format="BAM",
                native_aligners="off",
            )
        )
        output = folder / "x_aligned.bam"
        return _view("view", output), _view("view", "-H", "--no-PG", output)

    expected, normal = mapped(13)
    observed, bounded = mapped(12)
    assert observed == expected
    assert "-K 10M" not in normal and "--cap-kalloc" not in normal
    assert "-K 10M --cap-kalloc 100M" in bounded


@needs_tools("samtools", "minimap2")
def test_upstream_ont_resume_keeps_small_batches_after_native_install(
    tmp_path, ont, monkeypatch
):
    from wgsextract_cli import api
    from wgsextract_cli.commands.alignment import backends
    from wgsextract_cli.core import chunked_alignment
    from wgsextract_cli.core.alignment import memory
    from wgsextract_cli.core.native_aligners import NativeAligner

    ref = tmp_path / "ref.fa"
    shutil.copyfile(ont["ref"], ref)
    api.ref.index(api.RefIndexParams(ref=ref, aligner="minimap2", preset="map-ont"))
    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        ref=ref,
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path / "out",
        chunk_size=_two_chunks(ont["bam"]),
        threads=1,
        memory="64M",
        format="BAM",
    )
    installed = None
    run = chunked_alignment.run_pipeline
    mapped = []

    def interrupt(stages, **kwargs):
        if kwargs["description"].startswith("Alignment of chunk"):
            if mapped and not installed:
                raise WGSExtractError("interrupted before the second chunk")
            mapped.append(stages[2])
        run(stages, **kwargs)

    monkeypatch.setattr(memory, "available_memory", lambda: 9 * GIB)
    monkeypatch.setattr(chunked_alignment, "run_pipeline", interrupt)
    monkeypatch.setattr(
        backends,
        "find_native_aligner",
        lambda tool, mode, **kwargs: None if mode == "off" else installed,
    )
    with pytest.raises(api.CommandFailed, match="interrupted before the second chunk"):
        api.reads.realign(params)
    installed = NativeAligner(
        "minimap2",
        "wgse-minimap2",
        "wgse-minimap2",
        "wgse-minimap2",
        "0.4.1",
        "2.31-r1302",
        False,
    )
    api.reads.realign(params)
    assert len(mapped) >= 2
    assert all(cmd[0] == "minimap2" and "-K" in cmd for cmd in mapped)
    assert all(cmd[cmd.index("-K") + 1] == "10M" for cmd in mapped)


@needs_tools("samtools", "minimap2")
def test_fastq_realign_loads_saved_index_with_too_little_ram_to_build(
    tmp_path: Path, ont: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from wgsextract_cli import api
    from wgsextract_cli.core.alignment import memory

    target = tmp_path / "target.fa"
    shutil.copyfile(ont["ref"], target)
    reads = tmp_path / "reads.fastq"
    reads.write_bytes(b"@one\nACGT\n+\nIIII\n")
    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        r1=reads,
        ref=target,
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path / "out",
        threads=1,
        memory="64M",
        format="BAM",
        native_aligners="off",
    )
    api.ref.index(api.RefIndexParams(ref=target, aligner="minimap2", preset="map-ont"))
    # Size the tiny real index like hs38: 12 GB fits loading but not building.
    monkeypatch.setattr(memory, "reference_bases", lambda _: 3_099_922_541)
    monkeypatch.setattr(memory, "total_memory", lambda: 12_000_000_000)
    monkeypatch.setattr(memory, "available_memory", lambda: 12_000_000_000)
    report = api.reads.realign(replace(params, no_preflight=True))
    assert report.details is not None
    requirement = report.details["host_requirement"]
    assert isinstance(requirement, dict)
    assert requirement["memory_floor_bytes"] < 12_000_000_000
    result = api.reads.realign(replace(params, restart=True))
    index = result.provenance.params["minimap2_index"]
    assert isinstance(index, dict) and index["path"] == f"{target}.map-ont.mmi"
    Path(f"{target}.map-ont.mmi").unlink()
    with pytest.raises(api.CommandFailed, match="at least .* RAM"):
        api.reads.realign(replace(params, restart=True))


@needs_tools("samtools", "minimap2")
@needs_url_samtools
def test_remote_realign_resolves_saved_index_before_memory_check(
    tmp_path, ont, monkeypatch
):
    from types import SimpleNamespace

    from wgsextract_cli import api
    from wgsextract_cli.commands.alignment import preparation as align_prep
    from wgsextract_cli.commands.realignment import (
        preparation as realign_prep,
    )
    from wgsextract_cli.commands.realignment import (
        resources,
    )

    target = tmp_path / "target.fa"
    shutil.copyfile(ont["ref"], target)
    api.ref.index(api.RefIndexParams(ref=target, aligner="minimap2", preset="map-ont"))
    for module in (align_prep, realign_prep):
        monkeypatch.setattr(module, "resolve_reference", lambda *args: str(target))

    def budget(*args, saved_index, **kwargs):
        return SimpleNamespace(total=123456 if saved_index else 999999)

    monkeypatch.setattr(resources, "estimate_mapping_memory", budget)
    monkeypatch.setattr(
        resources,
        "least_mapping_memory",
        lambda *args, **kwargs: budget(*args, **kwargs).total,
    )
    with _serving(ont, "bam") as (_server, _local, url):
        params = api.ReadsRealignParams(
            input=url,
            platform="ont",
            aligner="minimap2",
            outdir=tmp_path / "out",
            chunk_size="0",
            threads=1,
            memory="64M",
            format="BAM",
            native_aligners="off",
        )
        result = api.reads.realign(params)
    assert result.details["host_requirement"]["memory_bytes"] == 123456
    assert result.provenance.params["minimap2_index"]["path"] == f"{target}.map-ont.mmi"


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("chunked", [True, False])
def test_legacy_workdir_survives_default_realign(tmp_path, ont, chunked):
    from dataclasses import replace

    from wgsextract_cli import api

    workdir = tmp_path / "x_aligned.bam.chunks"
    workdir.mkdir()
    state = workdir / "state.json"
    old = {
        "schema": "wgsextract.chunked-alignment/3",
        "chunks": {"0": []},
        "merged": [],
    }
    state.write_text(json.dumps(old), encoding="utf-8")
    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        ref=Path(ont["ref"]),
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path,
        chunk_size=_two_chunks(ont["bam"]) if chunked else "0",
        threads=1,
        memory="64M",
        format="BAM",
        native_aligners="off",
    )
    with pytest.raises(
        api.CommandFailed, match="1 completed chunk.*--force.*Rerun all steps"
    ):
        api.reads.realign(params)
    assert json.loads(state.read_text(encoding="utf-8")) == old
    api.reads.realign(replace(params, restart=True))
    assert not workdir.exists()


@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("short", [False, True])
def test_realign_retries_damaged_saved_index_with_private_copy(
    tmp_path, ont, monkeypatch, short
):
    from wgsextract_cli import api
    from wgsextract_cli.core import chunked_alignment

    target = tmp_path / "target.fa"
    shutil.copyfile(ont["ref"], target)
    api.ref.index(api.RefIndexParams(ref=target, aligner="minimap2", preset="map-ont"))
    index = Path(f"{target}.map-ont.mmi")
    run = chunked_alignment.run_pipeline
    targets = []

    def change(stages, **kwargs):
        run(stages, **kwargs)
        if kwargs["description"].startswith("Alignment of chunk"):
            targets.append(Path(stages[2][-2]))
            if len(targets) == 2:
                from wgsextract_cli.core.alignment.memory import reference_bases
                from wgsextract_cli.core.results import current_result

                index.write_bytes(b"changed")
                # The first chunk's group files are on disk. Leave exactly the
                # remaining budget, including the private MMI, or one byte less.
                work = tmp_path / "out/x_aligned.bam.chunks"
                completed = sum(
                    f.stat().st_size for f in work.glob("group-*/chunk-00000.bam")
                )
                assert completed > 0
                [demand] = current_result().details["host_requirement"]["disk"]
                extra = chunked_alignment.private_index_bytes(
                    reference_bases(str(target))
                )
                free = demand["needed_bytes"] + extra - completed - int(short)
                monkeypatch.setattr(
                    shutil, "disk_usage", lambda p: _Usage(10 * free, 0, free)
                )

    monkeypatch.setattr(chunked_alignment, "run_pipeline", change)
    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        ref=target,
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path / "out",
        chunk_size=_two_chunks(ont["bam"]),
        threads=1,
        memory="64M",
        format="BAM",
        native_aligners="off",
    )
    if short:
        with pytest.raises(
            api.CommandFailed, match="disk space.*private minimap2 index"
        ):
            api.reads.realign(params)
        assert targets == [index, index]
        return
    result = api.reads.realign(params)
    forms = result.provenance.params["minimap2_chunk_indexes"]
    assert forms == ["saved"] + ["private"] * (len(targets) - 2)
    assert targets[:2] == [index, index]
    assert len(targets) >= 3
    assert set(targets[2:]) == {tmp_path / "out/x_aligned.bam.chunks/reference.mmi"}
    assert index.read_bytes() == b"changed"


@needs_tools("samtools", "minimap2")
def test_completed_realign_journal_precedes_old_workspace(tmp_path, ont):
    from wgsextract_cli import api

    params = api.ReadsRealignParams(
        input=Path(ont["bam"]),
        ref=Path(ont["ref"]),
        platform="ont",
        aligner="minimap2",
        outdir=tmp_path,
        chunk_size="0",
        threads=1,
        memory="64M",
        format="BAM",
        native_aligners="off",
    )
    api.reads.realign(params)
    # v0.17.2 could stop after journal completion but before cleanup.
    work = tmp_path / "x_aligned.bam.chunks"
    work.mkdir()
    (work / "state.json").write_text(
        json.dumps(
            {
                "schema": "wgsextract.chunked-alignment/3",
                "done": True,
                "chunks": {"0": []},
            }
        ),
        encoding="utf-8",
    )
    result = api.reads.realign(params)
    assert result.metrics["steps_skipped"] == 2
    assert result.metrics["steps_run"] == 0
    assert not work.exists()


@pytest.mark.skipif(platform.system() == "Windows", reason="bash PATH shims")
@needs_tools("samtools", "minimap2")
@pytest.mark.parametrize("one_pass", [True, False])
def test_force_step_align_restarts_interrupted_chunks(
    tmp_path, ont, killed_chunked_states, one_pass
):
    out = tmp_path / "out"
    shutil.copytree(killed_chunked_states[(MAPPING, 3)], out)
    argv = _chunked_argv(ont, out)
    if one_pass:
        argv.extend(["--chunk-size", "0"])
    run_wgsextract("reads", "realign", *argv, "--no-preflight", "--force-step", "align")
    assert not (out / "x_aligned.bam.chunks").exists()
    _view("quickcheck", str(out / "x_aligned.bam"))


def test_crai_rejects_truncated_mapped_row(tmp_path):
    from wgsextract_cli.core.alignment._chunk_index import crai_segments, crai_unplaced
    from wgsextract_cli.core.utils import WGSExtractError

    path = tmp_path / "input.crai"
    path.write_text("0\t1\t100\t80\t0\n")
    for read in (
        lambda: crai_segments(str(path), ["1"]),
        lambda: crai_unplaced(str(path)),
    ):
        with pytest.raises(WGSExtractError, match="CRAI"):
            read()
