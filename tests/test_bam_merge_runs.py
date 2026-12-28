"""``reads merge`` of several flow-cell runs of one sample (#339)."""

import array
import io
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import needs_tools, sam_to_bam
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.commands.reads._merge import _check_read_groups
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

_pysam: Any
try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")
needs_samtools = needs_tools("samtools")

_PYSAM_LOCK = threading.Lock()
_BGZF_EOF = (
    b"\x1f\x8b\x08\x04\x00\x00\x00\x00\x00\xff\x06\x00BC\x02\x00\x1b\x00"
    b"\x03\x00\x00\x00\x00\x00\x00\x00\x00\x00"
)
_RUN_BYTES_CACHE: dict[tuple[object, ...], tuple[bytes, bytes]] = {}

_GENOME = {
    name: "".join(random.Random(name).choices("ACGT", k=2000))
    for name in ("chr1", "chr2")
}
_CONTIG_ORDER = {name: idx for idx, name in enumerate(_GENOME)}
_SQ = tuple(f"@SQ\tSN:{name}\tLN:{len(seq)}" for name, seq in _GENOME.items())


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


def _run_pysam_samtools_query(
    cmd: list[str], *, samtools_path: Path | None, has_env: bool
) -> tuple[int, str, str] | None:
    if _pysam is None or len(cmd) < 2:
        return None
    args = cmd[1:]
    if args == ["--version"] or not _matches_pre_resolved(
        cmd[0], samtools_path, has_env=has_env
    ):
        return None

    # samtools view -H --no-PG [-T <ref> | --reference <ref>] <path>
    if args[0] == "view":
        rest = args[1:]
        ref: str | None = None
        target: str | None = None
        saw_h = False
        saw_no_pg = False
        idx = 0
        valid = True
        while idx < len(rest):
            tok = rest[idx]
            if tok == "-H":
                saw_h = True
                idx += 1
            elif tok == "--no-PG":
                saw_no_pg = True
                idx += 1
            elif tok in ("-T", "--reference") and idx + 1 < len(rest):
                ref = rest[idx + 1]
                idx += 2
            elif not tok.startswith("-") and target is None and idx == len(rest) - 1:
                target = tok
                idx += 1
            else:
                valid = False
                break
        if (
            valid
            and saw_h
            and saw_no_pg
            and target
            and target != "-"
            and target.lower().endswith((".bam", ".cram"))
            and Path(target).is_file()
        ):
            mode = "rc" if target.lower().endswith(".cram") else "rb"
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(
                        target, mode, reference_filename=ref
                    ) as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    # samtools idxstats <bam_path>
    if len(args) == 2 and args[0] == "idxstats":
        target = args[1]
        if (
            target.lower().endswith(".bam")
            and Path(target).is_file()
            and (
                Path(f"{target}.bai").is_file()
                or Path(target).with_suffix(".bai").is_file()
            )
        ):
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb") as af:
                        rows = [
                            f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                            for s in af.get_index_statistics()
                        ]
                        rows.append(f"*\t0\t0\t{af.nocoordinate}\n")
                        return (0, "".join(rows), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    # samtools quickcheck [-v] <bam_path>
    if args[0] == "quickcheck" and (
        (len(args) == 2 and not args[1].startswith("-"))
        or (len(args) == 3 and args[1] == "-v" and not args[2].startswith("-"))
    ):
        target = args[-1]
        target_path = Path(target)
        if target.lower().endswith(".bam") and target_path.is_file():
            try:
                size = target_path.stat().st_size
                if size >= len(_BGZF_EOF):
                    with target_path.open("rb") as raw:
                        raw.seek(-len(_BGZF_EOF), os.SEEK_END)
                        has_eof = raw.read(len(_BGZF_EOF)) == _BGZF_EOF
                    if has_eof:
                        with _PYSAM_LOCK:
                            prev = _pysam.set_verbosity(0)
                            try:
                                with _pysam.AlignmentFile(target, "rb") as af:
                                    _ = af.header.references
                                return (0, "", "")
                            except (OSError, ValueError):
                                return None
                            finally:
                                _pysam.set_verbosity(prev)
            except OSError:
                return None

    return None


@pytest.fixture(autouse=True)
def _fast_samtools_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or not mod_name.startswith("wgsextract_cli"):
            continue
        for attr, value in list(vars(mod).items()):
            if value is real_terminate:
                monkeypatch.setattr(mod, attr, _safe_terminate)

    samtools_path = _pre_resolved_tool("samtools")
    if _pysam is None or samtools_path is None:
        return

    prev_spawn = process_registry.ProcessRegistry.spawn

    def _safe_spawn(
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
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if same_cwd and compatible_stdin:
            result = _run_pysam_samtools_query(
                cmd_list,
                samtools_path=samtools_path,
                has_env=kwargs.get("env") is not None,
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

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


def _write_indexed_fasta_direct(path: Path, seqs: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = 0
    fai_lines: list[str] = []
    with path.open("wb") as stream:
        for name, seq in seqs.items():
            header = f">{name}\n".encode()
            body = seq.encode("ascii")
            stream.write(header)
            offset += len(header)
            fai_lines.append(
                f"{name}\t{len(body)}\t{offset}\t{len(body)}\t{len(body) + 1}\n"
            )
            stream.write(body)
            stream.write(b"\n")
            offset += len(body) + 1
    Path(f"{path}.fai").write_text("".join(fai_lines), encoding="utf-8")
    return path


def _view(path: Path | str, *args: str) -> list[str]:
    samtools = get_tool_path("samtools")
    out = run_command([samtools, "view", *args, str(path)], capture_output=True)
    return out.stdout.splitlines()


def _parse_header_record(line: str) -> dict[str, Any]:
    fields: dict[str, Any] = dict(f.split(":", 1) for f in line.split("\t")[1:])
    if "LN" in fields:
        fields["LN"] = int(fields["LN"])
    return fields


def _run(
    path: Path,
    seed: int,
    *,
    rg: str = "",
    mods: bool = True,
    names: list[str] | None = None,
    flag: int = 0,
    tag_reads: bool = True,
    sq: Sequence[str] = _SQ,
    length: int = 100,
    extra_rgs: Sequence[str] = (),
) -> Path:
    """An ONT-like run: 40 reads of ``length`` bp, UUID names, MM/ML tags unless
    ``mods`` is false, and an RG tag naming ``rg`` unless ``tag_reads`` is."""
    key = (
        seed,
        rg,
        mods,
        tuple(names) if names is not None else None,
        flag,
        tag_reads,
        tuple(sq),
        length,
        tuple(extra_rgs),
    )
    cached = _RUN_BYTES_CACHE.get(key)
    if cached is not None:
        bam_bytes, bai_bytes = cached
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bam_bytes)
        Path(f"{path}.bai").write_bytes(bai_bytes)
        return path

    rng = random.Random(seed)
    rg_lines = [*([] if not rg else [rg]), *extra_rgs]
    rg_id = rg.split("\t")[1][3:] if rg and tag_reads else None
    raw_reads: list[tuple[int, int, str, str]] = []
    contigs = list(_GENOME)
    for i in range(40):
        contig = rng.choice(contigs)
        pos = rng.randrange(1, 2001 - length)
        seq = _GENOME[contig][pos - 1 : pos - 1 + length]
        name = names[i] if names else str(uuid.UUID(int=rng.getrandbits(128)))
        raw_reads.append((_CONTIG_ORDER[contig], pos, name, seq))

    if _pysam is not None:
        header: dict[str, Any] = {
            "HD": {"VN": "1.6", "SO": "coordinate"},
            "SQ": [_parse_header_record(line) for line in sq],
        }
        if rg_lines:
            header["RG"] = [_parse_header_record(line) for line in rg_lines]
        raw_reads.sort(key=lambda item: (item[0], item[1]))
        quals = _pysam.qualitystring_to_array("I" * length)
        cigar = [(0, length)]
        ml_tag = array.array("B", [200])
        path.parent.mkdir(parents=True, exist_ok=True)
        with _PYSAM_LOCK:
            with tempfile.TemporaryDirectory(dir=path.parent) as stage:
                staged_bam = Path(stage) / "run.bam"
                with _pysam.AlignmentFile(str(staged_bam), "wb", header=header) as out:
                    for contig_idx, pos, name, seq in raw_reads:
                        seg = _pysam.AlignedSegment(out.header)
                        seg.query_name = name
                        seg.flag = flag
                        seg.reference_id = contig_idx
                        seg.reference_start = pos - 1
                        seg.mapping_quality = 60
                        seg.cigartuples = cigar
                        seg.next_reference_id = -1
                        seg.next_reference_start = -1
                        seg.template_length = 0
                        seg.query_sequence = seq
                        seg.query_qualities = quals
                        if mods:
                            seg.set_tag("MM", "C+m?,0;")
                            seg.set_tag("ML", ml_tag)
                        if rg_id is not None:
                            seg.set_tag("RG", rg_id)
                        out.write(seg)
                _pysam.index(str(staged_bam))
                bam_bytes = staged_bam.read_bytes()
                bai_bytes = Path(f"{staged_bam}.bai").read_bytes()
        _RUN_BYTES_CACHE[key] = (bam_bytes, bai_bytes)
        path.write_bytes(bam_bytes)
        Path(f"{path}.bai").write_bytes(bai_bytes)
        return path

    lines = ["@HD\tVN:1.6\tSO:coordinate", *sq, *rg_lines]
    rg_tag = f"\tRG:Z:{rg_id}" if rg_id is not None else ""
    tags = "\tMM:Z:C+m?,0;\tML:B:C,200" if mods else ""
    for contig_idx, pos, name, seq in raw_reads:
        contig = contigs[contig_idx]
        lines.append(
            f"{name}\t{flag}\t{contig}\t{pos}\t60\t{length}M\t*\t0\t0\t{seq}\t{'I' * length}"
            f"{tags}{rg_tag}"
        )
    sam_to_bam(lines, path)
    _RUN_BYTES_CACHE[key] = (path.read_bytes(), Path(f"{path}.bai").read_bytes())
    return path


@needs_samtools
def test_merge_rejects_a_damaged_data_block_after_a_valid_header(tmp_path):
    path = _run(tmp_path / "corrupt.bam", 42, rg="@RG\tID:a\tSM:S")
    data = bytearray(path.read_bytes())
    # Damage the last data block's CRC, leaving the header and EOF intact.
    data[-len(_BGZF_EOF) - 8] ^= 1
    path.write_bytes(data)
    with pytest.raises(WGSExtractError, match="Could not read the alignments"):
        _check_read_groups("samtools", str(path), None)


@pytest.mark.parametrize("tag", ["", "\tRG:Z:unknown"])
def test_read_group_rejection_kills_child_before_wait(monkeypatch, tag):
    from wgsextract_cli.commands.reads import _merge as merge_module

    class Child:
        stdout = io.StringIO(f"read\t0\tchr1\t1\t60\t1M\t*\t0\t0\tA\tI{tag}\n")
        killed = False

        def kill(self):
            self.killed = True

        def wait(self):
            assert self.killed, "waiting on a child still decoding the rejected file"
            return -9

    child = Child()
    monkeypatch.setattr(
        merge_module,
        "run_command",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout="@RG\tID:known\n"),
    )
    monkeypatch.setattr(merge_module, "popen", lambda *a, **kw: child)
    with pytest.raises(WGSExtractError, match="Read read of the merged file has"):
        _check_read_groups("samtools", "merged.bam", None)
    assert child.stdout.closed


def _merge(tmp_path: Path, inputs, **fields) -> api.Result:
    return api.reads.merge(
        api.ReadsMergeParams(inputs=tuple(inputs), outdir=tmp_path / "out", **fields)
    )


def _merged(result: api.Result) -> str:
    (output,) = [o for o in result.outputs if o.role == "merged_alignment"]
    return str(output.path)


def _groups(path: Path | str) -> dict[str, dict[str, str]]:
    if _pysam is not None:
        target = str(path)
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with _PYSAM_LOCK, _pysam.AlignmentFile(target, mode) as af:
            rgs = af.header.to_dict().get("RG", [])
        return {g["ID"]: {k: str(v) for k, v in g.items()} for g in rgs}
    groups = [
        dict(f.split(":", 1) for f in line.split("\t")[1:])
        for line in _view(path, "-H", "--no-PG")
        if line.startswith("@RG")
    ]
    return {g["ID"]: g for g in groups}


def _reads(path: Path | str, *args: str) -> dict[str, list[str]]:
    if _pysam is not None:
        ref: str | None = None
        for idx, tok in enumerate(args):
            if tok in ("--reference", "-T") and idx + 1 < len(args):
                ref = args[idx + 1]
                break
        target = str(path)
        mode = "rc" if target.lower().endswith(".cram") else "rb"
        with (
            _PYSAM_LOCK,
            _pysam.AlignmentFile(target, mode, reference_filename=ref) as af,
        ):
            return {
                seg.query_name: seg.to_string().split("\t")
                for seg in af.fetch(until_eof=True)
            }
    return {line.split("\t")[0]: line.split("\t") for line in _view(path, *args)}


@needs_samtools
def test_1709_merge_refuses_to_overwrite_an_input(tmp_path: Path) -> None:
    run1 = _run(tmp_path / "run1.bam", 1)
    run2 = _run(tmp_path / "run2.bam", 2)
    index = run1.with_name("run1.bam.bai")
    original = run1.read_bytes(), index.read_bytes()

    with pytest.raises(api.CommandFailed, match="would overwrite an input"):
        _merge(tmp_path, [run1, run2], output=str(run1))

    assert (run1.read_bytes(), index.read_bytes()) == original


@needs_samtools
@pytest.mark.parametrize("cram", [False, True])
def test_runs_keep_their_read_groups_sample_and_mod_tags(tmp_path, cram):
    run1 = _run(tmp_path / "run1.bam", 1)
    run2 = _run(tmp_path / "run2.bam", 2)
    ref = _write_indexed_fasta_direct(tmp_path / "ref.fa", _GENOME) if cram else None
    result = _merge(tmp_path, [run1, run2], sample="HG002", cram=cram, ref=ref)

    merged_path = _merged(result)
    assert _groups(merged_path) == {
        run: {"ID": run, "SM": "HG002", "PL": "ONT"} for run in ("run1", "run2")
    }
    merged = _reads(merged_path, *(["--reference", str(ref)] if cram else []))
    for run in (run1, run2):
        for name, fields in _reads(run).items():
            assert f"RG:Z:{run.stem}" in merged[name]
            mods = [t for t in fields if t[:2] in ("MM", "ML")]
            # contract: methylation calls survive the merge unchanged.
            assert mods and mods == [t for t in merged[name] if t[:2] in ("MM", "ML")]
    assert result.metrics["read_groups"] == 2
    runs = [r["autosomal_depth"] for r in result.details["runs"]]
    assert result.metrics["autosomal_depth"] == pytest.approx(sum(runs), abs=0.02)
    assert not result.warnings


@needs_samtools
def test_runs_of_different_samples_are_refused_unless_named(tmp_path):
    alice = _run(tmp_path / "a.bam", 1, rg="@RG\tID:fc1\tSM:alice\tPL:ONT")
    bob = _run(tmp_path / "b.bam", 2, rg="@RG\tID:fc2\tSM:Alice\tPL:ONT\tPU:FAB2")
    with pytest.raises(api.CommandFailed, match="name different samples"):
        _merge(tmp_path, [alice, bob])
    assert not list((tmp_path / "out").glob("*.bam"))

    result = _merge(tmp_path, [alice, bob], sample="alice")
    assert _groups(_merged(result)) == {
        "fc1": {"ID": "fc1", "SM": "alice", "PL": "ONT"},
        "fc2": {"ID": "fc2", "SM": "alice", "PL": "ONT", "PU": "FAB2"},
    }


@needs_samtools
def test_runs_without_a_sample_name_take_the_output_name(tmp_path):
    a = _run(tmp_path / "a.bam", 1)
    b = _run(tmp_path / "b.bam", 2)
    result = _merge(tmp_path, [a, b], output="NA12878.bam")
    assert [w.code for w in result.warnings] == ["sample_name_assumed"]
    assert {g["SM"] for g in _groups(_merged(result)).values()} == {"NA12878"}


@needs_samtools
def test_clashing_read_group_ids_stay_apart_with_the_sample_set(tmp_path):
    # Both runs call their read group "1", as many pipelines do.
    a = _run(tmp_path / "a.bam", 1, rg="@RG\tID:1\tPU:FAA1")
    b = _run(tmp_path / "b.bam", 2, rg="@RG\tID:1\tPU:FAB2")
    result = _merge(tmp_path, [a, b], sample="S")
    assert [w.code for w in result.warnings] == ["read_group_conflict"]
    groups = _groups(_merged(result))
    assert sorted(g["PU"] for g in groups.values()) == ["FAA1", "FAB2"]
    assert all(g["SM"] == "S" and g["PL"] == "ONT" for g in groups.values())
    merged = _reads(_merged(result))
    for run, unit in ((a, "FAA1"), (b, "FAB2")):
        for name in _reads(run):
            rg = next(t for t in merged[name] if t.startswith("RG:Z:"))[5:]
            assert groups[rg]["PU"] == unit


@needs_samtools
def test_runs_with_identical_read_group_lines_stay_apart(tmp_path):
    # Review of #465: minimap2 -R '@RG\tID:x\tPL:ONT' for each flow cell
    # gave one read group for both runs, with no warning.
    a = _run(tmp_path / "a.bam", 1, rg="@RG\tID:x\tPL:ONT")
    b = _run(tmp_path / "b.bam", 2, rg="@RG\tID:x\tPL:ONT")
    result = _merge(tmp_path, [a, b], sample="S")
    assert [w.code for w in result.warnings] == ["read_group_renamed"]
    assert result.metrics["read_groups"] == 2
    merged = _reads(_merged(result))
    ids = [
        {next(t for t in merged[name] if t.startswith("RG:Z:")) for name in _reads(r)}
        for r in (a, b)
    ]
    assert all(len(found) == 1 for found in ids) and ids[0] != ids[1]
    # The seeded suffix names the same read groups on every run.
    again = _merge(tmp_path, [a, b], sample="S", output="again.bam")
    assert _groups(_merged(again)) == _groups(_merged(result))


@needs_samtools
def test_one_run_split_across_files_keeps_one_read_group(tmp_path):
    rg = "@RG\tID:x\tPL:ONT\tPU:FAA1"
    a = _run(tmp_path / "a.bam", 1, rg=rg)
    b = _run(tmp_path / "b.bam", 2, rg=rg)
    result = _merge(tmp_path, [a, b], sample="S")
    assert not result.warnings
    assert list(_groups(_merged(result))) == ["x"]


@needs_samtools
def test_templates_spanning_files_keep_one_read_group(tmp_path):
    # One paired run split by region: mates share names across the files.
    names = [f"read{i}" for i in range(40)]
    rg = "@RG\tID:x\tSM:S\tPL:ILLUMINA"
    a = _run(tmp_path / "a.bam", 1, names=names, rg=rg)
    b = _run(tmp_path / "b.bam", 2, names=names, rg=rg)
    result = _merge(tmp_path, [a, b])
    assert "read_group_renamed" not in [w.code for w in result.warnings]
    assert list(_groups(_merged(result))) == ["x"]


@needs_samtools
def test_a_run_included_twice_is_refused(tmp_path):
    run1 = _run(tmp_path / "run1.bam", 1)
    again = tmp_path / "run1_copy.bam"
    again.write_bytes(run1.read_bytes())
    with pytest.raises(api.CommandFailed, match="the same reads are in both"):
        _merge(tmp_path, [run1, again])


@needs_samtools
def test_different_reads_sharing_names_are_flagged(tmp_path):
    names = [f"read{i}" for i in range(40)]
    a = _run(tmp_path / "a.bam", 1, names=names)
    b = _run(tmp_path / "b.bam", 2, names=names)
    result = _merge(tmp_path, [a, b], sample="S")
    assert [w.code for w in result.warnings] == ["read_name_collision"]


@needs_samtools
def test_runs_of_different_platforms_are_refused(tmp_path):
    ont = _run(tmp_path / "ont.bam", 1, rg="@RG\tID:a\tSM:S\tPL:ONT")
    illumina = _run(tmp_path / "ilmn.bam", 2, rg="@RG\tID:b\tSM:S\tPL:ILLUMINA")
    with pytest.raises(api.CommandFailed, match="different sequencing platforms"):
        _merge(tmp_path, [ont, illumina])


@needs_samtools
def test_a_run_without_mod_tags_is_flagged(tmp_path):
    result = _merge(
        tmp_path,
        [_run(tmp_path / "mods.bam", 1), _run(tmp_path / "plain.bam", 2, mods=False)],
        sample="S",
    )
    (warning,) = result.warnings
    assert warning.code == "mod_tags_partial"
    assert warning.details["inputs"] == "plain.bam"


@needs_samtools
def test_runs_on_references_with_other_sequences_are_refused(tmp_path):
    a = _run(tmp_path / "a.bam", 1, sq=[f"{line}\tM5:{'0' * 32}" for line in _SQ])
    b = _run(tmp_path / "b.bam", 2, sq=[f"{line}\tM5:{'1' * 32}" for line in _SQ])
    with pytest.raises(api.CommandFailed, match="different sequence dictionary"):
        _merge(tmp_path, [a, b])


@needs_samtools
def test_a_run_basecalled_again_is_refused(tmp_path):
    # Review of #465: ONT read IDs name molecules, so a second basecall of a
    # run shares them though its sequences differ.
    names = [str(uuid.UUID(int=i)) for i in range(40)]
    a = _run(tmp_path / "a.bam", 1, names=names)
    b = _run(tmp_path / "b.bam", 2, names=names)
    with pytest.raises(api.CommandFailed, match="same reads, basecalled again"):
        _merge(tmp_path, [a, b])


@needs_samtools
def test_mates_sharing_a_name_across_runs_are_flagged(tmp_path):
    # Review of #465: the warning compared (name, mate) pairs.
    names = [f"read{i}" for i in range(40)]
    a = _run(tmp_path / "a.bam", 1, names=names, flag=64 | 1 | 8)
    b = _run(tmp_path / "b.bam", 2, names=names, flag=128 | 1 | 8)
    result = _merge(tmp_path, [a, b], sample="S")
    assert [w.code for w in result.warnings] == ["read_name_collision"]


@needs_samtools
def test_same_file_names_in_different_folders_are_all_checked(tmp_path):
    # Review of #465: checks keyed by file name let the second hide the first.
    (tmp_path / "fcA").mkdir()
    (tmp_path / "fcB").mkdir()
    a = _run(tmp_path / "fcA" / "calls.bam", 1, rg="@RG\tID:a\tSM:alice")
    b = _run(tmp_path / "fcB" / "calls.bam", 2, rg="@RG\tID:b\tSM:bob")
    with pytest.raises(api.CommandFailed, match="name different samples"):
        _merge(tmp_path, [a, b])


@needs_samtools
def test_an_input_mixing_platforms_is_refused(tmp_path):
    fixed = _run(
        tmp_path / "mixed2.bam",
        1,
        rg="@RG\tID:a\tSM:S\tPL:ONT",
        extra_rgs=("@RG\tID:b\tSM:S\tPL:ILLUMINA",),
    )
    ont = _run(tmp_path / "ont.bam", 2, rg="@RG\tID:c\tSM:S\tPL:ONT")
    with pytest.raises(api.CommandFailed, match="different sequencing platforms"):
        _merge(tmp_path, [fixed, ont])


@needs_samtools
def test_file_names_samtools_strips_alike_are_refused(tmp_path):
    # Review of #465: samtools strips .bam, then .cram, so both become "run".
    a = _run(tmp_path / "run.cram.bam", 1)
    (tmp_path / "b").mkdir()
    b = _run(tmp_path / "b" / "run.bam", 2)
    with pytest.raises(api.CommandFailed, match="would both get read group 'run'"):
        _merge(tmp_path, [a, b], sample="S")


@needs_samtools
def test_md5s_are_compared_across_every_input(tmp_path):
    # Review of #465: the first input's missing M5 hid the other two's clash.
    sq = [line.split("\t") for line in _SQ]
    with_md5 = [
        ["\t".join([*fields, f"M5:{digit * 32}"]) for fields in sq] for digit in "01"
    ]
    runs = [
        _run(tmp_path / "plain.bam", 1),
        _run(tmp_path / "m0.bam", 2, sq=with_md5[0]),
        _run(tmp_path / "m1.bam", 3, sq=with_md5[1]),
    ]
    with pytest.raises(api.CommandFailed, match="m1.bam has a different sequence"):
        _merge(tmp_path, runs, sample="S")


@needs_samtools
def test_reads_without_a_read_group_are_given_their_file_s(tmp_path):
    # Review of #465: a declared @RG whose reads lack RG tags left them
    # assigned to no run.
    a = _run(tmp_path / "a.bam", 1, rg="@RG\tID:fc1\tSM:S", tag_reads=False)
    b = _run(tmp_path / "b.bam", 2, rg="@RG\tID:fc2\tSM:S")
    merged = _reads(_merged(_merge(tmp_path, [a, b])))
    for run in (a, b):
        for name in _reads(run):
            assert f"RG:Z:{run.stem}" in merged[name]


@needs_samtools
def test_runs_in_a_read_only_folder_still_report_depth(tmp_path):
    # Review of #465: long reads' depth sampling wrote its scratch beside each
    # input.
    runs = tmp_path / "runs"
    runs.mkdir()
    inputs = [_run(runs / f"run{i}.bam", i, length=1000) for i in (1, 2)]
    runs.chmod(0o555)
    try:
        result = _merge(tmp_path, inputs, sample="S")
    finally:
        runs.chmod(0o755)
    assert all(r["autosomal_depth"] for r in result.details["runs"])
