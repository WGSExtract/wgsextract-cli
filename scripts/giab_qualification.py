"""Fetch pinned GIAB assets and score a local HG002 small-variant VCF."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
import uuid
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import urlopen

if sys.platform != "win32":
    from scripts.longrun import LongRun

CONFIG = Path(__file__).with_suffix(".toml")
AUTOSOMES = frozenset(f"chr{i}" for i in range(1, 23))
NOT_ACGTN = '"[^ACGTNacgtn]"'
PLOIDY = {"autosomes": 2, "chrX_PAR": 2, "chrX_nonPAR": 1, "chrY_nonPAR": 1}
DIFFICULTY = ("difficult", "not_difficult")
METRIC_FIELDS = (
    "Subset",
    "Type",
    "assessed_bp",
    "TRUTH.TOTAL",
    "TRUTH.TP",
    "TRUTH.FN",
    "QUERY.TOTAL",
    "QUERY.TP",
    "QUERY.FP",
    "QUERY.UNK",
    "FP.gt",
    "METRIC.Precision",
    "METRIC.Recall",
    "METRIC.F1_Score",
)
# Bases in alphabetical order. N is left out: it matches only a reference N.
AMBIGUITY = {
    "R": "AG",
    "Y": "CT",
    "S": "CG",
    "W": "AT",
    "K": "GT",
    "M": "AC",
    "B": "CGT",
    "D": "AGT",
    "H": "ACT",
    "V": "ACG",
}
type Bed = dict[str, list[tuple[int, int]]]


def verify_digest(path: Path, digest: str) -> Path:
    algorithm = "md5" if len(digest) == 32 else "sha256"
    with path.open("rb") as stream:
        actual = hashlib.file_digest(
            stream, lambda: hashlib.new(algorithm, usedforsecurity=False)
        ).hexdigest()
    if actual != digest:
        raise ValueError(f"{algorithm} mismatch for {path}: {actual}")
    return path


@dataclass(frozen=True)
class Asset:
    url: str
    digest: str

    def path(self, cache: Path) -> Path:
        return cache / self.url.rsplit("/", 1)[-1]

    def verify(self, path: Path) -> Path:
        return verify_digest(path, self.digest)

    def fetch(self, cache: Path) -> Path:
        path = self.path(cache)
        if path.exists():
            return self.verify(path)
        partial = path.with_suffix(f".{uuid.uuid4().hex}.partial")
        try:
            with urlopen(self.url, timeout=60) as response, partial.open("xb") as out:
                shutil.copyfileobj(response, out)
            self.verify(partial).replace(path)
        finally:
            partial.unlink(missing_ok=True)
        return path


@dataclass(frozen=True)
class Benchmark:
    name: str
    version: str
    reference_version: str
    reference: Asset
    fasta_sha256: str
    fai_sha256: str
    vcf: Asset
    index: Asset
    bed: Asset
    tracks: dict[str, Asset]
    autosomes: bool

    def fasta(self, cache: Path) -> Path:
        return self.reference.path(cache).with_suffix("")


def load_benchmark(config: dict[str, Any], name: str) -> Benchmark:
    spec, ref = config["benchmarks"][name], config["references"][name]
    base = spec["base"]
    strata = f"{config['stratification_base']}{ref['strata']}@all/"
    return Benchmark(
        name,
        spec["version"],
        ref["version"],
        Asset(ref["url"], ref.get("sha256") or ref["md5"]),
        ref["fasta_sha256"],
        ref["fai_sha256"],
        Asset(base + spec["vcf"], spec["vcf_md5"]),
        Asset(base + spec["vcf"] + ".tbi", spec["index_md5"]),
        Asset(base + spec["bed"], spec["bed_md5"]),
        {
            label: Asset(strata + item["file"], item["md5"])
            for label, item in config["strata"][ref["strata"]].items()
        },
        spec["autosomes"],
    )


def fetch(benchmark: Benchmark, cache: Path) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    for asset in (
        benchmark.bed,
        benchmark.vcf,
        benchmark.index,
        *benchmark.tracks.values(),
    ):
        asset.fetch(cache)
    compressed = benchmark.reference.fetch(cache)
    fasta = benchmark.fasta(cache)
    if fasta.is_file():
        verify_digest(fasta, benchmark.fasta_sha256)
    else:
        partial = fasta.with_suffix(f".{uuid.uuid4().hex}.partial")
        try:
            with gzip.open(compressed, "rb") as stream, partial.open("xb") as out:
                shutil.copyfileobj(stream, out)
            verify_digest(partial, benchmark.fasta_sha256).replace(fasta)
        finally:
            partial.unlink(missing_ok=True)
    fai = Path(f"{fasta}.fai")
    partial_fai = fai.with_suffix(f".{uuid.uuid4().hex}.partial")
    try:
        subprocess.run(
            ["samtools", "faidx", "--fai-idx", partial_fai, fasta], check=True
        )
        verify_digest(partial_fai, benchmark.fai_sha256).replace(fai)
    finally:
        partial_fai.unlink(missing_ok=True)


def merge_bed(bed: Bed) -> Bed:
    result: Bed = {}
    for chrom, spans in bed.items():
        merged: list[tuple[int, int]] = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1]:
                merged[-1] = merged[-1][0], max(end, merged[-1][1])
            else:
                merged.append((start, end))
        if merged:
            result[chrom] = merged
    return result


def read_bed(path: Path, scope: Bed) -> Bed:
    bed: Bed = {}
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if line.strip() and not line.startswith("#"):
                chrom, start, end = line.split(maxsplit=3)[:3]
                if chrom in scope:
                    a, b = int(start), int(end)
                    for lo, hi in scope[chrom]:
                        if max(a, lo) < min(b, hi):
                            bed.setdefault(chrom, []).append((max(a, lo), min(b, hi)))
    return merge_bed(bed)


def intersect(left: Bed, right: Bed) -> Bed:
    result: Bed = {}
    for chrom, lhs in left.items():
        rhs = right.get(chrom, [])
        i = j = 0
        while i < len(lhs) and j < len(rhs):
            a, b = lhs[i]
            c, d = rhs[j]
            if max(a, c) < min(b, d):
                result.setdefault(chrom, []).append((max(a, c), min(b, d)))
            if b <= d:
                i += 1
            else:
                j += 1
    return result


def select_scope(
    lengths: dict[str, int], regions: list[str], *, autosomes: bool
) -> Bed:
    allowed = {"chrX", "chrY"} | (AUTOSOMES if autosomes else frozenset())
    if not regions:
        return {
            chrom: [(0, length)]
            for chrom, length in lengths.items()
            if chrom in allowed
        }
    out: Bed = {}
    for region in regions:
        match = re.fullmatch(r"(chr\w+):([1-9]\d*)-([1-9]\d*)", region)
        if not match:
            raise ValueError(
                f"Expected a region like chrX:2750001-2850000, got {region!r}"
            )
        chrom, start, end = match.groups()
        if chrom not in allowed or not int(start) <= int(end) <= lengths.get(chrom, 0):
            raise ValueError(f"Region {region!r} is outside this benchmark/reference")
        out.setdefault(chrom, []).append((int(start) - 1, int(end)))
    return merge_bed(out)


def write_bed(path: Path, bed: Bed) -> Path:
    with path.open("w", encoding="utf-8") as stream:
        for chrom, spans in bed.items():
            for start, end in spans:
                print(chrom, start, end, sep="\t", file=stream)
    return path


def genotypes(vcf: Path, bed: Path, ploidy: int) -> Counter[str]:
    # Inspect unmodified PASS calls by POS; hap.py can expand haploid X GTs.
    command = [
        "bcftools",
        "query",
        "-R",
        str(bed),
        "--regions-overlap",
        "0",
        "-i",
        'FILTER="PASS" || FILTER="."',
        "-f",
        "[%GT\\n]",
        str(vcf),
    ]
    counts = Counter({"expected": 0, "diploid_encoded_haploid": 0, "unexpected": 0})
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout is not None
        for line in process.stdout:
            alleles = re.split(r"[/|]", line.strip())
            if "." in alleles or all(allele == "0" for allele in alleles):
                continue
            if len(alleles) == ploidy:
                counts["expected"] += 1
            elif ploidy == 1 and len(alleles) == 2 and len(set(alleles)) == 1:
                counts["diploid_encoded_haploid"] += 1
            else:
                counts["unexpected"] += 1
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, command)
    return counts


def check_query(query: Path, scope: Bed, lengths: dict[str, int]) -> None:
    header = subprocess.check_output(["bcftools", "view", "-h", query], text=True)
    samples = next(
        line.split("\t")[9:]
        for line in header.splitlines()
        if line.startswith("#CHROM\t")
    )
    if len(samples) != 1:
        raise ValueError(
            "Provide a variant-only VCF containing exactly one HG002 sample"
        )
    declared = {}
    for line in header.splitlines():
        if not line.startswith("##contig=<") or not line.endswith(">"):
            continue
        fields = dict(
            re.findall(r'(?:^|,)([^=,]+)=("(?:[^"\\]|\\.)*"|[^,]*)', line[10:-1])
        )
        if "ID" in fields and "length" in fields:
            declared[fields["ID"]] = fields["length"]
    for chrom in scope:
        if declared.get(chrom) != str(lengths[chrom]):
            raise ValueError(
                f"Query contig {chrom} is absent or has the wrong reference length"
            )


def ref_base_matches(ref: str, base: str) -> bool:
    """Whether a REF base agrees with the FASTA's: equal, an ambiguity code that
    covers it, or the first base of the FASTA's own code, as VCF writes one."""
    bases = AMBIGUITY.get(base, base)
    return ref in (base, bases[0]) or set(bases) <= set(AMBIGUITY.get(ref, ""))


def check_ambiguous_refs(vcf: Path, fasta: Path) -> None:
    query = ["bcftools", "query", "-i", f"REF~{NOT_ACGTN}"]
    query += ["-f", "%CHROM\\t%POS\\t%REF\\n", str(vcf)]
    records = {
        (chrom, int(pos), ref.upper())
        for chrom, pos, ref in (
            line.split("\t")
            for line in subprocess.check_output(query, text=True).splitlines()
        )
    }
    if not records:
        return
    ordered = sorted(records)
    regions = "".join(
        f"{chrom}:{pos}-{pos + len(ref) - 1}\n" for chrom, pos, ref in ordered
    )
    fetched = subprocess.run(
        ["samtools", "faidx", "-r", "-", str(fasta)],
        input=regions,
        stdout=subprocess.PIPE,
        check=True,
        text=True,
    ).stdout
    sequences = [
        "".join(entry.splitlines()[1:]).upper() for entry in fetched.split(">")[1:]
    ]
    for (chrom, pos, ref), sequence in zip(ordered, sequences, strict=True):
        if len(ref) != len(sequence) or not all(map(ref_base_matches, ref, sequence)):
            raise ValueError(
                f"Reference allele mismatch in {vcf} at {chrom}:{pos}: "
                f"REF {ref}, reference {sequence or 'missing'}"
            )


def check_ref_alleles(vcf: Path, fasta: Path) -> None:
    # GRCh38 keeps IUPAC codes such as Y, and so does the REF of truth records
    # there. bcftools norm rejects them even when they match the reference, so
    # those records are checked here instead.
    check_ambiguous_refs(vcf, fasta)
    view = ["bcftools", "view", "-e", f"REF~{NOT_ACGTN}", "-Ou", str(vcf)]
    norm = ["bcftools", "norm", "-f", str(fasta), "-c", "e"]
    with subprocess.Popen(view, stdout=subprocess.PIPE) as process:
        subprocess.run(
            norm, stdin=process.stdout, check=True, stdout=subprocess.DEVNULL
        )
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, view)


def write_metrics(
    path: Path, rows: Iterable[dict[str, Any]], coverage: dict[str, int]
) -> None:
    with path.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(
            out, METRIC_FIELDS, delimiter="\t", extrasaction="ignore"
        )
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "assessed_bp": coverage[row["Subset"]]})


def summarize(prefix: Path, coverage: dict[str, int]) -> None:
    source = prefix.with_suffix(".extended.csv")
    with source.open(newline="", encoding="utf-8") as stream:
        rows = [
            row
            for row in csv.DictReader(stream)
            if row["Subtype"] == row["Genotype"] == row["QQ"] == "*"
            and row["Filter"] == "PASS"
            and row["Subset"] in coverage
        ]
    if not any(row["Subset"] == "*" and int(float(row["TRUTH.TOTAL"])) for row in rows):
        raise ValueError("hap.py found no PASS truth variants in the assessed scope")
    for row in rows:
        # hap.py can report 0 when nothing was assessed; leave those blank.
        truth_total = float(row["TRUTH.TOTAL"])
        assessed_calls = float(row["QUERY.TOTAL"]) - float(row["QUERY.UNK"])
        if not truth_total:
            row["METRIC.Recall"] = row["METRIC.F1_Score"] = ""
        if not assessed_calls:
            row["METRIC.Precision"] = row["METRIC.F1_Score"] = ""
    write_metrics(prefix.with_suffix(".metrics.tsv"), rows, coverage)


def variant_type(ref: str, alt: str, gt: str) -> str:
    alts = alt.split(",")
    called = {
        alts[int(allele) - 1]
        for allele in re.split(r"[/|]", gt)
        if allele not in {".", "0"}
    }
    same_length = all(len(allele) == len(ref) for allele in called - {"*"})
    return "SNP" if same_length else "INDEL"


def tally(
    vcf: Path, field: str, strata: dict[str, Bed], confidence: Bed
) -> dict[str, Counter[str]]:
    """Count vcfeval statuses by "subset/type", placing each record by its POS.

    SKIPPED counts confident PASS variants that vcfeval left out of the
    comparison, such as those with an allele longer than 1,000 bp.
    """
    starts = {
        name: {chrom: [start for start, _ in spans] for chrom, spans in bed.items()}
        for name, bed in {**strata, "*": confidence}.items()
    }

    def within(name: str, bed: Bed, chrom: str, at: int) -> bool:
        i = bisect_right(starts[name].get(chrom, []), at) - 1
        return i >= 0 and at < bed[chrom][i][1]

    counts: dict[str, Counter[str]] = {}
    template = f"%CHROM\\t%POS\\t%REF\\t%ALT\\t%FILTER\\t%INFO/{field}[\\t%GT]\\n"
    command = ["bcftools", "query", "-f", template, str(vcf)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        assert process.stdout is not None
        for line in process.stdout:
            chrom, pos, ref, alt, filters, status, gt = line.rstrip("\n").split("\t")
            at = int(pos) - 1
            if status in {".", "IGN"}:
                if (
                    filters not in {".", "PASS"}
                    or not re.search(r"[1-9]", gt)
                    or not within("*", confidence, chrom, at)
                ):
                    continue
                status = "SKIPPED"
            kind = variant_type(ref, alt, gt)
            for subset in (
                "*",
                *(name for name, bed in strata.items() if within(name, bed, chrom, at)),
            ):
                counts.setdefault(f"{subset}/{kind}", Counter())[status] += 1
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, command)
    return counts


def vcfeval_rows(
    truth: dict[str, Counter[str]],
    query: dict[str, Counter[str]],
    subsets: Iterable[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for subset in subsets:
        for kind in ("INDEL", "SNP"):
            base = truth.get(f"{subset}/{kind}", Counter())
            calls = query.get(f"{subset}/{kind}", Counter())
            # The _CA statuses share an allele with the other side but not the genotype.
            fn = base["FN"] + base["FN_CA"]
            fp = calls["FP"] + calls["FP_CA"]
            recall = base["TP"] / (base["TP"] + fn) if base["TP"] + fn else None
            precision = calls["TP"] / (calls["TP"] + fp) if calls["TP"] + fp else None
            f1: float | None = None
            if recall is not None and precision is not None:
                total = precision + recall
                f1 = 2 * precision * recall / total if total else 0.0
            rows.append(
                {
                    "Subset": subset,
                    "Type": kind,
                    "TRUTH.TOTAL": base["TP"] + fn,
                    "TRUTH.TP": base["TP"],
                    "TRUTH.FN": fn,
                    "QUERY.TOTAL": calls["TP"] + fp + calls["OUT"],
                    "QUERY.TP": calls["TP"],
                    "QUERY.FP": fp,
                    "QUERY.UNK": calls["OUT"],
                    "FP.gt": calls["FP_CA"],
                    **{
                        name: "" if value is None else f"{value:.6f}"
                        for name, value in (
                            ("METRIC.Precision", precision),
                            ("METRIC.Recall", recall),
                            ("METRIC.F1_Score", f1),
                        )
                    },
                }
            )
    return rows


def score_vcfeval(
    plan: dict[str, Any],
    fasta: Path,
    assessed: Path,
    bounded: list[Path],
    strata: dict[str, Bed],
    confidence: Bed,
    coverage: dict[str, int],
    out: Path,
) -> None:
    rtg, sdf, result = plan["rtg"] or "rtg", out / "reference.sdf", out / "vcfeval"
    for stale in (sdf, result):
        # RTG refuses existing output folders, so clear a failed attempt's.
        if stale.exists():
            shutil.rmtree(stale)
    subprocess.run([rtg, "format", "-o", sdf, fasta], check=True)
    command = [
        rtg,
        "vcfeval",
        "--threads",
        str(plan["threads"]),
        "--template",
        str(sdf),
        "--evaluation-regions",
        str(assessed),
        "--output-mode",
        "annotate",
        "--no-roc",
        "--baseline",
        str(bounded[0]),
        "--calls",
        str(bounded[1]),
        "--output",
        str(result),
    ]
    print(json.dumps(command), flush=True)
    subprocess.run(command, check=True)
    shutil.rmtree(sdf)
    truth = tally(result / "baseline.vcf.gz", "BASE", strata, confidence)
    query = tally(result / "calls.vcf.gz", "CALL", strata, confidence)
    (out / "vcfeval-status.json").write_text(
        json.dumps({"truth": truth, "query": query}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    rows = vcfeval_rows(truth, query, coverage)
    if not any(row["Subset"] == "*" and row["TRUTH.TOTAL"] for row in rows):
        raise ValueError("vcfeval found no PASS truth variants in the assessed scope")
    write_metrics(out / "vcfeval.metrics.tsv", rows, coverage)


def score(benchmark: Benchmark, plan: dict[str, Any], out: Path) -> None:
    cache, query = Path(plan["cache"]), Path(plan["query"])
    fasta = verify_digest(benchmark.fasta(cache), benchmark.fasta_sha256)
    fai = verify_digest(Path(f"{fasta}.fai"), benchmark.fai_sha256)
    lengths = {
        fields[0]: int(fields[1])
        for line in fai.read_text(encoding="utf-8").splitlines()
        if (fields := line.split("\t"))
    }
    scope = select_scope(lengths, plan["regions"], autosomes=benchmark.autosomes)
    truth = benchmark.vcf.verify(benchmark.vcf.path(cache))
    benchmark.index.verify(benchmark.index.path(cache))
    confidence = read_bed(benchmark.bed.verify(benchmark.bed.path(cache)), scope)
    if not confidence:
        raise ValueError("No benchmark bases in the requested scope")
    beds = {
        name: read_bed(asset.verify(asset.path(cache)), scope)
        for name, asset in benchmark.tracks.items()
    }
    ploidy_beds = {name: beds[name] for name in PLOIDY if name != "autosomes"}
    if benchmark.autosomes:
        ploidy_beds["autosomes"] = {
            chrom: spans for chrom, spans in scope.items() if chrom in AUTOSOMES
        }
    strata = {
        f"{name}.{difficulty}": intersect(bed, beds[difficulty])
        for name, bed in ploidy_beds.items()
        for difficulty in DIFFICULTY
    }
    confidence = intersect(
        confidence,
        merge_bed(
            {
                chrom: [
                    span for bed in ploidy_beds.values() for span in bed.get(chrom, ())
                ]
                for chrom in scope
            }
        ),
    )
    if not confidence:
        raise ValueError("No benchmark bases in the selected ploidy strata")
    check_query(query, scope, lengths)
    if plan["regions"] or plan["comparator"] == "vcfeval":
        # Whole contigs retain coordinates but keep RTG's reference formatting small.
        with (out / "slice.fa").open("wb") as stream:
            subprocess.run(
                ["samtools", "faidx", fasta, *scope], stdout=stream, check=True
            )
        fasta = out / "slice.fa"
        subprocess.run(["samtools", "faidx", fasta], check=True)

    scope_path = write_bed(out / "scope.bed", scope)
    bounded = []
    for role, vcf in (("truth", truth), ("query", query)):
        vcf_slice = out / f"{role}.vcf.gz"
        subprocess.run(
            ["bcftools", "view", "-R", scope_path, "-Oz", "-o", vcf_slice, vcf],
            check=True,
        )
        subprocess.run(["bcftools", "index", "-tf", vcf_slice], check=True)
        check_ref_alleles(vcf_slice, fasta)
        bounded.append(vcf_slice)
    assessed = write_bed(out / "assessed.bed", confidence)
    coverage = {
        "*": sum(end - start for spans in confidence.values() for start, end in spans)
    }
    audit = {}
    stratification = out / "strata.tsv"
    with stratification.open("w", encoding="utf-8") as stream:
        for name, bed in {**ploidy_beds, **strata}.items():
            clipped = intersect(confidence, bed)
            if not clipped:
                continue
            bed_path = write_bed(out / f"{name}.bed", clipped)
            print(name, bed_path, sep="\t", file=stream)
            coverage[name] = sum(
                end - start for spans in clipped.values() for start, end in spans
            )
            if name in PLOIDY:
                audit[name] = {
                    "expected_ploidy": PLOIDY[name],
                    **genotypes(bounded[1], bed_path, PLOIDY[name]),
                }
    (out / "query-ploidy.json").write_text(
        json.dumps(audit, indent=2) + "\n", encoding="utf-8"
    )
    if plan["comparator"] == "vcfeval":
        score_vcfeval(
            plan,
            fasta,
            assessed,
            bounded,
            {**ploidy_beds, **strata},
            confidence,
            coverage,
            out,
        )
        return
    prefix = out / "happy"
    command = [
        plan["happy"],
        "--engine",
        "vcfeval",
        "--gender",
        "male",
        "--pass-only",
        "--no-roc",
        "--threads",
        str(plan["threads"]),
        "--scratch-prefix",
        str(out),
        "-r",
        str(fasta),
        "-f",
        str(assessed),
        "--stratification",
        str(stratification),
        "-o",
        str(prefix),
        *map(str, bounded),
    ]
    if plan["rtg"]:
        command.extend(["--engine-vcfeval-path", plan["rtg"]])
    print(json.dumps(command), flush=True)
    subprocess.run(command, check=True)
    summarize(prefix, coverage)


def qualify(args: argparse.Namespace, benchmark: Benchmark) -> None:
    root = args.output.resolve()
    cache, query = args.cache.resolve(), args.query.resolve(strict=True)
    with query.open("rb") as stream:
        query_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    plan = {
        "benchmark": benchmark.name,
        "benchmark_version": benchmark.version,
        "reference_version": benchmark.reference_version,
        "config_sha256": hashlib.sha256(CONFIG.read_bytes()).hexdigest(),
        "caller": args.caller,
        "cache": str(cache),
        "query": str(query),
        "query_sha256": query_sha256,
        "regions": args.region,
        "comparator": args.comparator,
        "happy": args.happy,
        "rtg": args.rtg,
        "threads": args.threads,
    }
    if bool(args.region) == bool(args.slice_from):
        raise ValueError("Specify --region for a slice, or --slice-from for a full run")
    stage = "slice" if args.region else "score"
    if sys.platform != "win32":
        with LongRun(root, name=f"giab-{benchmark.name}", target=args.notify) as run:
            if args.slice_from:
                run.require_slice(args.slice_from)
                sizing = json.loads(
                    (args.slice_from / "plan.json").read_text(encoding="utf-8")
                )
                for key in (
                    "benchmark",
                    "config_sha256",
                    "caller",
                    "comparator",
                    "happy",
                    "rtg",
                ):
                    if plan[key] != sizing.get(key):
                        raise ValueError(f"Sizing slice has a different {key}")
            receipt = root / "plan.json"
            if (
                receipt.is_file()
                and json.loads(receipt.read_text(encoding="utf-8")) != plan
            ):
                raise ValueError(
                    "Run directory already holds a different qualification plan"
                )
            receipt.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
            run.stage(
                stage,
                [
                    sys.executable,
                    "-m",
                    "scripts.giab_qualification",
                    "_score",
                    str(receipt),
                    stage,
                ],
            )
    else:
        raise ValueError("The qualification driver needs Linux (or WSL) or macOS")


def main(argv: list[str] | None = None) -> int:
    config = tomllib.loads(CONFIG.read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    download = commands.add_parser(
        "fetch", help="Download and verify the benchmark and matching reference"
    )
    run = commands.add_parser(
        "run", help="Score an indexed single-sample variants-only VCF"
    )
    for sub in (download, run):
        sub.add_argument("benchmark", choices=config["benchmarks"])
        sub.add_argument("--cache", required=True, type=Path)
    run.add_argument("--query", required=True, type=Path)
    run.add_argument(
        "--caller", required=True, help="Caller/version label for the query"
    )
    run.add_argument("--output", required=True, type=Path)
    run.add_argument("--notify", required=True, help="agent-coord completion recipient")
    run.add_argument(
        "--region",
        action="append",
        default=[],
        help="1-based inclusive slice; repeatable",
    )
    run.add_argument(
        "--slice-from",
        type=Path,
        help="Successful sizing run for this benchmark and caller",
    )
    run.add_argument(
        "--comparator",
        choices=("hap.py", "vcfeval"),
        default="hap.py",
        help="vcfeval runs RTG Tools directly, for hosts without a hap.py build",
    )
    run.add_argument("--happy", default="hap.py", help="hap.py executable")
    run.add_argument("--rtg", help="RTG executable, if not provided by hap.py")
    run.add_argument("--threads", type=int, default=1)
    worker = commands.add_parser("_score")
    worker.add_argument("receipt", type=Path)
    worker.add_argument("stage", choices=("slice", "score"))
    args = parser.parse_args(argv)
    try:
        if args.action == "_score":
            plan = json.loads(args.receipt.read_text(encoding="utf-8"))
            score(
                load_benchmark(config, plan["benchmark"]),
                plan,
                args.receipt.parent / args.stage,
            )
        else:
            benchmark = load_benchmark(config, args.benchmark)
            if args.action == "fetch":
                fetch(benchmark, args.cache)
            else:
                if args.threads < 1:
                    raise ValueError("--threads must be at least one")
                qualify(args, benchmark)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
