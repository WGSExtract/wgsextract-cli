"""In-process DeepVariant stage runners matching tests/fakes/deepvariant.py."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from tests.fakes.deepvariant import FakeDeepVariant


def dv_state(dv: FakeDeepVariant) -> dict[str, Any]:
    return cast(
        dict[str, Any], json.loads((dv.root / "state.json").read_text(encoding="utf-8"))
    )


def needs_real_subprocess(dv: FakeDeepVariant) -> bool:
    failure = dv_state(dv).get("fail")
    return bool(failure and (failure.get("oom") or failure.get("interrupt")))


def _resolve(path: str, cwd: str | None) -> str:
    return os.path.join(cwd, path) if cwd and not os.path.isabs(path) else path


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
    cwd: str | None = None,
) -> None:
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
    depth = subprocess.run(
        [
            dv.samtools,
            "depth",
            "-aa",
            "--reference",
            ref,
            *(["-b", bed] if bed else []),
            reads,
        ],
        capture_output=True,
        text=True,
        check=True,
        cwd=cwd,
    ).stdout
    header = subprocess.run(
        [dv.bcftools, "view", "-h", vcf],
        capture_output=True,
        text=True,
        check=True,
        cwd=cwd,
    ).stdout.splitlines()
    records = subprocess.run(
        [dv.bcftools, "view", "-H", vcf],
        capture_output=True,
        text=True,
        check=True,
        cwd=cwd,
    ).stdout.splitlines()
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
    subprocess.run(
        [dv.bcftools, "sort", "-Oz", "-o", out, unsorted],
        check=True,
        capture_output=True,
        cwd=cwd,
    )
    os.unlink(_resolve(unsorted, cwd))
    subprocess.run([dv.bcftools, "index", "-t", out], check=True, cwd=cwd)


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
        view = subprocess.run(
            [dv.samtools, "view", "-T", ref, reads],
            capture_output=True,
            text=True,
            check=True,
            cwd=cwd,
        )
        _dv_log(
            dv,
            {
                "tool": "make_examples",
                "reads": reads,
                "cram_version": version,
                "names": sorted(
                    line.split("\t")[0] for line in view.stdout.splitlines()
                ),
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
            from wgsextract_cli.core.region_selection import selected_intervals

            bed = opts["outfile"] + ".bed"
            with open(_resolve(bed, cwd), "w", encoding="utf-8") as out:
                for chrom, spans in selected_intervals(selection, lengths).items():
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
        mpileup = subprocess.Popen(
            [
                dv.bcftools,
                "mpileup",
                "-f",
                called["ref"],
                *regions,
                "-Ou",
                called["reads"],
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=cwd,
        )
        output = opts["outfile"] + ".haploid.vcf.gz" if ploidy else opts["outfile"]
        try:
            subprocess.run(
                [dv.bcftools, "call", *ploidy, "-mv", "-Oz", "-o", output],
                stdin=mpileup.stdout,
                stderr=subprocess.DEVNULL,
                check=True,
                cwd=cwd,
            )
        finally:
            if mpileup.stdout is not None:
                mpileup.stdout.close()
            mpileup.wait()
        if ploidy:
            subprocess.run(
                [
                    dv.bcftools,
                    "+fixploidy",
                    output,
                    "-Oz",
                    "-o",
                    opts["outfile"],
                    "--",
                    "-f",
                    "2",
                ],
                stderr=subprocess.DEVNULL,
                check=True,
                cwd=cwd,
            )
        subprocess.run(
            [dv.bcftools, "index", "-t", opts["outfile"]],
            stderr=subprocess.DEVNULL,
            check=True,
            cwd=cwd,
        )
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
