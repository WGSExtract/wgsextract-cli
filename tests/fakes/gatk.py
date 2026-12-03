"""Test stand-ins for gatk."""

import json
import shutil
from pathlib import Path

from tests.fake_tool_launchers import python_tool
from tests.fakes.gvcf import GVCF_BLOCKS

_FAKE_GATK = """\
import json, os, subprocess, sys, time

state = json.load(open({state!r}))
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("The Genome Analysis Toolkit (GATK) v" + state.get("version", "4.6.2.0"))
    sys.exit(0)
if args[:1] == ["--java-options"]:
    args = args[2:]
tool, rest = args[0], args[1:]
opts = dict(zip(rest[::2], rest[1::2]))
with open(state["log"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if tool == "GenotypeGVCFs":
    # The gVCF's variant records, without <NON_REF>.
    gvcf = opts["-V"]
    lines = subprocess.run([{bcftools!r}, "view", gvcf], capture_output=True, text=True,
                           check=True).stdout.splitlines()
    kept = []
    for line in lines:
        fields = line.split("\\t")
        if not line.startswith("#"):
            alts = [a for a in fields[4].split(",") if a != "<NON_REF>"]
            if not alts:
                continue
            fields[4] = ",".join(alts)
        kept.append("\\t".join(fields))
    subprocess.run([{bcftools!r}, "view", "-Oz", "-o", opts["-O"]],
                   input="\\n".join(kept) + "\\n", text=True, check=True)
    sys.exit(0)


def local(flag):
    value = opts[flag]
    if state["windows"] and "/" in value:
        sys.exit(f"A USER ERROR has occurred: {{flag}} {{value}} is not a Windows path")
    return value.replace("\\\\", "/") if os.sep == "/" else value


ref, alignment, out, tmp = (local(f) for f in ("-R", "-I", "-O", "--tmp-dir"))
stem = ref[: -len(".gz")] if ref.endswith(".gz") else ref
if not os.path.isfile(stem.rsplit(".", 1)[0] + ".dict"):
    sys.exit(f"A USER ERROR has occurred: Fasta dict file for {{ref}} does not exist")
if not os.path.isdir(tmp):
    sys.exit(f"A USER ERROR has occurred: --tmp-dir {{tmp}} does not exist")
if " " in tmp:
    sys.exit("htsjdk.tribble.TribbleException: Unable to automatically instantiate codec")
if state.get("require_cram") and not alignment.endswith(".cram"):
    sys.exit("This qualification requires direct CRAM input, not BAM staging")
if alignment.endswith(".cram") and not state["reads_cram"]:
    sys.exit("htsjdk.samtools.cram.CRAMException: CRAM version 3.1 is not supported")
intervals = open(local("-L")).read().split() if "-L" in opts else []
if state["fail"]:
    sys.exit(f"A USER ERROR has occurred: {{state['fail']}}")
for contig, action in state["on_contig"].items():
    if not any(i.split(":")[0] == contig for i in intervals):
        continue
    if action == "fail":
        # Fail only once a hanging peer is running, so it has something to stop.
        while "hang" in state["on_contig"].values() and not os.path.exists(state["pids"]):
            time.sleep(0.05)
        sys.exit(f"{{contig}} failed")
    if action == "slow":
        time.sleep(1)
    if action == "hang":
        java = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with open(state["pids"], "a") as pids:
            pids.write(f"{{os.getpid()}} {{java.pid}}\\n")
        time.sleep(60)
regions = (["-R", local("-L")] if local("-L").endswith(".bed")
           else ["-r", ",".join(intervals)]) if intervals else []
mpileup = subprocess.Popen(
    [{bcftools!r}, "mpileup", "-f", ref, *regions, "-Ou", alignment],
    stdout=subprocess.PIPE,
)
gvcf = opts.get("-ERC") == "GVCF"
calls = out + ".calls.vcf.gz" if gvcf else out
call = subprocess.run(
    [{bcftools!r}, "call", "--ploidy", opts.get("--sample-ploidy", "2"),
     "-mv", "-Oz", "-o", calls], stdin=mpileup.stdout
)
if mpileup.wait() or call.returncode:
    sys.exit(1)
if gvcf:
    bands = [int(v) for k, v in zip(rest[::2], rest[1::2]) if k == "-GQB"] or list(range(1, 61))
    lines = (open(local("-L")).read().splitlines() if "-L" in opts
             else [line.split("\\t")[0] for line in open(ref + ".fai")])
    bed = out + ".regions.bed"
    regions_bed([line for line in lines if line.strip()], ref, bed)
    pad_bed(bed, ref, state.get("block_padding", 0))
    write_caller_gvcf(calls, alignment, ref, out, bed, bands,
                      opts.get("--sample-ploidy") == "1", {bcftools!r}, {samtools!r})
    os.unlink(calls)
    os.unlink(bed)
"""


class FakeGatk:
    """A `gatk` (HaplotypeCaller) in ``bindir`` that calls with bcftools.

    Like GATK 4.6 it needs the reference's .dict, a --tmp-dir without a space
    and, when ``windows``, native paths; ``reads_cram=False`` is a GATK that can't read
    CRAM 3.1. With -ERC GVCF it writes a gVCF of <NON_REF> blocks banded by
    -GQB (``block_padding`` runs them that many bases past the intervals),
    which GenotypeGVCFs turns into the VCF. It calls the -L intervals (or the whole file). ``fail`` makes it
    fail with that message, and ``on_contig`` maps contigs in its intervals to
    "fail", "slow" (1 s) or "hang" (with a child "java" process; both PIDs go
    to ``pids``). Each run's arguments are appended to ``log`` as JSON.
    """

    def __init__(
        self,
        bindir: Path,
        bcftools: str,
        samtools: str | None = None,
        **state: object,
    ) -> None:
        self.log = bindir / "gatk-runs.jsonl"
        self.pids = bindir / "gatk-pids.txt"
        self._state = bindir / "gatk-state.json"
        self._data: dict[str, object] = {
            "log": str(self.log),
            "pids": str(self.pids),
            "windows": False,
            "reads_cram": True,
            "fail": None,
            "on_contig": {},
        }
        python_tool(bindir, "gatk", GVCF_BLOCKS + _FAKE_GATK.format(
            state=str(self._state), bcftools=bcftools,
            samtools=samtools or shutil.which("samtools") or "samtools",
        ))  # fmt: skip
        self.set(**state)

    def set(self, **state: object) -> None:
        self._data.update(state)
        self._state.write_text(json.dumps(self._data), encoding="utf-8")

    def runs(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]
