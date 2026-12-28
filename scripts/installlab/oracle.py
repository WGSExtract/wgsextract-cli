"""Judge an install-lab run from the evidence the guest left behind.

The oracle runs on the host, with the host's own samtools/bcftools as measuring
instruments. It fails closed: a required step without evidence, an output that
is missing or wrong, or any state the uninstaller left behind is a failure.
Expected values come from biology where possible (HG00096's published mtDNA
haplogroup, its 1000 Genomes genotypes), not from a previous run of this code.
"""

from __future__ import annotations

import fnmatch
import json
import math
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from scripts.installlab.macos_policy import standard_policy

# HG00096's mtDNA haplogroup as published by 1000 Genomes / PhyloTree.
HG00096_MT_HAPLOGROUP = "H16a1"

# Steps the scenario must have run, in order. Missing evidence fails the run.
REQUIRED_STEPS = [
    "install",
    "dataset",
    "workload",
    "update",
    "update_kept_data",
    "post_update_mt",
    "uninstall",
]
WORKLOAD_STEPS = [
    "help",
    "deps",
    "bootstrap",
    "sample_sex",
    "info",
    "info_cram",
    "mt_bam",
    "mito_vcf",
    "mt_haplo",
    "y_haplo",
    "snp",
    "microarray",
    "align",
    "gatk",
    "annotate",
    "save_index",
    "basecall",
    "must_fail",
]
# Extra steps a target's scenario must have run (Windows downloads the installer
# as its own step, and the user deletes the downloaded folder after uninstall).
TARGET_STEPS = {
    "windows": ["installer_download", "remove_install_dir"],
    "windows-host": ["installer_download", "remove_install_dir"],
}
# Steps that must fail, and the message that proves they failed for the right reason.
EXPECTED_FAILURES = {
    "must_fail": "not found",
    # The mini genome's chrY slice is rebased, so no hg19 Y markers match.
    "y_haplo": "could not predict a Y haplogroup",
}
# ...but not for these reasons, which end in the same message: Yleaf couldn't
# run samtools (a baseline Windows run printed "'samtools' is not recognized").
WRONG_FAILURE_REASONS = {
    "y_haplo": ("Failed command execution", "is not recognized as an internal"),
}


def kit_lines(path: Path) -> list[str]:
    """A microarray vendor file's lines: `microarray` writes <base>_<format>.zip
    holding the one .txt or .csv, as WGS Extract v4 did."""
    with zipfile.ZipFile(path) as archive:
        (member,) = archive.namelist()
        return archive.read(member).decode("utf-8").splitlines()


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


class Oracle:
    # A path the install must visibly add, so a clean uninstall diff means something.
    install_marker = "/wgsextract-cli"

    def __init__(self, results: Path, nonce: str, tools: dict[str, str]) -> None:
        self.results = results
        self.nonce = nonce
        self.tools = tools
        self.checks: list[Check] = []
        try:
            meta = json.loads((results / "lab-run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        self.target = str(meta.get("target", ""))

    # --- helpers ------------------------------------------------------------

    def record(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, ok, detail))
        return ok

    def evidence(self, step: str, workload: bool = False) -> Path:
        base = self.results / "workload" if workload else self.results
        return base / "evidence" / step

    def rc(self, step: str, workload: bool = False) -> int | None:
        path = self.evidence(step, workload).with_suffix(".rc")
        try:
            return int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None

    def log(self, step: str, workload: bool = False) -> str:
        path = self.evidence(step, workload).with_suffix(".log")
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def run_tool(self, tool: str, *args: str) -> str:
        result = subprocess.run(
            [self.tools[tool], *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return result.stdout

    def count_records(self, vcf: Path) -> int:
        return len(self.run_tool("bcftools", "view", "-H", str(vcf)).splitlines())

    def output(self, *parts: str) -> Path:
        return self.results.joinpath("workload", *parts)

    # --- checks -------------------------------------------------------------

    def check_run_identity(self) -> None:
        try:
            nonce = (self.results / "nonce").read_text(encoding="utf-8").strip()
        except OSError:
            nonce = ""
        self.record(
            "evidence.nonce",
            nonce == self.nonce,
            f"expected {self.nonce}, got {nonce!r}",
        )

    def check_gatekeeper_enabled(self) -> None:
        """A macOS lab machine must have Gatekeeper on, like a user's Mac."""
        try:
            status = (
                (self.results / "gatekeeper-status.txt")
                .read_text(encoding="utf-8")
                .strip()
            )
        except OSError:
            status = "no status recorded"
        self.record(
            "baseline.gatekeeper_enabled", status == "assessments enabled", status
        )
        try:
            policy = json.loads(
                (self.results / "gatekeeper-policy.json").read_text(encoding="utf-8")
            )
            self.record(
                "baseline.gatekeeper_policy", standard_policy(policy), str(policy)
            )
        except (OSError, ValueError) as e:
            self.record(
                "baseline.gatekeeper_policy", False, f"no valid policy state: {e}"
            )

    def check_clean_baseline(self) -> None:
        try:
            lines = (
                (self.results / "preexisting-tools.txt")
                .read_text(encoding="utf-8")
                .splitlines()
            )
        except OSError:
            self.record("baseline.no_preinstalled_tools", False, "no tool survey")
            return
        found = [line for line in lines if "\t" in line and line.split("\t", 1)[1]]
        self.record(
            "baseline.no_preinstalled_tools",
            bool(lines) and not found,
            "; ".join(found)
            if found
            else "none of pixi/samtools/bcftools/java/brew/conda",
        )

    def check_steps(self) -> None:
        for step in REQUIRED_STEPS + TARGET_STEPS.get(self.target, []):
            rc = self.rc(step)
            self.record(f"step.{step}", rc == 0, f"exit code {rc}")
        for step in WORKLOAD_STEPS:
            rc = self.rc(step, workload=True)
            if step in EXPECTED_FAILURES:
                message = EXPECTED_FAILURES[step]
                log = self.log(step, workload=True)
                found = message in log
                wrong = [r for r in WRONG_FAILURE_REASONS.get(step, ()) if r in log]
                detail = f"exit code {rc}; message {message!r} {'found' if found else 'missing'}"
                if wrong:
                    detail += f"; but also {wrong[0]!r}"
                self.record(
                    f"workload.{step}",
                    rc not in (None, 0) and found and not wrong,
                    detail,
                )
            else:
                self.record(f"workload.{step}", rc == 0, f"exit code {rc}")

    def check_outputs(self, dataset: Path) -> None:
        checks = {
            "help": self._help,
            "bootstrap": self._bootstrap,
            "info": self._info,
            "mt_bam": self._mt_bam,
            "mito_vcf": self._mito_vcf,
            "mt_haplogroup": self._mt_haplogroup,
            "snp_recall_vs_1000g": lambda: self._snp_recall(dataset),
            "microarray": lambda: self._microarray(dataset),
            "align": self._align,
            "gatk_precision_vs_1000g": lambda: self._gatk_precision(dataset),
            "shared_caches": self._shared_caches,
            "update": self._update,
        }
        for name, check in checks.items():
            try:
                check()
            except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as e:
                # A missing or unreadable output fails its check; it never skips it.
                self.record(f"output.{name}", False, f"could not check: {e!r}")

    def _help(self) -> None:
        self.record(
            "output.help", "usage: wgsextract" in self.log("help", workload=True), ""
        )

    def _bootstrap(self) -> None:
        templates = self.output("reference", "microarray", "raw_file_templates")
        self.record("output.bootstrap", templates.is_dir(), str(templates))

    def _info(self) -> None:
        info = json.loads(
            self.output(
                "info", "manifests", "HG00096.hg19-mini.bam.wgse_info.json"
            ).read_text(encoding="utf-8")
        )
        cram = json.loads(
            self.output(
                "info_cram", "manifests", "HG00096.hg19-mini.cram.wgse_info.json"
            ).read_text(encoding="utf-8")
        )
        try:
            chr20 = next(
                line.split(",")
                for line in info["chrom_table_csv"].splitlines()
                if line.startswith("20,")
            )
            depth = float(chr20[5])
        except (StopIteration, IndexError, ValueError) as exc:
            raise ValueError("Missing or malformed chromosome 20 row") from exc
        ok = (
            info["ref_model_str"].startswith(("GRCh37", "hg19"))
            and info["avg_read_len"] == 100.0
            and info["is_paired"]
            and 3 <= depth <= 8
            and cram["md5_signature"] == info["md5_signature"]
        )
        self.record(
            "output.info",
            ok,
            f"model={info['ref_model_str']!r} read_len={info['avg_read_len']} "
            f"paired={info['is_paired']} chr20_depth={depth} "
            f"bam_md5={info['md5_signature']} cram_md5={cram['md5_signature']}",
        )

    def _mt_bam(self) -> None:
        bam = self.output("mt_bam", "HG00096.hg19-mini_mtDNA.bam")
        reads = int(self.run_tool("samtools", "view", "-c", str(bam)).strip())
        self.record("output.mt_bam", 250_000 <= reads <= 290_000, f"{reads} reads")

    def _mito_vcf(self) -> None:
        records = self.count_records(
            self.output("mito_vcf", "HG00096.hg19-mini_MT.vcf.gz")
        )
        self.record("output.mito_vcf", 8 <= records <= 25, f"{records} variants")

    def _mt_haplogroup(self) -> None:
        text = self.output("mt_haplo", "haplogrep_results.txt").read_text(
            encoding="utf-8"
        )
        match = re.search(r'"HG00096"\t"([^"]+)"', text)
        haplogroup = match.group(1) if match else None
        self.record(
            "output.mt_haplogroup",
            haplogroup == HG00096_MT_HAPLOGROUP,
            f"got {haplogroup}, published {HG00096_MT_HAPLOGROUP}",
        )

    def _truth_snps(self, dataset: Path, region: str, tmp: Path) -> Path:
        truth = tmp / "truth.vcf.gz"
        self.run_tool(
            "bcftools", "view", "-i", 'GT="alt"', "-v", "snps", "-r", region,
            str(dataset / "HG00096.hg19-mini.vcf.gz"), "-Oz", "-o", str(truth),
        )  # fmt: skip
        self.run_tool("bcftools", "index", "-t", "-f", str(truth))
        return truth

    def _intersect(self, truth: Path, calls: Path, tmp: Path) -> tuple[int, int, int]:
        snps = tmp / "calls.vcf.gz"
        self.run_tool(
            "bcftools", "view", "-v", "snps", str(calls), "-Oz", "-o", str(snps)
        )
        self.run_tool("bcftools", "index", "-t", "-f", str(snps))
        isec = tmp / "isec"
        self.run_tool(
            "bcftools", "isec", "-c", "none", "-p", str(isec), str(truth), str(snps)
        )
        counts = [
            sum(
                1
                for line in (isec / f"000{i}.vcf").open(encoding="utf-8")
                if not line.startswith("#")
            )
            for i in range(3)
        ]
        return counts[0], counts[1], counts[2]  # truth only, calls only, shared

    def _snp_recall(self, dataset: Path) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            truth = self._truth_snps(dataset, "20", tmp)
            missed, _extra, shared = self._intersect(
                truth, self.output("snp", "HG00096.hg19-mini_snp.vcf.gz"), tmp
            )
        recall = shared / max(shared + missed, 1)
        self.record(
            "output.snp_recall_vs_1000g",
            recall >= 0.80,
            f"{shared}/{shared + missed} published HG00096 chr20 SNPs called ({recall:.1%})",
        )

    def _gatk_precision(self, dataset: Path) -> None:
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            truth = self._truth_snps(dataset, "20:1-200000", tmp)
            _missed, extra, shared = self._intersect(
                truth,
                self.output("gatk", "HG00096.hg19-mini_snp.indel.gatk.vcf.gz"),
                tmp,
            )
        precision = shared / max(shared + extra, 1)
        self.record(
            "output.gatk_precision_vs_1000g",
            shared >= 100 and precision >= 0.85,
            f"{shared} of {shared + extra} GATK SNP calls match 1000 Genomes ({precision:.1%})",
        )

    def _microarray(self, dataset: Path) -> None:
        # The 23andMe file uses real hg19 positions, which the rebased mini genome
        # doesn't cover, so it is all no-calls; the CombinedKit uses the dataset's
        # own targets. At 5x, weak sites must be no-calls, not wrong genotypes.
        kit_23andme = self.output("microarray", "HG00096.hg19-mini_23andMe_V5.zip")
        rows_23andme = sum(
            1 for line in kit_lines(kit_23andme) if not line.startswith("#")
        )
        truth: dict[tuple[str, str], str] = {}
        query = self.run_tool(
            "bcftools", "query", "-f", "%CHROM\t%POS\t[%TGT]\n",
            str(dataset / "HG00096.hg19-mini.vcf.gz"),
        )  # fmt: skip
        for line in query.splitlines():
            chrom, pos, tgt = line.split("\t")
            truth[(chrom, pos)] = "".join(sorted(tgt.replace("|", "").replace("/", "")))
        expected: dict[tuple[str, str], tuple[str, str]] = {}
        query = self.run_tool(
            "bcftools", "query", "-u", "-f",
            "%CHROM\t%POS\t[%TGT\t%DP\t%GQ]\t%REF\t%ALT\t%QUAL\t%FILTER\n",
            str(self.output("microarray", "HG00096.hg19-mini_combined.vcf.gz")),
        )  # fmt: skip
        for line in query.splitlines():
            chrom, pos, tgt, dp, gq, ref, alt, qual, record_filter = line.split("\t")
            genotype = "".join(sorted(tgt.replace("|", "").replace("/", "")))
            if len(genotype) == 1:
                genotype *= 2
            # Internal single-sample bcftools reference calls can omit GQ;
            # their QUAL measures confidence in reference, not an ALT call.
            if gq == "." and alt == "." and genotype == ref * 2:
                gq = qual
            valid = len(genotype) == 2 and set(genotype) <= set("ACGT")
            reason = (
                "called"
                if valid
                else "missing_gt"
                if genotype in {"", ".", ".."}
                else "unsupported_allele"
            )
            if record_filter not in {".", "PASS"}:
                reason = "filtered"
            else:
                for field, threshold, value in (("dp", 10, dp), ("gq", 20, gq)):
                    try:
                        measured = float(value)
                    except ValueError:
                        reason = f"missing_{field}"
                        break
                    if not math.isfinite(measured) or measured < 0:
                        reason = f"missing_{field}"
                        break
                    if measured < threshold:
                        reason = f"low_{field}"
                        break
            expected[(chrom, pos)] = (genotype if reason == "called" else "--", reason)

        reasons: dict[tuple[str, str], tuple[str, str]] = {}
        reason_errors = 0
        report = self.output("microarray", "HG00096.hg19-mini_CombinedKit_reasons.tsv")
        with report.open(encoding="utf-8") as source:
            for line in source:
                if not line.startswith("#"):
                    _rsid, chrom, pos, genotype, reason = line.rstrip("\n").split("\t")
                    key = (chrom, pos)
                    if key in reasons:
                        reason_errors += 1
                        continue
                    reasons[key] = (genotype, reason)
        agree = total = called = no_calls = policy_errors = 0
        seen: set[tuple[str, str]] = set()
        kit = self.output("microarray", "HG00096.hg19-mini_CombinedKit.txt")
        for line in kit.open(encoding="utf-8"):
            if line.startswith("#"):
                continue
            _rsid, chrom, pos, genotype = line.rstrip("\n").split("\t")[:4]
            key = (chrom, pos)
            if key in seen:
                policy_errors += 1
                continue
            seen.add(key)
            genotype = "".join(sorted(genotype))
            expected_genotype, expected_reason = expected.get(key, ("--", "missing_gt"))
            policy_errors += genotype != expected_genotype
            reported, reason = reasons.get(key, ("", ""))
            reason_errors += reported != genotype or reason != expected_reason
            if key in truth:
                total += 1
                if genotype == "--":
                    no_calls += 1
                else:
                    called += 1
                    agree += genotype == truth[key]
        eligible = sum(
            genotype != "--"
            for key, (genotype, _reason) in expected.items()
            if key in truth
        )
        missing = sum(
            genotype != "--" and key not in seen
            for key, (genotype, _reason) in expected.items()
        )
        concordance = agree / max(called, 1)
        self.record(
            "output.microarray",
            rows_23andme > 600_000
            and total >= 1500
            and eligible > 0
            and called == eligible
            and not missing
            and not policy_errors
            and not reason_errors
            and concordance >= 0.95,
            f"23andMe rows {rows_23andme}; CombinedKit {agree}/{called} callable "
            f"genotypes match 1000 Genomes ({concordance:.1%}); {no_calls}/{total} "
            f"no-calls; {policy_errors} policy errors, {reason_errors} reason errors, "
            f"{missing} eligible sites missing",
        )

    def _align(self) -> None:
        bam = self.output("align", "HG00096.hg19-mini_aligned.bam")
        flagstat = self.run_tool("samtools", "flagstat", str(bam))
        match = re.search(r"mapped \(([\d.]+)%", flagstat)
        mapped = float(match.group(1)) if match else 0.0
        self.record("output.align", mapped >= 99.0, f"{mapped}% mapped")

    def _shared_caches(self) -> None:
        """The workload must fill the caches outside the install folder, or
        state.uninstall_restores_baseline says nothing about them."""
        listing = (
            self.output("evidence", "caches.txt")
            .read_text(encoding="utf-8")
            .replace("\\", "/")
        )
        missing = [
            area
            for area in ("dorado-models", "installs", "normalized-resources")
            if f"/wgsextract/{area}/" not in listing
        ]
        self.record(
            "output.shared_caches",
            not missing,
            f"missing: {missing}" if missing else "",
        )

    def _update(self) -> None:
        kept = self.log("update_kept_data").strip()
        self.record("output.update_kept_reference", kept == self.nonce, f"{kept!r}")
        text = (self.results / "post_update_mt" / "haplogrep_results.txt").read_text(
            encoding="utf-8"
        )
        self.record(
            "output.post_update_mt_haplogroup", HG00096_MT_HAPLOGROUP in text, ""
        )

    def check_state(self, noise_patterns: list[str]) -> None:
        def load(name: str) -> set[str]:
            path = self.results / f"inventory-{name}.txt"
            if not path.is_file():
                return set()
            return set(path.read_text(encoding="utf-8").splitlines())

        baseline, installed, final = (
            load("baseline"),
            load("after_install"),
            load("after_uninstall"),
        )
        errors = sorted(
            line for line in baseline | installed | final if line.startswith("error\t")
        )
        if not self.record(
            "state.snapshots",
            bool(baseline and installed and final) and not errors,
            "\n  ".join(errors),
        ):
            return

        def significant(lines: set[str]) -> list[str]:
            keep = []
            for line in sorted(lines):
                path = line.split("\t")[1] if "\t" in line else line
                if not any(
                    fnmatch.fnmatch(path, p) or fnmatch.fnmatch(line, p)
                    for p in noise_patterns
                ):
                    keep.append(line)
            return keep

        # A tool that crashed leaves a crash report even if its step "succeeded"
        # (e.g. a version probe); none may appear, whoever owns the process.
        crashes = sorted(
            line.split("\t")[1]
            for line in final | installed
            if (
                ("/DiagnosticReports/" in line and line.endswith((".ips", ".crash")))
                # Windows Error Reporting and user-mode crash dumps
                or re.search(r"/WER/Report(Archive|Queue)/[^/]+$", line)
                or re.search(r"/CrashDumps/[^/]+\.dmp$", line, re.IGNORECASE)
            )
            and line not in baseline
        )
        self.record(
            "state.no_crash_reports",
            not crashes,
            "\n  ".join(["crashed:", *crashes]) if crashes else "none",
        )

        # The snapshots must see the install, or the uninstall check proves nothing.
        installed_added = significant(installed - baseline)
        self.record(
            "state.install_visible",
            any(self.install_marker in line for line in installed_added),
            f"{len(installed_added)} paths added by install",
        )
        added, excused = self.excuse_leftovers(significant(final - baseline))
        removed = significant(baseline - final)
        self.record(
            "state.uninstall_restores_baseline",
            not added and not removed,
            "left behind:\n  " + "\n  ".join(added[:40])
            if added
            else (
                "removed:\n  " + "\n  ".join(removed[:40])
                if removed
                else "clean" + "".join(f"\n  {e}" for e in excused)
            ),
        )

    def excuse_leftovers(self, added: list[str]) -> tuple[list[str], list[str]]:
        """Leftovers that evidence shows hold nothing of the product's, and why;
        none for the CLI."""
        return added, []

    def run(self, dataset: Path, noise_patterns: list[str]) -> list[Check]:
        self.check_run_identity()
        self.check_clean_baseline()
        self.check_steps()
        self.check_outputs(dataset)
        self.check_state(noise_patterns)
        return self.checks


def find_tools() -> dict[str, str]:
    """Host measuring tools: the repo's Pixi env, else PATH."""
    repo_env = (
        Path(__file__).resolve().parents[2] / ".pixi" / "envs" / "default" / "bin"
    )
    tools = {}
    for tool in ("samtools", "bcftools"):
        candidate = repo_env / tool
        found = str(candidate) if candidate.exists() else shutil.which(tool)
        if not found:
            raise SystemExit(f"oracle needs {tool} on the host (run `pixi install`).")
        tools[tool] = found
    return tools
