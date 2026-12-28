"""Test stand-ins for deepvariant."""

import json
from pathlib import Path
from typing import Any

from tests.fake_tool_launchers import python_tool

# What DeepVariant's tools share: the fake's state and log, its options, and
# the failures a test asks for.
_DV_COMMON = r"""
import json, os, re, select, shlex, signal, subprocess, sys, time


def state():
    with open(os.path.join(ROOT, "state.json")) as source:
        return json.load(source)


def safe_kill_pid(pid, sig):
    if type(pid) is not int or pid <= 1 or pid > 0x7FFFFFFF:
        raise ValueError(f"Refusing to signal invalid POSIX pid: {pid!r}")
    os.kill(pid, sig)


def log(record):
    with open(os.path.join(ROOT, "runs.jsonl"), "a") as out:
        out.write(json.dumps(record) + "\n")


def options(argv):
    opts, i = {}, 0
    while i < len(argv):
        name, eq, value = argv[i][2:].partition("=")
        if eq:
            opts[name], i = value, i + 1
        else:
            opts[name], i = argv[i + 1], i + 2
    return opts


def own_python():
    # DeepVariant runs its own Python, which our PYTHONPATH would break.
    if os.environ.get("PYTHONPATH"):
        sys.exit("ImportError: DeepVariant's Python loaded modules from PYTHONPATH")


def shard_names(examples):
    stem, shards, suffix = re.fullmatch(r"(.*)@(\d+)(|\..*)", examples).groups()
    return [f"{stem}-{i:05d}-of-{int(shards):05d}{suffix}" for i in range(int(shards))]


def fail_here(stage, task=None, write=lambda: None):
    failure = state()["fail"]
    if not failure or failure["stage"] != stage:
        return
    if failure.get("task") is not None and failure["task"] != task:
        return
    if failure["write"]:
        write()
    if failure["oom"]:
        open(os.path.join(os.environ["FAKE_OOM_DIR"], os.environ["FAKE_CONTAINER"]), "w").close()
    if failure["interrupt"]:
        safe_kill_pid(failure["interrupt"], signal.SIGINT)
        time.sleep(30)
    sys.exit(137)


def write_gvcf(vcf, reads, ref, out, bed=None):
    # As DeepVariant: the VCF's records, and 0/0 blocks over every other base
    # it assessed, binned by GQ: 50 at 10 reads or more, 5 below, and 0 (with
    # MIN_DP 0) where no read covers it.
    sequence, name = {}, None
    for line in open(ref):
        if line.startswith(">"):
            name = line[1:].split()[0]
            sequence[name] = []
        else:
            sequence[name].append(line.strip())
    sequence = {k: "".join(v) for k, v in sequence.items()}
    depth = subprocess.run(
        [SAMTOOLS, "depth", "-aa", "--reference", ref, *(["-b", bed] if bed else []), reads],
        capture_output=True, text=True, check=True).stdout
    header = subprocess.run([BCFTOOLS, "view", "-h", vcf], capture_output=True, text=True,
                            check=True).stdout.splitlines()
    records = subprocess.run([BCFTOOLS, "view", "-H", vcf], capture_output=True, text=True,
                             check=True).stdout.splitlines()
    called = {(r.split("\t")[0], int(r.split("\t")[1]) + i)
              for r in records for i in range(len(r.split("\t")[3]))}
    blocks = []
    for line in depth.splitlines():
        chrom, pos, reads_here = line.split("\t")
        pos, reads_here = int(pos), int(reads_here)
        if (chrom, pos) in called:
            continue
        gq = 50 if reads_here >= 10 else 5 if reads_here else 0
        last = blocks[-1] if blocks else None
        if last and last[0] == chrom and last[2] == pos - 1 and last[4] == gq:
            last[2], last[3] = pos, min(last[3], reads_here)
        else:
            blocks.append([chrom, pos, pos, reads_here, gq])
    rows = [f"{c}\t{a}\t.\t{sequence[c][a - 1]}\t<*>\t0\t.\tEND={b}\tGT:GQ:MIN_DP\t"
            f"0/0:{gq}:{d}" for c, a, b, d, gq in blocks]
    extra = ['##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
             '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
             '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum DP">',
             '##ALT=<ID=*,Description="Any other allele">']
    text = "\n".join(header[:-1] + extra + header[-1:] + records + rows) + "\n"
    unsorted = out + ".unsorted.vcf"
    open(unsorted, "w").write(text)
    subprocess.run([BCFTOOLS, "sort", "-Oz", "-o", out, unsorted], check=True,
                   capture_output=True)
    os.unlink(unsorted)
    subprocess.run([BCFTOOLS, "index", "-t", out], check=True)
"""

_DV_RUN_DEEPVARIANT = r"""
opts = options([a for a in sys.argv[1:] if a != "--dry_run=true"])
ready, _, _ = select.select([0], [], [], 0.5)
stdin_closed = bool(ready) and os.read(0, 1) == b""
log({"tool": "run_deepvariant", "opts": opts, "stdin_closed": stdin_closed,
     "env": {k: os.environ.get(k) for k in ("HOME", "TMPDIR")}})
own_python()
# Its GNU parallel reads stdin: an open one would make the run wait.
if not stdin_closed:
    sys.exit("parallel: stdin is still open")
if "--dry_run=true" not in sys.argv:
    sys.exit("this fake only plans: give --dry_run=true")
image = os.environ.get("FAKE_DV_IN_IMAGE")
bindir = "/opt/deepvariant/bin" if image else os.path.dirname(os.path.abspath(sys.argv[0]))
work, shards = opts["intermediate_results_dir"], int(opts["num_shards"])
examples = f"{work}/make_examples.tfrecord@{shards}.gz"
outputs = f"{work}/call_variants_output.tfrecord.gz"
regions = f' --regions "{opts["regions"]}"' if "regions" in opts else ""
ploidy = "".join(
    f' --{flag} "{opts[flag]}"' for flag in ("haploid_contigs", "par_regions_bed")
    if flag in opts
)
model = opts.get("customized_model", f"/opt/models/{opts['model_type'].lower()}")
extra = {}
for flag in ("call_variants_extra_args", "postprocess_variants_extra_args"):
    if flag in opts:
        extra[flag] = "".join(
            f' --{k} "{v}"' for k, v in (kv.split("=") for kv in opts[flag].split(","))
        )
gvcf = make_gvcf = ""
if "output_gvcf" in opts:
    nonvariant = f"{work}/gvcf.tfrecord@{shards}.gz"
    make_gvcf = f' --gvcf "{nonvariant}"'
    gvcf = (f' --nonvariant_site_tfrecord_path "{nonvariant}"'
            f' --gvcf_outfile "{opts["output_gvcf"]}"')
commands = [
    f"time seq 0 {shards - 1} | parallel -q --halt 2 --line-buffer {bindir}/make_examples "
    f'--mode calling --ref "{opts["ref"]}" --reads "{opts["reads"]}" '
    f'--examples "{examples}"{make_gvcf}{regions} --task {{}}',
    f'time {bindir}/call_variants --outfile "{outputs}" --examples "{examples}" '
    f'--checkpoint "{model}"{extra.get("call_variants_extra_args", "")}',
    f'time {bindir}/postprocess_variants --ref "{opts["ref"]}" --infile "{outputs}" '
    f'--outfile "{opts["output_vcf"]}" --cpus "{opts.get("postprocess_cpus", shards)}"'
    f'{extra.get("postprocess_variants_extra_args", "")}{ploidy}{gvcf}',
]
print("".join(f"\n***** Running the command:*****\n{c}\n\n" for c in commands))
"""

_DV_PARALLEL = r"""
args, jobs, joblog, resume = sys.argv[1:], None, None, False
while args[0].startswith("-"):
    arg = args.pop(0)
    if arg == "--jobs":
        jobs = args.pop(0)
    elif arg == "--joblog":
        joblog = args.pop(0)
    elif arg == "--resume-failed":
        resume = True
    elif arg == "--halt":
        args.pop(0)
done = set()
if joblog and resume and os.path.exists(joblog):
    for line in open(joblog).read().splitlines()[1:]:
        fields = line.split("\t")
        if fields[6] == "0":
            done.add(fields[0])
elif joblog:
    with open(joblog, "w") as out:
        out.write("Seq\tHost\tStarttime\tJobRuntime\tSend\tReceive\tExitval\tSignal\tCommand\n")
ran, code = [], 0
for task in sys.stdin.read().split():
    if task in done:
        continue
    ran.append(task)
    command = [task if a == "{}" else a for a in args]
    # GNU parallel inside the Linux image cannot launch commands this large.
    if len(" ".join(command).encode()) >= 131_072:
        sys.exit("parallel: Error: Command line too long")
    code = subprocess.run(command, stdin=subprocess.DEVNULL).returncode
    if joblog:
        with open(joblog, "a") as out:
            out.write(f"{task}\t:\t0\t0\t0\t0\t{code}\t0\t{' '.join(command)}\n")
    if code:
        break  # --halt 2: stop at the first failure
log({"tool": "parallel", "jobs": jobs, "joblog": joblog, "resume_failed": resume, "tasks": ran})
sys.exit(code)
"""

_DV_MAKE_EXAMPLES = r"""
opts = options(sys.argv[1:])
own_python()
task, reads, ref = int(opts["task"]), opts["reads"], opts["ref"]
with open(reads, "rb") as source:
    head = source.read(6)
version = list(head[4:6]) if head[:4] == b"CRAM" else None
if version and version >= [3, 1] and not state().get("cram31"):
    # The images' htslib 1.18 can't decode some valid CRAM 3.1 blocks.
    sys.exit("[E::rans_uncompress_O1_4x16] Failed to decode a CRAM 3.1 block")
if not any(os.path.exists(reads + s) for s in (".bai", ".crai", ".csi")):
    sys.exit(f"[E::idx_find_and_load] Could not retrieve index file for '{reads}'")
for selection in (opts.get("regions") or "").split():
    if selection.endswith((".bed", ".bed.gz", ".bedpe")) and not os.path.isfile(selection):
        sys.exit(f"ValueError: Not found: Could not open {selection}")
if task == 0:
    view = subprocess.run([SAMTOOLS, "view", "-T", ref, reads], capture_output=True, text=True, check=True)
    log({"tool": "make_examples", "reads": reads, "cram_version": version,
         "names": sorted(line.split("\t")[0] for line in view.stdout.splitlines()),
         "regions": opts.get("regions"), "tmpdir": os.environ.get("TMPDIR")})
shard = shard_names(opts["examples"])[task]


def write():
    with open(shard, "w") as out:
        json.dump({"ref": ref, "reads": reads, "regions": opts.get("regions")}, out)
    if opts.get("gvcf"):
        open(shard_names(opts["gvcf"])[task], "w").close()


fail_here("make_examples", task, write)
write()
"""

_DV_CALL_VARIANTS = r"""
opts = options(sys.argv[1:])
own_python()
shards = shard_names(opts["examples"])
if not all(os.path.exists(s) for s in shards):
    sys.exit(f"ValueError: Cannot find matching files with the pattern {opts['examples']}")
log({"tool": "call_variants", "opts": opts})


def write():
    with open(shards[0]) as source, open(opts["outfile"], "w") as out:
        out.write(source.read())


fail_here("call_variants", None, write)
write()
"""

_DV_POSTPROCESS_VARIANTS = r"""
if sys.argv[1:] == ["--helpfull"]:
    print(state()["helpfull"])
    sys.exit(0)
opts = options(sys.argv[1:])
own_python()
log({"tool": "postprocess_variants", "opts": opts})
with open(opts["infile"]) as source:
    called = json.load(source)


def write():
    selection = called.get("regions")
    regions = []
    lengths = dict((r.split()[0], int(r.split()[1]))
                   for r in open(called["ref"] + ".fai"))
    if selection:
        from wgsextract_cli.core.region_selection import selected_intervals
        bed = opts["outfile"] + ".bed"
        with open(bed, "w") as out:
            for chrom, spans in selected_intervals(selection, lengths).items():
                for start, end in spans:
                    out.write(f"{chrom}\t{start}\t{end}\n")
        regions = ["-R", bed]
    ploidy = []
    if opts.get("haploid_contigs"):
        par = {}
        if opts.get("par_regions_bed"):
            lines = open(opts["par_regions_bed"]).read().splitlines()
            if not lines:
                sys.exit("ValueError: OUT_OF_RANGE: EOF")
            for line in lines:
                chrom, start, end = line.split()
                par.setdefault(chrom, []).append((int(start), int(end)))
        table = opts["outfile"] + ".ploidy"
        with open(table, "w") as out:
            for chrom in opts["haploid_contigs"].split(","):
                cursor = 0
                for start, end in sorted(par.get(chrom, [])) + [(lengths[chrom], lengths[chrom])]:
                    if start > cursor:
                        out.write(f"{chrom} {cursor + 1} {start} * 1\n")
                    cursor = end
            out.write("* * * * 2\n")
        ploidy = ["--ploidy-file", table]
    mpileup = subprocess.Popen(
        [BCFTOOLS, "mpileup", "-f", called["ref"], *regions, "-Ou", called["reads"]], stdout=subprocess.PIPE
    )
    output = opts["outfile"] + ".haploid.vcf.gz" if ploidy else opts["outfile"]
    subprocess.run([BCFTOOLS, "call", *ploidy, "-mv", "-Oz", "-o", output], stdin=mpileup.stdout, check=True)
    if ploidy:
        # Google's haploid recalibration retains homozygous diploid GT encoding.
        subprocess.run([BCFTOOLS, "+fixploidy", output, "-Oz", "-o", opts["outfile"],
                        "--", "-f", "2"], check=True)
    subprocess.run([BCFTOOLS, "index", "-t", opts["outfile"]], check=True)
    if opts.get("gvcf_outfile"):
        if not all(map(os.path.exists, shard_names(opts["nonvariant_site_tfrecord_path"]))):
            sys.exit("postprocess_variants: make_examples wrote no gVCF records")
        write_gvcf(opts["outfile"], called["reads"], called["ref"], opts["gvcf_outfile"],
                   regions[1] if regions else None)


fail_here("postprocess_variants", None, write)
write()
"""


_DV_WGSE = r"""
argv = sys.argv[1:]
if argv == ["--version"]:
    print(f"wgse-deepvariant {state().get('wgse_version', '0.1.1')} (DeepVariant 1.10.0, build fake)")
    print(f"native port — x86_64, Linux (call_variants: ONNX Runtime 1.31.1, {state().get('wgse_backends', 'CUDA or CPU')})")
    sys.exit(0)
command, opts = argv[0], options([a for a in argv[1:] if a != "--dry_run=true"])


def count_path(path):
    return os.path.join(os.path.dirname(path), f".{os.path.basename(path)}.wgse-count")


def write_count(path, records):
    with open(count_path(path), "w") as out:
        out.write(f"{records} {os.path.getsize(path)}\n")


def require_counts(paths):
    for path in paths:
        if not os.path.exists(count_path(path)):
            sys.exit(f"Missing record count file {count_path(path)} for {path}")


log({"tool": f"wgse-deepvariant {command}", "opts": opts,
     "regions_bed": open(opts["regions"]).read() if opts.get("regions", "").endswith(".bed") else None})
own_python()
self = os.path.abspath(sys.argv[0])
if command == "run":
    if "--dry_run=true" not in argv:
        sys.exit("this fake only plans: give --dry_run=true")
    for flag in ("checkpoint", "small_model_path"):
        if not os.path.exists(opts[flag]):
            sys.exit(f"--{flag}: {opts[flag]} not found")
    work, shards = opts["intermediate_results_dir"], int(opts["num_shards"])
    examples, small = f"{work}/examples.tfrecord@{shards}.gz", f"{work}/small_cvo.tfrecord@{shards}"
    regions = " " + shlex.quote("--regions=" + opts["regions"]) if "regions" in opts else ""
    batch = f" --batch_size={opts['batch_size']}" if "batch_size" in opts else ""
    ploidy = "".join(
        f" '--{flag}={opts[flag]}'" for flag in ("haploid_contigs", "par_regions_bed")
        if flag in opts
    )
    for flag in ("inference_backend", "cpu_threads"):
        if flag in opts:
            batch += f" --{flag}={opts[flag]}"
    # As the real program, which quotes each argument that needs it.
    q = shlex.quote
    commands = [
        f"{q(self)} make_examples {q('--reads=' + opts['reads'])} {q('--ref=' + opts['ref'])} {q('--examples=' + examples)} "
        f"--threads={shards} {q('--small_model=' + opts['small_model_path'])} {q('--small_model_cvo_outfile=' + small)}{regions}{ploidy}",
        f"{q(self)} call_variants {q('--examples=' + examples)} {q('--outfile=' + work + '/cvo.tfrecord')} "
        f"{q('--checkpoint=' + opts['checkpoint'])}{batch}",
        f"{q(self)} postprocess_variants {q('--infile=' + small + ',' + work + '/cvo.tfrecord')} {q('--ref=' + opts['ref'])} "
        f"{q('--output_vcf_outfile=' + opts['output_vcf'])}{ploidy}"
        + (f" {q('--gvcf_outfile=' + opts['output_gvcf'])}" if "output_gvcf" in opts else ""),
    ]
    print("".join(f"\n***** Running the command:*****\n{c}\n\n" for c in commands))
elif command == "make_examples":
    reads, ref = opts["reads"], opts["ref"]
    if not any(os.path.exists(reads + s) for s in (".bai", ".crai", ".csi")):
        sys.exit(f"[E::idx_find_and_load] Could not retrieve index file for '{reads}'")
    # Native make_examples doesn't use --ref for CRAM decoding (#1061).
    subprocess.run([SAMTOOLS, "view", reads], stdout=subprocess.DEVNULL, check=True)
    for selection in (opts.get("regions") or "").split():
        if selection.endswith((".bed", ".bed.gz")):
            if not os.path.isfile(selection):
                sys.exit(f"Cannot open regions BED {selection}")
        elif not re.fullmatch(r"\S+:\d+-\d+", selection):
            sys.exit(f"make_examples: can't parse region {selection}")


    def write():
        for shard in shard_names(opts["examples"]):
            with open(shard, "w") as out:
                json.dump({"ref": ref, "reads": reads, "regions": opts.get("regions")}, out)
            write_count(shard, 1)
        for shard in shard_names(opts["small_model_cvo_outfile"]):
            open(shard, "w").close()
            write_count(shard, 0)


    fail_here("make_examples", None, write)
    write()
elif command == "call_variants":
    shards = shard_names(opts["examples"])
    if not all(os.path.exists(s) for s in shards):
        sys.exit(f"call_variants: missing examples {opts['examples']}")
    require_counts(shards)


    def write():
        with open(shards[0]) as source, open(opts["outfile"], "w") as out:
            out.write(source.read())
        write_count(opts["outfile"], 1)


    fail_here("call_variants", None, write)
    write()
elif command == "postprocess_variants":
    small, _, calls = opts["infile"].rpartition(",")
    require_counts([*(shard_names(small) if small else []), calls])
    with open(calls) as source:
        called = json.load(source)


    def write():
        regions = []
        if called.get("regions"):
            from wgsextract_cli.core.region_selection import selected_intervals
            lengths = dict((r.split()[0], int(r.split()[1]))
                           for r in open(called["ref"] + ".fai"))
            bed = opts["output_vcf_outfile"] + ".bed"
            with open(bed, "w") as out:
                for chrom, spans in selected_intervals(called["regions"], lengths, commas=False).items():
                    for start, end in spans:
                        out.write(f"{chrom}\t{start}\t{end}\n")
            regions = ["-R", bed]
        mpileup = subprocess.Popen(
            [BCFTOOLS, "mpileup", "-f", called["ref"], *regions, "-Ou", called["reads"]], stdout=subprocess.PIPE
        )
        subprocess.run([BCFTOOLS, "call", "-mv", "-Oz", "-o", opts["output_vcf_outfile"]], stdin=mpileup.stdout, check=True)
        if opts.get("gvcf_outfile"):
            write_gvcf(opts["output_vcf_outfile"], called["reads"], called["ref"],
                       opts["gvcf_outfile"], regions[1] if regions else None)


    fail_here("postprocess_variants", None, write)
    write()
else:
    sys.exit(f"wgse-deepvariant: unknown command {command}")
"""


class FakeDeepVariant:
    """DeepVariant's run_deepvariant and stage tools in ``root/bin``, as a
    local install has them and its image runs them (see FakeDocker).

    run_deepvariant --dry_run=true prints its stage commands; make_examples
    runs under a GNU parallel that keeps a job log, and like the images'
    htslib 1.18 can't read CRAM 3.1 unless enabled for a test;
    postprocess_variants calls the reads with bcftools.
    Each tool fails if our PYTHONPATH leaks into it, and
    run_deepvariant if stdin is open. ``fail`` makes a stage die; ``runs``
    are what each tool was asked to do.
    """

    def __init__(self, root: Path, samtools: str, bcftools: str) -> None:
        self.root, self.bin = root, root / "bin"
        self.samtools, self.bcftools = samtools, bcftools
        self.bin.mkdir(parents=True)
        self._state: dict[str, object] = {
            "fail": None,
            "helpfull": "  --num_partitions: ...",
        }
        self._save()
        header = (
            f"ROOT = {str(root)!r}\nSAMTOOLS = {samtools!r}\nBCFTOOLS = {bcftools!r}\n"
            + _DV_COMMON
        )
        for name, body in (
            ("run_deepvariant", _DV_RUN_DEEPVARIANT),
            ("parallel", _DV_PARALLEL),
            ("make_examples", _DV_MAKE_EXAMPLES),
            ("call_variants", _DV_CALL_VARIANTS),
            ("postprocess_variants", _DV_POSTPROCESS_VARIANTS),
        ):
            python_tool(self.bin, name, header + body)
        # WGS Extract's Apple Silicon build, in its own folder: on PATH only
        # where a test puts it there.
        self.native_bin = root / "native-bin"
        self.native_bin.mkdir()
        python_tool(self.native_bin, "wgse-deepvariant", header + _DV_WGSE)

    def _save(self) -> None:
        (self.root / "state.json").write_text(json.dumps(self._state), encoding="utf-8")

    def fail(
        self,
        stage: str | None,
        *,
        task: int | None = None,
        write: bool = True,
        oom: bool = False,
        interrupt: int | None = None,
    ) -> None:
        """Make ``stage`` (shard ``task`` of make_examples) exit 137, after
        writing its output if ``write``; ``oom`` as an OOM kill in its
        container, ``interrupt`` after sending SIGINT to that PID (Ctrl-C).
        None stops failing."""
        self._state["fail"] = stage and {
            "stage": stage, "task": task, "write": write, "oom": oom,
            "interrupt": interrupt,
        }  # fmt: skip
        self._save()

    def set_native_version(self, version: str, backends: str = "CUDA or CPU") -> None:
        """The version wgse-deepvariant --version reports, and its Linux
        build's call_variants backends ("CPU only" for the cpu package)."""
        self._state["wgse_version"] = version
        self._state["wgse_backends"] = backends
        self._save()

    def set_helpfull(self, text: str) -> None:
        """What postprocess_variants --helpfull prints."""
        self._state["helpfull"] = text
        self._save()

    def enable_cram31(self) -> None:
        """Use real samtools and bcftools to read CRAM 3.1 at the caller boundary."""
        self._state["cram31"] = True
        self._save()

    def runs(self, tool: str | None = None) -> list[dict[str, Any]]:
        log = self.root / "runs.jsonl"
        records = (
            [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
            if log.exists()
            else []
        )
        return [r for r in records if tool in (None, r["tool"])]

    def stages(self) -> list[str]:
        """The stages that started, in order (make_examples once per run)."""
        stage = {"parallel": "make_examples", "call_variants": "call_variants",
                 "postprocess_variants": "postprocess_variants",
                 **{f"wgse-deepvariant {s}": s for s in
                    ("make_examples", "call_variants", "postprocess_variants")}}  # fmt: skip
        return [stage[r["tool"]] for r in self.runs() if r["tool"] in stage]

    def clear(self) -> None:
        """Forget the runs so far."""
        (self.root / "runs.jsonl").unlink(missing_ok=True)
