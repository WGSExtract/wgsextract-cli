"""Test stand-ins for clair3."""

import json
import shutil
from pathlib import Path
from typing import Any

from tests.fake_tool_launchers import python_tool
from tests.fakes.gvcf import GVCF_BLOCKS

_FAKE_CLAIR3 = """\
import json, os, select, shutil, subprocess, sys

if sys.argv[1:] in ([], ["-v"], ["--version"], ["-h"], ["--help"]):
    print("Clair3 v{version}")
    sys.exit(0)
opts = dict((arg[2:].split("=", 1) if "=" in arg else (arg[2:], "true"))
            for arg in sys.argv[1:])
# Clair3's GNU parallel reads stdin: it must be closed, or the run waits on it.
ready, _, _ = select.select([0], [], [], 0.5)
with open(opts["bam_fn"], "rb") as reads:
    head = reads.read(6)
record = {{
    "opts": opts,
    "cram_version": list(head[4:6]) if head[:4] == b"CRAM" else None,
    "bed": open(opts["bed_fn"]).read() if "bed_fn" in opts else None,
    "stdin_closed": bool(ready) and os.read(0, 1) == b"",
    "pythonpath": os.environ.get("PYTHONPATH"),
    "model": os.path.realpath(opts["model_path"]),
}}
with open({log!r}, "a") as log:
    log.write(json.dumps(record) + "\\n")
if not record["stdin_closed"]:
    sys.exit("parallel: stdin is still open")
if opts.get("use_gpu") == "True" and not os.environ.get("FAKE_GPUS"):
    sys.exit("[ERROR] No GPU available, Please disabling --use_gpu for variant calling, exiting.")
# In a container (FakeDocker) only mounted folders are visible: a model file
# linked to a folder that isn't mounted dangles.
mounts = [m for m in os.environ.get("FAKE_MOUNTS", "").split(os.pathsep) if m]
def visible(path):
    return any(os.path.commonpath([os.path.realpath(path), os.path.realpath(m)])
               == os.path.realpath(m) for m in mounts)
if record["pythonpath"]:
    sys.exit("ImportError: Clair3's Python loaded modules from PYTHONPATH")
for name in ("pileup.pt", "full_alignment.pt"):
    weights = os.path.join(opts["model_path"], name)
    if not os.path.isfile(weights) or (mounts and not visible(weights)):
        sys.exit(f"[ERROR] {{name}} not found in {{opts['model_path']}}")
out = opts["output"]
os.makedirs(out)
paths = ("bam_fn", "ref_fn", "model_path", "output", "bed_fn")
if any(any(c.isspace() for c in opts.get(name, "")) for name in paths):
    # Clair3's shell steps and GNU parallel split paths at spaces (#623): it
    # finds no contigs to call, writes no merge_output.vcf.gz and exits 0.
    print("[WARNING] No contig intersection found, output header only")
    sys.exit(0)
failure = {{"errors": [], "log": "log/1_call_var_bam_pileup.log", "stderr": ""}}
if record["cram_version"] and record["cram_version"] >= [3, 1] and {old_htslib!r}:
    # Before 2.0.5, libclair3's bundled htslib can't decode some valid CRAM 3.1 blocks.
    failure["errors"] = ["[E::cram_next_slice] Failure to decode slice",
                         "[ERROR] Failed to read alignment record (BAM/CRAM decode error)."]
elif os.path.exists({failure!r}):
    failure = json.load(open({failure!r}))
def report_failure():
    # Clair3 reports on stdout, tee'd to run_clair3.log or a step log;
    # parallel exits quietly.
    log = os.path.join(out, failure["log"])
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "w") as step:
        step.write("Calling variants ...\\n" + "\\n".join(failure["errors"]) + "\\n")
    print("\\n".join(failure["errors"]))
    sys.stderr.write(failure["stderr"])
    sys.exit(8)
if failure["errors"] and not failure.get("after_vcf"):
    report_failure()
regions = ["-R", opts["bed_fn"]] if "bed_fn" in opts else []
calls = os.path.join(out, "calls.vcf.gz")
mpileup = subprocess.Popen(
    [{bcftools!r}, "mpileup", "-f", opts["ref_fn"], *regions, "-Ou", opts["bam_fn"]],
    stdout=subprocess.PIPE,
)
ploidy = "1" if "haploid_precise" in opts else "2"
caller = None
try:
    caller = subprocess.Popen(
        [{bcftools!r}, "call", "--ploidy", ploidy, "-mv", "-Oz", "-o", calls],
        stdin=mpileup.stdout,
    )
    mpileup.stdout.close()
    for process in (caller, mpileup):
        status = process.wait()
        if status:
            raise subprocess.CalledProcessError(status, process.args)
finally:
    mpileup.stdout.close()
    for process in (caller, mpileup):
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
missed = set()
if os.path.exists({miss_indels!r}):
    # Like Clair3 on an indel it sees but doesn't call: no record in the VCF,
    # a no-call at its anchor in the gVCF.
    indels = subprocess.run([{bcftools!r}, "view", "-H", "-v", "indels", calls],
                            capture_output=True, text=True, check=True).stdout
    missed = {{(row.split("\t")[0], int(row.split("\t")[1])) for row in indels.splitlines()}}
    snps = os.path.join(out, "snps.vcf.gz")
    subprocess.run([{bcftools!r}, "view", "-V", "indels", "-Oz", "-o", snps, calls], check=True)
    os.replace(snps, calls)
with open(os.path.join(out, "sample.txt"), "w") as names:
    names.write(opts["sample_name"] + "\\n")
# Like Clair3, name its inputs in the header.
with open(os.path.join(out, "header.txt"), "w") as lines:
    lines.write("##cmdline=run_clair3.py " + " ".join(sys.argv[1:]) + "\\n")
    lines.write("##reference=" + opts["ref_fn"] + "\\n")
named = os.path.join(out, "named.vcf.gz")
subprocess.run(
    [{bcftools!r}, "annotate", "-h", lines.name, "-Oz", "-o", named, calls],
    check=True,
)
subprocess.run(
    [{bcftools!r}, "reheader", "-s", names.name, "-o",
     os.path.join(out, "merge_output.vcf.gz"), named],
    check=True,
)
if failure["errors"] and failure.get("after_vcf"):
    report_failure()
stats = subprocess.run([{samtools!r}, "idxstats", opts["bam_fn"]], capture_output=True,
                       text=True, check=True).stdout.splitlines()
with_reads = {{row.split("\\t")[0] for row in stats if int(row.split("\\t")[2])}}
wanted = ({{line.split("\\t")[0] for line in open(opts["bed_fn"])}} if "bed_fn" in opts
          else with_reads)
if "gvcf" in opts and os.path.exists({no_gvcf!r}):
    pass  # A gVCF step that wrote nothing, yet exited 0.
elif "gvcf" in opts and not wanted & with_reads:
    # Like Clair3: no reads on the contigs asked for, a header-only VCF, no gVCF.
    print("[WARNING] No contig intersection found, output header only")
elif "gvcf" in opts:
    bed = os.path.join(out, "gvcf.bed")
    if "bed_fn" in opts:
        shutil.copyfile(opts["bed_fn"], bed)
    else:
        regions_bed([line.split("\\t")[0] for line in open(opts["ref_fn"] + ".fai")],
                    opts["ref_fn"], bed)
    if os.path.exists({block_padding!r}):
        pad_bed(bed, opts["ref_fn"], int(open({block_padding!r}).read()))
    write_caller_gvcf(os.path.join(out, "merge_output.vcf.gz"), opts["bam_fn"],
                      opts["ref_fn"], os.path.join(out, "merge_output.gvcf.gz"), bed,
                      list(range(0, 100, 5)), "haploid_precise" in opts,
                      {bcftools!r}, {samtools!r}, missed)
"""


class FakeClair3:
    """A `run_clair3.sh` in ``bindir`` that calls with bcftools, with its
    bundled ``models`` folder beside it, as Bioconda installs it.

    Like Clair3 it needs the model's weights, runs its own Python (it fails
    if PYTHONPATH leaks in) and     rejects open stdin, old versions fail on CRAM 3.1, and GPU calling needs
    FakeDocker with ``--gpus``. Like Clair3 it exits 0 without calling if a
    path contains a space. ``runs`` returns the options and input metadata.
    """

    def __init__(
        self,
        bindir: Path,
        bcftools: str,
        version: str = "2.0.5",
        samtools: str | None = None,
    ) -> None:
        self.log = bindir / "clair3-runs.jsonl"
        self.models = bindir / "models"
        self.models.mkdir(parents=True)
        self.failure = bindir / "clair3-failure.json"
        self.no_gvcf = bindir / "clair3-no-gvcf"
        self.block_padding = bindir / "clair3-block-padding"
        self.missed_indels = bindir / "clair3-miss-indels"
        python_tool(bindir, "run_clair3.sh", GVCF_BLOCKS + _FAKE_CLAIR3.format(
            log=str(self.log), bcftools=bcftools, failure=str(self.failure),
            no_gvcf=str(self.no_gvcf), block_padding=str(self.block_padding),
            miss_indels=str(self.missed_indels),
            samtools=samtools or shutil.which("samtools") or "samtools",
            version=version,
            old_htslib=not version[:1].isdigit()
            or tuple(map(int, version.split("."))) < (2, 0, 5),
        ))  # fmt: skip

    def fail(
        self,
        *errors: str,
        log: str = "log/1_call_var_bam_pileup.log",
        stderr: str = "",
        after_vcf: bool = False,
    ) -> None:
        """Fail later runs with these error lines on stdout and in ``log``
        (relative to Clair3's output folder), and ``stderr`` on stderr.
        Set ``after_vcf`` to fail after the variant VCF has been written."""
        self.failure.write_text(
            json.dumps(
                {
                    "errors": list(errors),
                    "log": log,
                    "stderr": stderr,
                    "after_vcf": after_vcf,
                }
            ),
            encoding="utf-8",
        )

    def pad_blocks(self, padding: int) -> None:
        """Later --gvcf runs write reference blocks ``padding`` bases past
        the regions asked for, as Clair3 calls its regions extended."""
        self.block_padding.write_text(str(padding), encoding="utf-8")

    def miss_indels(self) -> None:
        """Later runs call no indels, writing a no-call at each one's anchor
        in the gVCF, as Clair3 does for an indel it sees but doesn't call."""
        self.missed_indels.touch()

    def lose_gvcf(self) -> None:
        """Later --gvcf runs write the VCF but no gVCF, and still exit 0."""
        self.no_gvcf.touch()

    def runs(self) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]
