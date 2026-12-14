"""In-process DeepVariant stage runners matching tests/fakes/deepvariant.py."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from tests.fakes.deepvariant import FakeDeepVariant
from tests.fakes.in_process_callers import (
    _bgzf_bytes,
    _parse_region_intervals,
    _parse_whole_bam_vcf,
)

_pysam: Any
try:
    import pysam as _pysam
except ImportError:
    _pysam = None

_REAL_BCFTOOLS = (
    Path(p).resolve() if (p := shutil.which("bcftools")) is not None else None
)
_REAL_SAMTOOLS = (
    Path(p).resolve() if (p := shutil.which("samtools")) is not None else None
)
_FILE_SHA256_CACHE: dict[tuple[str, int, int], bytes] = {}
_ALIGNMENT_SEMANTIC_CACHE: dict[tuple[str, int, int, bytes], bytes] = {}
_MPILEUP_CALL_CACHE: dict[tuple[bytes, bytes, bytes, bytes, bool], bytes] = {}
_DEPTH_CACHE: dict[tuple[bytes, bytes, bytes], str] = {}
_GVCF_CACHE: dict[tuple[bytes, bytes, bytes, bytes], tuple[bytes, bytes]] = {}
_READ_NAMES_CACHE: dict[tuple[bytes, bytes], list[str]] = {}
_VALID_BAM_CACHE: set[bytes] = set()


def _is_real_bcftools(dv: FakeDeepVariant) -> bool:
    if _REAL_BCFTOOLS is None:
        return False
    try:
        return Path(dv.bcftools).resolve() == _REAL_BCFTOOLS
    except OSError:
        return False


def _is_real_samtools(dv: FakeDeepVariant) -> bool:
    if _REAL_SAMTOOLS is None:
        return False
    try:
        return Path(dv.samtools).resolve() == _REAL_SAMTOOLS
    except OSError:
        return False


def _file_sha256(path: str | Path) -> bytes:
    resolved = str(Path(path).resolve())
    st = os.stat(resolved)
    key = (resolved, st.st_mtime_ns, st.st_size)
    cached = _FILE_SHA256_CACHE.get(key)
    if cached is not None:
        return cached
    digest = hashlib.sha256(Path(resolved).read_bytes()).digest()
    _FILE_SHA256_CACHE[key] = digest
    return digest


def _alignment_semantic_sha256(reads_path: str | Path, ref_path: str | Path) -> bytes:
    """Content digest of BAM/CRAM header (excluding @PG) and records.

    Staged CRAMs created in separate per-test directories differ only in @PG
    command-line paths; hashing semantic header + alignment records lets
    mpileup/call/depth/gvcf caches hit across tests while remaining exact.
    """
    resolved = str(Path(reads_path).resolve())
    st = os.stat(resolved)
    ref_sha = _file_sha256(ref_path)
    key = (resolved, st.st_mtime_ns, st.st_size, ref_sha)
    cached = _ALIGNMENT_SEMANTIC_CACHE.get(key)
    if cached is not None:
        return cached
    if _pysam is not None and st.st_size <= 2_000_000:
        try:
            with open(resolved, "rb") as src:
                head = src.read(4)
            mode = "rc" if head == b"CRAM" else "rb"
            h = hashlib.sha256()
            with _pysam.AlignmentFile(
                resolved, mode, reference_filename=str(ref_path)
            ) as aln:
                for line in str(aln.header).splitlines():
                    if not line.startswith("@PG\t"):
                        h.update(line.encode("utf-8"))
                        h.update(b"\n")
                h.update(b"\0")
                for read in aln.fetch(until_eof=True):
                    h.update(read.to_string().encode("utf-8"))
                    h.update(b"\n")
            digest = h.digest()
            _ALIGNMENT_SEMANTIC_CACHE[key] = digest
            return digest
        except Exception:
            pass
    digest = _file_sha256(resolved)
    _ALIGNMENT_SEMANTIC_CACHE[key] = digest
    return digest


def _optional_file_sha256(path: str | None, cwd: str | None) -> bytes:
    if not path:
        return b""
    try:
        return _file_sha256(_resolve(path, cwd))
    except OSError:
        return b""


def _index_vcf(
    dv: FakeDeepVariant,
    vcf: str,
    *,
    env: dict[str, str],
    cwd: str | None,
) -> None:
    resolved = _resolve(vcf, cwd)
    if _pysam is not None and _is_real_bcftools(dv):
        try:
            _pysam.tabix_index(resolved, preset="vcf", force=True)
            return
        except Exception:
            pass
    _run_child([dv.bcftools, "index", "-t", vcf], env=env, cwd=cwd)


class _ChildCommandError(Exception):
    """A child samtools/bcftools command exited non-zero inside a fake stage."""


def _format_child_error(cmd: list[str], returncode: int, stderr: str) -> str:
    detail = (
        f"subprocess.CalledProcessError: Command {cmd!r} "
        f"returned non-zero exit status {returncode}.\n"
    )
    if not stderr:
        return detail
    if not stderr.endswith("\n"):
        stderr += "\n"
    return stderr + detail


def _run_child(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: str | None,
    capture_stdout: bool = False,
) -> str:
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=cwd,
        check=False,
    )
    if result.returncode != 0:
        raise _ChildCommandError(
            _format_child_error(cmd, result.returncode, result.stderr or "")
        )
    return result.stdout or ""


_DV_WHOLE_BAM_PARSED_CACHE: dict[
    tuple[bytes, bytes, bytes, bool], tuple[str, list[tuple[str, int, str]], bool]
] = {}


def _run_mpileup_call(
    dv: FakeDeepVariant,
    *,
    ref: str,
    regions: list[str],
    reads: str,
    ploidy: list[str],
    output: str,
    env: dict[str, str],
    cwd: str | None,
    fixploidy: bool = False,
) -> None:
    resolved_output = _resolve(output, cwd)
    cache_key: tuple[bytes, bytes, bytes, bytes, bool] | None = None
    resolved_ref = ""
    resolved_reads = ""
    if _is_real_bcftools(dv):
        try:
            resolved_ref = _resolve(ref, cwd)
            resolved_reads = _resolve(reads, cwd)
            ref_sha = _file_sha256(resolved_ref)
            reads_sha = _alignment_semantic_sha256(resolved_reads, resolved_ref)
            regions_sha = (
                _optional_file_sha256(regions[1], cwd)
                if len(regions) == 2 and regions[0] == "-R"
                else "|".join(regions).encode("utf-8")
            )
            ploidy_sha = (
                _optional_file_sha256(ploidy[1], cwd)
                if len(ploidy) == 2 and ploidy[0] == "--ploidy-file"
                else "|".join(ploidy).encode("utf-8")
            )
            cache_key = (ref_sha, reads_sha, regions_sha, ploidy_sha, fixploidy)
        except OSError:
            cache_key = None

    if (
        cache_key is not None
        and (cached := _MPILEUP_CALL_CACHE.get(cache_key)) is not None
    ):
        Path(resolved_output).write_bytes(cached)
        return

    if (
        cache_key is not None
        and regions
        and resolved_reads.lower().endswith(".bam")
        and os.path.getsize(resolved_reads) <= 512 * 1024
    ):
        resolved_regions = (
            [regions[0], _resolve(regions[1], cwd)]
            if len(regions) == 2 and regions[0] == "-R"
            else regions
        )
        spans = _parse_region_intervals(resolved_regions, resolved_ref)
        if spans is not None:
            whole_key = (cache_key[0], cache_key[1], cache_key[3], fixploidy)
            parsed = _DV_WHOLE_BAM_PARSED_CACHE.get(whole_key)
            if parsed is None:
                whole_cache_key = (
                    cache_key[0],
                    cache_key[1],
                    b"",
                    cache_key[3],
                    fixploidy,
                )
                whole_bytes = _MPILEUP_CALL_CACHE.get(whole_cache_key)
                if whole_bytes is None:
                    whole_out = resolved_output + ".whole.vcf.gz"
                    try:
                        _run_mpileup_call(
                            dv,
                            ref=ref,
                            regions=[],
                            reads=reads,
                            ploidy=ploidy,
                            output=whole_out,
                            env=env,
                            cwd=cwd,
                            fixploidy=fixploidy,
                        )
                        whole_bytes = Path(whole_out).read_bytes()
                    finally:
                        Path(whole_out).unlink(missing_ok=True)
                parsed = _parse_whole_bam_vcf(whole_bytes)
                _DV_WHOLE_BAM_PARSED_CACHE[whole_key] = parsed
            header, records, slice_safe = parsed
            if slice_safe:
                kept = [
                    line
                    for chrom, pos, line in records
                    if any(start <= pos <= end for start, end in spans.get(chrom, ()))
                ]
                sliced = _bgzf_bytes(header + "".join(kept))
                _MPILEUP_CALL_CACHE[cache_key] = sliced
                Path(resolved_output).write_bytes(sliced)
                return

    raw_output = output + ".haploid.vcf.gz" if fixploidy else output
    call_cmd = [dv.bcftools, "call", *ploidy, "-mv", "-Oz", "-o", raw_output]
    with tempfile.TemporaryFile(mode="w+b") as mpileup_err:
        mpileup = subprocess.Popen(
            [dv.bcftools, "mpileup", "-f", ref, *regions, "-Ou", reads],
            stdout=subprocess.PIPE,
            stderr=mpileup_err,
            env=env,
            cwd=cwd,
        )
        try:
            call = subprocess.run(
                call_cmd,
                stdin=mpileup.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                env=env,
                cwd=cwd,
                check=False,
            )
        finally:
            if mpileup.stdout is not None:
                mpileup.stdout.close()
            mpileup.wait()
        mpileup_err.seek(0)
        mpileup_stderr = mpileup_err.read().decode("utf-8", errors="replace")
    if call.returncode != 0:
        combined = mpileup_stderr + (call.stderr or "")
        raise _ChildCommandError(
            _format_child_error(call_cmd, call.returncode, combined)
        )
    if fixploidy:
        _run_child(
            [
                dv.bcftools,
                "+fixploidy",
                raw_output,
                "-Oz",
                "-o",
                output,
                "--",
                "-f",
                "2",
            ],
            env=env,
            cwd=cwd,
        )
    if cache_key is not None:
        _MPILEUP_CALL_CACHE[cache_key] = Path(resolved_output).read_bytes()


def dv_state(dv: FakeDeepVariant) -> dict[str, Any]:
    return cast(
        dict[str, Any], json.loads((dv.root / "state.json").read_text(encoding="utf-8"))
    )


def needs_real_subprocess(dv: FakeDeepVariant) -> bool:
    failure = dv_state(dv).get("fail")
    return bool(failure and (failure.get("oom") or failure.get("interrupt")))


def _resolve(path: str, cwd: str | None) -> str:
    return os.path.join(cwd, path) if cwd and not os.path.isabs(path) else path


def _selected_intervals_in_cwd(
    selection: str, lengths: dict[str, int], cwd: str | None
) -> dict[str, list[tuple[int, int]]]:
    from itertools import chain

    from wgsextract_cli.core.region_selection import (
        bed_intervals,
        bounded_intervals,
        is_bed_selection,
        is_region_file,
        literal_region,
        region_items,
    )

    items = (
        [selection]
        if is_region_file(_resolve(selection, cwd))
        else region_items(selection, commas=False, files=False)
    )
    rows = chain.from_iterable(
        bed_intervals(resolved)
        if is_bed_selection(resolved := _resolve(item, cwd))
        else [literal_region(item, lengths)]
        for item in items
    )
    intervals = bounded_intervals(rows, lengths)
    if not intervals:
        raise ValueError("Selection covers no reference bases.")
    return intervals


def _own_python_error(env: dict[str, str]) -> tuple[int, str, str] | None:
    if env.get("PYTHONPATH"):
        return (
            1,
            "",
            "ImportError: DeepVariant's Python loaded modules from PYTHONPATH\n",
        )
    return None


def _dv_options(argv: list[str]) -> dict[str, str]:
    opts: dict[str, str] = {}
    i = 0
    while i < len(argv):
        name, eq, value = argv[i][2:].partition("=")
        if eq:
            opts[name], i = value, i + 1
        else:
            opts[name], i = argv[i + 1], i + 2
    return opts


def _shard_names(examples: str) -> list[str]:
    match = re.fullmatch(r"(.*)@(\d+)(\..*)", examples)
    assert match is not None
    stem, shards, suffix = match.groups()
    return [f"{stem}-{i:05d}-of-{int(shards):05d}{suffix}" for i in range(int(shards))]


def _dv_log(dv: FakeDeepVariant, record: dict[str, Any]) -> None:
    with (dv.root / "runs.jsonl").open("a", encoding="utf-8") as out:
        out.write(json.dumps(record) + "\n")


def _fail_here(
    dv: FakeDeepVariant,
    stage: str,
    task: int | None = None,
    write: Callable[[], None] = lambda: None,
) -> int | None:
    failure = dv_state(dv).get("fail")
    if not failure or failure["stage"] != stage:
        return None
    if failure.get("task") is not None and failure["task"] != task:
        return None
    if failure["write"]:
        write()
    return 137


def _write_gvcf(
    dv: FakeDeepVariant,
    vcf: str,
    reads: str,
    ref: str,
    out: str,
    bed: str | None = None,
    *,
    env: dict[str, str],
    cwd: str | None = None,
) -> None:
    resolved_out = _resolve(out, cwd)
    real_tools = _is_real_bcftools(dv) and _is_real_samtools(dv)
    gvcf_key: tuple[bytes, bytes, bytes, bytes] | None = None
    depth_key: tuple[bytes, bytes, bytes] | None = None
    if real_tools:
        try:
            resolved_ref = _resolve(ref, cwd)
            resolved_reads = _resolve(reads, cwd)
            vcf_sha = _file_sha256(_resolve(vcf, cwd))
            ref_sha = _file_sha256(resolved_ref)
            reads_sha = _alignment_semantic_sha256(resolved_reads, resolved_ref)
            bed_sha = _optional_file_sha256(bed, cwd)
            gvcf_key = (vcf_sha, reads_sha, ref_sha, bed_sha)
            depth_key = (reads_sha, ref_sha, bed_sha)
        except OSError:
            gvcf_key = None
            depth_key = None

    if gvcf_key is not None and (cached := _GVCF_CACHE.get(gvcf_key)) is not None:
        gvcf_bytes, tbi_bytes = cached
        Path(resolved_out).write_bytes(gvcf_bytes)
        Path(resolved_out + ".tbi").write_bytes(tbi_bytes)
        return

    sequence: dict[str, list[str]] = {}
    name: str | None = None
    with open(_resolve(ref, cwd), encoding="utf-8") as ref_stream:
        for line in ref_stream:
            if line.startswith(">"):
                name = line[1:].split()[0]
                sequence[name] = []
            elif name is not None:
                sequence[name].append(line.strip())
    joined = {k: "".join(v) for k, v in sequence.items()}
    if (
        depth_key is not None
        and (cached_depth := _DEPTH_CACHE.get(depth_key)) is not None
    ):
        depth = cached_depth
    else:
        depth = _run_child(
            [
                dv.samtools,
                "depth",
                "-aa",
                "--reference",
                ref,
                *(["-b", bed] if bed else []),
                reads,
            ],
            env=env,
            cwd=cwd,
            capture_stdout=True,
        )
        if depth_key is not None:
            _DEPTH_CACHE[depth_key] = depth
    if real_tools:
        header = []
        records = []
        with gzip.open(_resolve(vcf, cwd), "rt", encoding="utf-8") as vcf_stream:
            for line in vcf_stream:
                stripped = line.rstrip("\r\n")
                if stripped.startswith("#"):
                    header.append(stripped)
                elif stripped:
                    records.append(stripped)
    else:
        header = _run_child(
            [dv.bcftools, "view", "-h", vcf],
            env=env,
            cwd=cwd,
            capture_stdout=True,
        ).splitlines()
        records = _run_child(
            [dv.bcftools, "view", "-H", vcf],
            env=env,
            cwd=cwd,
            capture_stdout=True,
        ).splitlines()
    called = {
        (r.split("\t")[0], int(r.split("\t")[1]) + i)
        for r in records
        for i in range(len(r.split("\t")[3]))
    }
    blocks: list[list[Any]] = []
    for line in depth.splitlines():
        chrom, pos_text, reads_text = line.split("\t")
        pos, reads_here = int(pos_text), int(reads_text)
        if (chrom, pos) in called:
            continue
        gq = 50 if reads_here >= 10 else 5 if reads_here else 0
        last = blocks[-1] if blocks else None
        if last and last[0] == chrom and last[2] == pos - 1 and last[4] == gq:
            last[2], last[3] = pos, min(last[3], reads_here)
        else:
            blocks.append([chrom, pos, pos, reads_here, gq])
    rows = [
        f"{c}\t{a}\t.\t{joined[c][a - 1]}\t<*>\t0\t.\tEND={b}\tGT:GQ:MIN_DP\t"
        f"0/0:{gq}:{d}"
        for c, a, b, d, gq in blocks
    ]
    extra = [
        '##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
        '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum DP">',
        '##ALT=<ID=*,Description="Any other allele">',
    ]
    text = "\n".join(header[:-1] + extra + header[-1:] + records + rows) + "\n"
    unsorted = out + ".unsorted.vcf"
    Path(_resolve(unsorted, cwd)).write_text(text, encoding="utf-8")
    _run_child(
        [dv.bcftools, "sort", "-Oz", "-o", out, unsorted],
        env=env,
        cwd=cwd,
    )
    os.unlink(_resolve(unsorted, cwd))
    _index_vcf(dv, out, env=env, cwd=cwd)
    if gvcf_key is not None:
        _GVCF_CACHE[gvcf_key] = (
            Path(resolved_out).read_bytes(),
            Path(resolved_out + ".tbi").read_bytes(),
        )


def _run_dv_run_deepvariant(
    dv: FakeDeepVariant, argv: list[str], env: dict[str, str]
) -> tuple[int, str, str]:
    opts = _dv_options([a for a in argv if a != "--dry_run=true"])
    _dv_log(
        dv,
        {
            "tool": "run_deepvariant",
            "opts": opts,
            "stdin_closed": True,
            "env": {k: env.get(k) for k in ("HOME", "TMPDIR")},
        },
    )
    if error := _own_python_error(env):
        return error
    if "--dry_run=true" not in argv:
        return 1, "", "this fake only plans: give --dry_run=true\n"
    bindir = "/opt/deepvariant/bin"
    work, shards = opts["intermediate_results_dir"], int(opts["num_shards"])
    examples = f"{work}/make_examples.tfrecord@{shards}.gz"
    outputs = f"{work}/call_variants_output.tfrecord.gz"
    regions = f' --regions "{opts["regions"]}"' if "regions" in opts else ""
    ploidy = "".join(
        f' --{flag} "{opts[flag]}"'
        for flag in ("haploid_contigs", "par_regions_bed")
        if flag in opts
    )
    model = opts.get("customized_model", f"/opt/models/{opts['model_type'].lower()}")
    extra = {}
    for flag in ("call_variants_extra_args", "postprocess_variants_extra_args"):
        if flag in opts:
            extra[flag] = "".join(
                f' --{k} "{v}"'
                for k, v in (kv.split("=") for kv in opts[flag].split(","))
            )
    gvcf = make_gvcf = ""
    if "output_gvcf" in opts:
        nonvariant = f"{work}/gvcf.tfrecord@{shards}.gz"
        make_gvcf = f' --gvcf "{nonvariant}"'
        gvcf = (
            f' --nonvariant_site_tfrecord_path "{nonvariant}"'
            f' --gvcf_outfile "{opts["output_gvcf"]}"'
        )
    commands = [
        f"time seq 0 {shards - 1} | parallel -q --halt 2 --line-buffer "
        f'{bindir}/make_examples --mode calling --ref "{opts["ref"]}" '
        f'--reads "{opts["reads"]}" --examples "{examples}"{make_gvcf}{regions} '
        "--task {}",
        f'time {bindir}/call_variants --outfile "{outputs}" --examples "{examples}" '
        f'--checkpoint "{model}"{extra.get("call_variants_extra_args", "")}',
        f'time {bindir}/postprocess_variants --ref "{opts["ref"]}" '
        f'--infile "{outputs}" --outfile "{opts["output_vcf"]}" '
        f'--cpus "{opts.get("postprocess_cpus", shards)}"'
        f"{extra.get('postprocess_variants_extra_args', '')}{ploidy}{gvcf}",
    ]
    stdout = (
        "".join(f"\n***** Running the command:*****\n{c}\n\n" for c in commands) + "\n"
    )
    return 0, stdout, ""


def _run_dv_make_examples(
    dv: FakeDeepVariant,
    argv: list[str],
    env: dict[str, str],
    cwd: str | None = None,
) -> tuple[int, str, str]:
    opts = _dv_options(argv)
    if error := _own_python_error(env):
        return error
    task, reads, ref = int(opts["task"]), opts["reads"], opts["ref"]
    reads_path = _resolve(reads, cwd)
    with open(reads_path, "rb") as source:
        head = source.read(6)
    version = list(head[4:6]) if head[:4] == b"CRAM" else None
    if version and version >= [3, 1] and not dv_state(dv).get("cram31"):
        return 1, "", "[E::rans_uncompress_O1_4x16] Failed to decode a CRAM 3.1 block\n"
    if not any(os.path.exists(reads_path + s) for s in (".bai", ".crai", ".csi")):
        return (
            1,
            "",
            f"[E::idx_find_and_load] Could not retrieve index file for '{reads}'\n",
        )
    for selection in (opts.get("regions") or "").split():
        if selection.endswith((".bed", ".bed.gz", ".bedpe")) and not os.path.isfile(
            _resolve(selection, cwd)
        ):
            return 1, "", f"ValueError: Not found: Could not open {selection}\n"
    if task == 0:
        names: list[str] | None = None
        names_key: tuple[bytes, bytes] | None = None
        ref_path = _resolve(ref, cwd)
        if _is_real_samtools(dv):
            try:
                names_key = (_file_sha256(reads_path), _file_sha256(ref_path))
                names = _READ_NAMES_CACHE.get(names_key)
            except OSError:
                names_key = None
            if names is None and _pysam is not None:
                try:
                    mode = "rc" if version is not None else "rb"
                    with _pysam.AlignmentFile(
                        reads_path, mode, reference_filename=ref_path
                    ) as aln:
                        names = sorted(
                            read.query_name or "" for read in aln.fetch(until_eof=True)
                        )
                    if names_key is not None:
                        _READ_NAMES_CACHE[names_key] = names
                except Exception:
                    names = None
        if names is None:
            try:
                view_stdout = _run_child(
                    [dv.samtools, "view", "-T", ref, reads],
                    env=env,
                    cwd=cwd,
                    capture_stdout=True,
                )
            except _ChildCommandError as exc:
                return 1, "", str(exc)
            names = sorted(line.split("\t")[0] for line in view_stdout.splitlines())
            if names_key is not None:
                _READ_NAMES_CACHE[names_key] = names
        _dv_log(
            dv,
            {
                "tool": "make_examples",
                "reads": reads,
                "cram_version": version,
                "names": names,
                "regions": opts.get("regions"),
                "tmpdir": env.get("TMPDIR"),
            },
        )
    shard = _resolve(_shard_names(opts["examples"])[task], cwd)

    def write() -> None:
        with open(shard, "w", encoding="utf-8") as out:
            json.dump({"ref": ref, "reads": reads, "regions": opts.get("regions")}, out)
        if opts.get("gvcf"):
            Path(_resolve(_shard_names(opts["gvcf"])[task], cwd)).write_text(
                "", encoding="utf-8"
            )

    code = _fail_here(dv, "make_examples", task, write)
    if code is not None:
        return code, "", ""
    write()
    return 0, "", ""


def _run_dv_call_variants(
    dv: FakeDeepVariant,
    argv: list[str],
    env: dict[str, str],
    cwd: str | None = None,
) -> tuple[int, str, str]:
    opts = _dv_options(argv)
    if error := _own_python_error(env):
        return error
    shards = [_resolve(s, cwd) for s in _shard_names(opts["examples"])]
    if not all(os.path.exists(s) for s in shards):
        return (
            1,
            "",
            f"ValueError: Cannot find matching files with the pattern {opts['examples']}\n",
        )
    _dv_log(dv, {"tool": "call_variants", "opts": opts})
    outfile = _resolve(opts["outfile"], cwd)

    def write() -> None:
        Path(outfile).write_text(
            Path(shards[0]).read_text(encoding="utf-8"), encoding="utf-8"
        )

    code = _fail_here(dv, "call_variants", None, write)
    if code is not None:
        return code, "", ""
    write()
    return 0, "", ""


def _run_dv_postprocess_variants(
    dv: FakeDeepVariant,
    argv: list[str],
    env: dict[str, str],
    cwd: str | None = None,
) -> tuple[int, str, str]:
    if argv == ["--helpfull"]:
        return 0, str(dv_state(dv)["helpfull"]) + "\n", ""
    opts = _dv_options(argv)
    if error := _own_python_error(env):
        return error
    _dv_log(dv, {"tool": "postprocess_variants", "opts": opts})
    called = json.loads(Path(_resolve(opts["infile"], cwd)).read_text(encoding="utf-8"))

    def write() -> None:
        selection = called.get("regions")
        regions: list[str] = []
        lengths = {
            r.split()[0]: int(r.split()[1])
            for r in Path(_resolve(called["ref"] + ".fai", cwd))
            .read_text(encoding="utf-8")
            .splitlines()
        }
        if selection:
            bed = opts["outfile"] + ".bed"
            with open(_resolve(bed, cwd), "w", encoding="utf-8") as out:
                for chrom, spans in _selected_intervals_in_cwd(
                    selection, lengths, cwd
                ).items():
                    for start, end in spans:
                        out.write(f"{chrom}\t{start}\t{end}\n")
            regions = ["-R", bed]
        ploidy: list[str] = []
        if opts.get("haploid_contigs"):
            par: dict[str, list[tuple[int, int]]] = {}
            if opts.get("par_regions_bed"):
                lines = (
                    Path(_resolve(opts["par_regions_bed"], cwd))
                    .read_text(encoding="utf-8")
                    .splitlines()
                )
                if not lines:
                    raise RuntimeError("ValueError: OUT_OF_RANGE: EOF")
                for line in lines:
                    chrom, start_s, end_s = line.split()
                    par.setdefault(chrom, []).append((int(start_s), int(end_s)))
            table = opts["outfile"] + ".ploidy"
            with open(_resolve(table, cwd), "w", encoding="utf-8") as out:
                for chrom in opts["haploid_contigs"].split(","):
                    cursor = 0
                    for start, end in sorted(par.get(chrom, [])) + [
                        (lengths[chrom], lengths[chrom])
                    ]:
                        if start > cursor:
                            out.write(f"{chrom} {cursor + 1} {start} * 1\n")
                        cursor = end
                out.write("* * * * 2\n")
            ploidy = ["--ploidy-file", table]
        _run_mpileup_call(
            dv,
            ref=called["ref"],
            regions=regions,
            reads=called["reads"],
            ploidy=ploidy,
            output=opts["outfile"],
            env=env,
            cwd=cwd,
            fixploidy=bool(ploidy),
        )
        _index_vcf(dv, opts["outfile"], env=env, cwd=cwd)
        if opts.get("gvcf_outfile"):
            if not all(
                os.path.exists(_resolve(s, cwd))
                for s in _shard_names(opts["nonvariant_site_tfrecord_path"])
            ):
                raise RuntimeError(
                    "postprocess_variants: make_examples wrote no gVCF records"
                )
            _write_gvcf(
                dv,
                opts["outfile"],
                called["reads"],
                called["ref"],
                opts["gvcf_outfile"],
                regions[1] if regions else None,
                env=env,
                cwd=cwd,
            )

    try:
        code = _fail_here(dv, "postprocess_variants", None, write)
        if code is not None:
            return code, "", ""
        write()
    except RuntimeError as exc:
        return 1, "", f"{exc}\n"
    return 0, "", ""


_DIRECT_TOOLS = frozenset({"run_deepvariant", "postprocess_variants"})
_SHELL_TOOLS = frozenset({"call_variants", "postprocess_variants", "make_examples"})
_PARALLEL_TOOLS = frozenset({"parallel"})
_MAKE_EXAMPLES_TOOLS = frozenset({"make_examples"})


def map_container_command(dv: FakeDeepVariant, command: list[str]) -> list[str]:
    """Apply FakeDocker's container binary mapping without mutating ``command``."""
    if not command:
        return []
    head = command[0]
    for prefix in ("/opt/deepvariant/bin/", "/opt/bin/"):
        if head.startswith(prefix):
            rel = head[len(prefix) :]
            if rel and "/" not in rel and "\\" not in rel:
                return [str(dv.bin / rel), *command[1:]]
            return list(command)
    if command[:2] == ["/bin/bash", "-c"] and len(command) == 3:
        return [
            command[0],
            command[1],
            command[2].replace("/opt/deepvariant/bin/", str(dv.bin) + "/"),
        ]
    return list(command)


def _dv_binary_exists(dv_bin: Path, name: str) -> bool:
    return (dv_bin / name).is_file() or (dv_bin / f"{name}.cmd").is_file()


def _dv_tool_name(dv: FakeDeepVariant, exe: str, allowed: frozenset[str]) -> str | None:
    if not exe:
        return None
    dv_bin = dv.bin.resolve()
    if "/" not in exe and "\\" not in exe:
        return exe if exe in allowed and _dv_binary_exists(dv_bin, exe) else None
    candidate = Path(exe)
    if not candidate.is_absolute():
        return None
    name = candidate.name
    if name not in allowed or not _dv_binary_exists(dv_bin, name):
        return None
    try:
        return name if candidate.resolve() == dv_bin / name else None
    except OSError:
        return None


def _parse_parallel_script(
    dv: FakeDeepVariant, seq_part: str, parallel_part: str
) -> tuple[list[str], str | None, str | None, bool, list[str]] | None:
    try:
        seq_tokens = shlex.split(seq_part)
        args = shlex.split(parallel_part)
    except ValueError:
        return None
    if len(seq_tokens) != 3 or seq_tokens[0] != "seq":
        return None
    try:
        start, end = int(seq_tokens[1]), int(seq_tokens[2])
    except ValueError:
        return None
    if not args or _dv_tool_name(dv, args[0], _PARALLEL_TOOLS) != "parallel":
        return None
    args.pop(0)
    jobs: str | None = None
    joblog: str | None = None
    resume = False
    while args and args[0].startswith("-"):
        arg = args.pop(0)
        if arg == "--jobs":
            if not args:
                return None
            jobs = args.pop(0)
        elif arg == "--joblog":
            if not args:
                return None
            joblog = args.pop(0)
        elif arg == "--resume-failed":
            resume = True
        elif arg == "--halt":
            if not args:
                return None
            args.pop(0)
        elif arg not in ("-q", "--line-buffer"):
            return None
    if not args or _dv_tool_name(dv, args[0], _MAKE_EXAMPLES_TOOLS) != "make_examples":
        return None
    tasks = [str(i) for i in range(start, end + 1)]
    return tasks, jobs, joblog, resume, args


def _run_dv_parallel(
    dv: FakeDeepVariant,
    seq_part: str,
    parallel_part: str,
    env: dict[str, str],
    cwd: str | None = None,
) -> tuple[int, str, str] | None:
    parsed = _parse_parallel_script(dv, seq_part, parallel_part)
    if parsed is None:
        return None
    tasks, jobs, joblog, resume, args = parsed
    joblog_path = _resolve(joblog, cwd) if joblog else None
    done: set[str] = set()
    if joblog_path and resume and os.path.exists(joblog_path):
        for line in Path(joblog_path).read_text(encoding="utf-8").splitlines()[1:]:
            fields = line.split("\t")
            if fields[6] == "0":
                done.add(fields[0])
    elif joblog_path:
        Path(joblog_path).write_text(
            "Seq\tHost\tStarttime\tJobRuntime\tSend\tReceive\tExitval\tSignal\tCommand\n",
            encoding="utf-8",
        )
    ran: list[str] = []
    code = 0
    err = ""
    for task in tasks:
        if task in done:
            continue
        ran.append(task)
        command = [task if a == "{}" else a for a in args]
        if len(" ".join(command).encode()) >= 131_072:
            return 1, "", "parallel: Error: Command line too long\n"
        code, _, err = _run_dv_make_examples(dv, command[1:], env, cwd=cwd)
        if joblog_path:
            with open(joblog_path, "a", encoding="utf-8") as out:
                out.write(f"{task}\t:\t0\t0\t0\t0\t{code}\t0\t{' '.join(command)}\n")
        if code:
            break
    _dv_log(
        dv,
        {
            "tool": "parallel",
            "jobs": jobs,
            "joblog": joblog,
            "resume_failed": resume,
            "tasks": ran,
        },
    )
    return code, "", err


def can_run_dv_command(dv: FakeDeepVariant, command: list[str]) -> bool:
    if command[:2] == ["/bin/bash", "-c"] and len(command) == 3:
        script = command[2].strip()
        if script.startswith("time "):
            script = script[len("time ") :].strip()
        if " | " in script:
            left, right = script.split(" | ", 1)
            return _parse_parallel_script(dv, left.strip(), right.strip()) is not None
        try:
            tokens = shlex.split(script)
        except ValueError:
            return False
        return bool(tokens) and _dv_tool_name(dv, tokens[0], _SHELL_TOOLS) is not None
    return bool(command) and _dv_tool_name(dv, command[0], _DIRECT_TOOLS) is not None


def run_dv_command(
    dv: FakeDeepVariant,
    command: list[str],
    env: dict[str, str],
    *,
    cwd: str | None = None,
) -> tuple[int, str, str] | None:
    try:
        if command[:2] == ["/bin/bash", "-c"] and len(command) == 3:
            script = command[2].strip()
            if script.startswith("time "):
                script = script[len("time ") :].strip()
            if " | " in script:
                left, right = script.split(" | ", 1)
                return _run_dv_parallel(dv, left.strip(), right.strip(), env, cwd=cwd)
            try:
                tokens = shlex.split(script)
            except ValueError:
                return None
            if not tokens:
                return None
            tool = _dv_tool_name(dv, tokens[0], _SHELL_TOOLS)
            if tool == "call_variants":
                return _run_dv_call_variants(dv, tokens[1:], env, cwd=cwd)
            if tool == "postprocess_variants":
                return _run_dv_postprocess_variants(dv, tokens[1:], env, cwd=cwd)
            if tool == "make_examples":
                return _run_dv_make_examples(dv, tokens[1:], env, cwd=cwd)
            return None
        if not command:
            return None
        tool = _dv_tool_name(dv, command[0], _DIRECT_TOOLS)
        if tool == "run_deepvariant":
            return _run_dv_run_deepvariant(dv, command[1:], env)
        if tool == "postprocess_variants":
            return _run_dv_postprocess_variants(dv, command[1:], env, cwd=cwd)
        return None
    except _ChildCommandError as exc:
        return 1, "", str(exc)


def _run_wgse_dv_run(
    binary: str,
    argv: list[str],
    opts: dict[str, str],
    cwd: str | None,
) -> tuple[int, str, str]:
    if "--dry_run=true" not in argv:
        return 1, "", "this fake only plans: give --dry_run=true\n"
    for flag in ("checkpoint", "small_model_path"):
        if not os.path.exists(_resolve(opts[flag], cwd)):
            return 1, "", f"--{flag}: {opts[flag]} not found\n"
    work, shards = opts["intermediate_results_dir"], int(opts["num_shards"])
    examples = f"{work}/examples.tfrecord@{shards}.gz"
    small = f"{work}/small_cvo.tfrecord@{shards}"
    regions = f" '--regions={opts['regions']}'" if "regions" in opts else ""
    batch = f" --batch_size={opts['batch_size']}" if "batch_size" in opts else ""
    ploidy = "".join(
        f" '--{flag}={opts[flag]}'"
        for flag in ("haploid_contigs", "par_regions_bed")
        if flag in opts
    )
    for flag in ("inference_backend", "cpu_threads"):
        if flag in opts:
            batch += f" --{flag}={opts[flag]}"
    self_path = os.path.abspath(binary)
    commands = [
        f"{self_path} make_examples --reads={opts['reads']} --ref={opts['ref']} "
        f"--examples={examples} --threads={shards} "
        f"--small_model={opts['small_model_path']} "
        f"--small_model_cvo_outfile={small}{regions}{ploidy}",
        f"{self_path} call_variants --examples={examples} --outfile={work}/cvo.tfrecord "
        f"--checkpoint={opts['checkpoint']}{batch}",
        f"{self_path} postprocess_variants --infile={small},{work}/cvo.tfrecord "
        f"--ref={opts['ref']} --output_vcf_outfile={opts['output_vcf']}{ploidy}"
        + (f" --gvcf_outfile={opts['output_gvcf']}" if "output_gvcf" in opts else ""),
    ]
    out = (
        "".join(f"\n***** Running the command:*****\n{c}\n\n" for c in commands) + "\n"
    )
    return 0, out, ""


def _run_wgse_dv_make_examples(
    dv: FakeDeepVariant,
    opts: dict[str, str],
    env: dict[str, str],
    cwd: str | None,
) -> tuple[int, str, str]:
    reads, ref = opts["reads"], opts["ref"]
    resolved_reads = _resolve(reads, cwd)
    if not any(os.path.exists(resolved_reads + s) for s in (".bai", ".crai", ".csi")):
        return (
            1,
            "",
            f"[E::idx_find_and_load] Could not retrieve index file for '{reads}'\n",
        )
    # Native make_examples doesn't use --ref for CRAM decoding (#1061).
    with open(resolved_reads, "rb") as source:
        is_cram = source.read(4) == b"CRAM"
    validated = False
    if not is_cram and _pysam is not None and _is_real_samtools(dv):
        try:
            reads_sha = _file_sha256(resolved_reads)
            if reads_sha in _VALID_BAM_CACHE:
                validated = True
            else:
                with _pysam.AlignmentFile(resolved_reads, "rb") as aln:
                    for _ in aln.fetch(until_eof=True):
                        pass
                _VALID_BAM_CACHE.add(reads_sha)
                validated = True
        except Exception:
            validated = False
    if not validated:
        _run_child([dv.samtools, "view", reads], env=env, cwd=cwd)
    for selection in (opts.get("regions") or "").split():
        if selection.endswith((".bed", ".bed.gz")):
            if not os.path.isfile(_resolve(selection, cwd)):
                return 1, "", f"Cannot open regions BED {selection}\n"
        elif not re.fullmatch(r"\S+:\d+-\d+", selection):
            return 1, "", f"make_examples: can't parse region {selection}\n"

    def write() -> None:
        for shard in _shard_names(opts["examples"]):
            with open(_resolve(shard, cwd), "w", encoding="utf-8") as out:
                json.dump(
                    {"ref": ref, "reads": reads, "regions": opts.get("regions")}, out
                )
        stem, n = opts["small_model_cvo_outfile"].split("@")
        for i in range(int(n)):
            open(
                _resolve(f"{stem}-{i:05d}-of-{int(n):05d}", cwd), "w", encoding="utf-8"
            ).close()

    code = _fail_here(dv, "make_examples", None, write)
    if code is not None:
        return code, "", ""
    write()
    return 0, "", ""


def _run_wgse_dv_call_variants(
    dv: FakeDeepVariant,
    opts: dict[str, str],
    cwd: str | None,
) -> tuple[int, str, str]:
    shards = _shard_names(opts["examples"])
    if not all(os.path.exists(_resolve(s, cwd)) for s in shards):
        return 1, "", f"call_variants: missing examples {opts['examples']}\n"

    def write() -> None:
        with (
            open(_resolve(shards[0], cwd), encoding="utf-8") as source,
            open(_resolve(opts["outfile"], cwd), "w", encoding="utf-8") as out,
        ):
            out.write(source.read())

    code = _fail_here(dv, "call_variants", None, write)
    if code is not None:
        return code, "", ""
    write()
    return 0, "", ""


def _run_wgse_dv_postprocess_variants(
    dv: FakeDeepVariant,
    opts: dict[str, str],
    env: dict[str, str],
    cwd: str | None,
) -> tuple[int, str, str]:
    infile = opts["infile"].split(",")[-1]
    with open(_resolve(infile, cwd), encoding="utf-8") as source:
        called = json.load(source)

    def write() -> None:
        regions: list[str] = []
        if called.get("regions"):
            with open(_resolve(called["ref"] + ".fai", cwd), encoding="utf-8") as fai:
                lengths = {r.split()[0]: int(r.split()[1]) for r in fai}
            bed = opts["output_vcf_outfile"] + ".bed"
            with open(_resolve(bed, cwd), "w", encoding="utf-8") as out:
                for chrom, spans in _selected_intervals_in_cwd(
                    called["regions"], lengths, cwd
                ).items():
                    for start, end in spans:
                        out.write(f"{chrom}\t{start}\t{end}\n")
            regions = ["-R", bed]
        _run_mpileup_call(
            dv,
            ref=called["ref"],
            regions=regions,
            reads=called["reads"],
            ploidy=[],
            output=opts["output_vcf_outfile"],
            env=env,
            cwd=cwd,
        )
        if opts.get("gvcf_outfile"):
            _write_gvcf(
                dv,
                opts["output_vcf_outfile"],
                called["reads"],
                called["ref"],
                opts["gvcf_outfile"],
                regions[1] if regions else None,
                env=env,
                cwd=cwd,
            )

    code = _fail_here(dv, "postprocess_variants", None, write)
    if code is not None:
        return code, "", ""
    write()
    return 0, "", ""


def run_wgse_dv_command(
    dv: FakeDeepVariant,
    binary: str,
    argv: list[str],
    env: dict[str, str],
    *,
    cwd: str | None = None,
) -> tuple[int, str, str] | None:
    """In-process equivalent of ``_DV_WGSE`` in ``tests/fakes/deepvariant.py``."""
    if argv == ["--version"]:
        st = dv_state(dv)
        out = (
            f"wgse-deepvariant {st.get('wgse_version', '0.1.1')} "
            "(DeepVariant 1.10.0, build fake)\n"
            "native port — x86_64, Linux (call_variants: ONNX Runtime 1.31.1, "
            f"{st.get('wgse_backends', 'CUDA or CPU')})\n"
        )
        return 0, out, ""
    if not argv:
        return None
    command = argv[0]
    opts = _dv_options([a for a in argv[1:] if a != "--dry_run=true"])
    regions_bed = (
        Path(_resolve(opts["regions"], cwd)).read_text(encoding="utf-8")
        if opts.get("regions", "").endswith(".bed")
        else None
    )
    _dv_log(
        dv,
        {
            "tool": f"wgse-deepvariant {command}",
            "opts": opts,
            "regions_bed": regions_bed,
        },
    )
    if (py_err := _own_python_error(env)) is not None:
        return py_err
    try:
        if command == "run":
            return _run_wgse_dv_run(binary, argv, opts, cwd)
        if command == "make_examples":
            return _run_wgse_dv_make_examples(dv, opts, env, cwd)
        if command == "call_variants":
            return _run_wgse_dv_call_variants(dv, opts, cwd)
        if command == "postprocess_variants":
            return _run_wgse_dv_postprocess_variants(dv, opts, env, cwd)
    except _ChildCommandError as exc:
        return 1, "", str(exc)
    return 1, "", f"wgse-deepvariant: unknown command {command}\n"
