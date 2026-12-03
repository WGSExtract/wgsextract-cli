"""Test stand-ins for parabricks."""

import json
import shutil
from pathlib import Path

from tests.fake_tool_launchers import python_tool
from tests.fakes.docker import FakeDocker
from tests.fakes.gpu import fake_nvidia_smi, set_gpus

_FAKE_PBRUN = r"""
import json, os, subprocess, sys

tool, args = sys.argv[1], sys.argv[2:]
# Interval files are logged as read, since their runs delete them.
beds = [args[i + 1] for i, arg in enumerate(args) if arg == "--interval-file"]
intervals = [line.split()[:3] for bed in beds if os.path.isfile(bed)
             for line in open(bed) if line.strip()]
with open(LOG, "a") as out:
    out.write(json.dumps({"tool": tool, "args": args, "intervals": intervals}) + "\n")
if not os.environ.get("FAKE_GPUS"):
    sys.exit("pbrun: no CUDA-capable device is detected")
# GPU memory each mode allocates (MiB), as measured on an RTX 3090: fq2bam's
# default streams fill most of each GPU's total memory, whatever is free.
# Unified-memory GPUs (None) don't run out.
with open(GPUS) as source:
    gpus = [g for g in json.load(source) if g is not None]
low = {"fq2bam": "--low-memory", "minimap2": "--low-memory",
       "haplotypecaller": "--htvc-low-memory"}.get(tool)


def need(gpu):
    if low in args:
        return {"haplotypecaller": 11_001}.get(tool, 13_865)
    if tool == "fq2bam":
        return gpu["total"] - 2_527
    return {"minimap2": 17_500, "haplotypecaller": 17_563}.get(tool, 13_211)


if any(g["total"] - g["used"] < need(g) for g in gpus):
    sys.exit(f"pbrun {tool}: cudaErrorMemoryAllocation: out of memory")


def opt(name):
    return args[args.index(name) + 1] if name in args else None


def every(name):
    return [args[i + 1] for i, arg in enumerate(args) if arg == name]


def pipe(stages, out):
    # Each stage reads the one before it; samtools sort writes out.
    procs = []
    for stage in stages:
        stdin = procs[-1].stdout if procs else subprocess.DEVNULL
        procs.append(subprocess.Popen(stage, stdin=stdin, stdout=subprocess.PIPE))
    cram = ["-O", "cram", "--reference", ref] if out.endswith(".cram") else []
    sort = subprocess.run(
        [TOOLS["samtools"], "sort", *cram, "-o", out, "-"], stdin=procs[-1].stdout
    )
    if any(p.wait() for p in procs) or sort.returncode:
        sys.exit(f"pbrun {tool}: alignment failed")
    subprocess.run([TOOLS["samtools"], "index", out], check=True)
    with open(out.rsplit(".", 1)[0] + "_chrs.txt", "w") as chrs:
        chrs.write("chr1\n")


ref = opt("--ref")
if not os.path.isdir(opt("--tmp-dir")):
    sys.exit("pbrun: --tmp-dir isn't a directory")
if tool == "fq2bam":
    paired = "--in-fq" in args
    at = args.index("--in-fq" if paired else "--in-se-fq") + 1
    reads, rg = args[at : at + 1 + paired], args[at + 1 + paired]
    if "\\tPU:" not in rg:
        sys.exit("pbrun fq2bam: the read group needs a PU")
    pipe([[TOOLS["bwa"], "mem", "-R", rg, ref, *reads]], opt("--out-bam"))
elif tool == "minimap2":
    preset = {"map-hifi": "map-hifi", "map-ont": "map-ont", "map-pbmm2": "map-hifi"}
    mm2 = [TOOLS["minimap2"], "-a", "-y", "-x", preset[opt("--preset")]]
    if "--in-bam" in args:
        # Parabricks keeps an unaligned BAM's own read groups.
        header = subprocess.run([TOOLS["samtools"], "view", "-H", opt("--in-bam")],
                                capture_output=True, text=True, check=True).stdout
        rg = next(l for l in header.splitlines() if l.startswith("@RG"))
        pipe([[TOOLS["samtools"], "fastq", "-T", "RG", opt("--in-bam")],
              [*mm2, "-R", rg.replace("\t", "\\t"), ref, "-"]], opt("--out-bam"))
    else:
        rg = (f"@RG\\tID:{opt('--read-group-id-prefix')}\\tSM:{opt('--read-group-sm')}"
              f"\\tLB:{opt('--read-group-lb')}\\tPL:{opt('--read-group-pl')}")
        pipe([[*mm2, "-R", rg, ref, opt("--in-fq")]], opt("--out-bam"))
elif tool in ("deepvariant", "haplotypecaller"):
    # A homozygous call at the start of each interval it was asked to call.
    starts = []
    for interval in every("-L"):
        if os.path.isabs(interval) or interval.endswith(".bed"):
            sys.exit(f"pbrun {tool}: invalid interval {interval}; "
                     "pass interval files with --interval-file")
        chrom, _, span = interval.partition(":")
        starts.append((chrom, int(span.split("-")[0]) if span else 1))
    for bed in every("--interval-file"):
        # pbrun takes an interval file's format from its name.
        kinds = (".bed",) if tool == "deepvariant" else (
            ".bed", ".interval_list", ".list", ".intervals")
        if not bed.endswith(kinds):
            sys.exit(f"pbrun {tool}: unknown interval file format: {bed}")
        with open(bed) as source:
            for line in source:
                chrom, start = line.split()[:2]
                starts.append((chrom, int(start) + 1))
    if not os.path.exists(opt("--in-bam")):
        sys.exit(f"pbrun {tool}: no such input {opt('--in-bam')}")
    with open(ref + ".fai") as fai:
        contigs = [line.split("\t")[:2] for line in fai]
    order = [name for name, _ in contigs]
    header = ["##fileformat=VCFv4.2"]
    header += [f"##contig=<ID={name},length={length}>" for name, length in contigs]
    header += ['##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">']
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS"
    calls = []
    for chrom, pos in sorted(set(starts), key=lambda s: (order.index(s[0]), s[1])):
        base = subprocess.run([TOOLS["samtools"], "faidx", ref, f"{chrom}:{pos}-{pos}"],
                              capture_output=True, text=True, check=True).stdout
        base = base.splitlines()[1]
        alt = "C" if base.upper() != "C" else "G"
        if base.islower():
            alt = alt.lower()
        calls.append(f"{chrom}\t{pos}\t.\t{base}\t{alt}\t50\tPASS\t.\tGT\t1/1")
    out = opt("--out-variants")
    vcf = out
    if "--gvcf" in args:
        # --out-variants names the gVCF; the VCF goes beside it, without .g.
        if not out.endswith(".g.vcf.gz"):
            sys.exit("pbrun deepvariant: --gvcf needs a .g.vcf.gz output")
        vcf = out[: -len(".g.vcf.gz")] + ".vcf.gz"
        # Confident reference over each contig, around the calls.
        gvcf = header + ['##INFO=<ID=END,Number=1,Type=Integer,Description="End">',
                         '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="GQ">',
                         '##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Min DP">',
                         columns]
        gvcf += [line.replace("\tGT\t1/1", "\tGT:GQ:MIN_DP\t1/1:50:20") for line in calls]
        gvcf += [f"{name}\t1\t.\tN\t<*>\t0\t.\tEND={length}\tGT:GQ:MIN_DP\t0/0:50:20"
                 for name, length in contigs]
        subprocess.run([TOOLS["bcftools"], "sort", "-Oz", "-o", out], input="\n".join(gvcf) + "\n",
                       text=True, check=True, capture_output=True)
    subprocess.run([TOOLS["bcftools"], "view", "-Oz", "-o", vcf],
                   input="\n".join([*header, columns, *calls]) + "\n", text=True, check=True)
else:
    sys.exit(f"fake pbrun: unknown tool {tool}")
"""


class FakeParabricks:
    """A GPU host: ``bin`` holds an ``nvidia-smi`` and a FakeDocker with the
    NVIDIA runtime and ``image``, whose ``pbrun`` aligns with the real bwa and
    minimap2 (map-pbmm2 as map-hifi) and calls a homozygous variant at the
    start of each interval it's given (-L literals, --interval-file BEDs).
    ``runs`` are the pbrun commands, as (tool, args), and ``intervals``
    their interval files' BED intervals. ``set_gpus`` sets the
    GPUs' memory (MiB) that nvidia-smi reports and pbrun runs out of."""

    def __init__(self, root: Path, image: str) -> None:
        tools = {
            tool: shutil.which(tool)
            for tool in ("bwa", "minimap2", "samtools", "bcftools")
        }
        self.bin = root / "bin"
        self.log = root / "pbrun.jsonl"
        self.gpus = root / "gpus.json"
        self.set_gpus((24_576, 0))
        fake_nvidia_smi(self.bin, self.gpus)
        header = (
            f"LOG = {str(self.log)!r}\nTOOLS = {tools!r}\nGPUS = {str(self.gpus)!r}\n"
        )
        python_tool(root / "image", "pbrun", header + _FAKE_PBRUN)
        self.docker = FakeDocker(self.bin, root / "image")
        self.docker.set(gpus=True, runtimes='{"nvidia":{},"runc":{}}')
        self.docker.add_image(image)

    def set_gpus(self, *gpus: tuple[int, int] | None) -> None:
        set_gpus(self.gpus, *gpus)

    def runs(self) -> list[tuple[str, list[str]]]:
        if not self.log.exists():
            return []
        records = [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]
        return [(r["tool"], r["args"]) for r in records]

    def intervals(self) -> list[list[tuple[str, int, int]]]:
        """Each run's --interval-file BED intervals, as pbrun read them."""
        if not self.log.exists():
            return []
        records = [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]
        return [[(c, int(s), int(e)) for c, s, e in r["intervals"]] for r in records]
