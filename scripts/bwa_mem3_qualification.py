"""Compare bwa-mem3 with BWA and BWA-MEM2 on real read pairs, slice first.

See docs/bwa-mem3-qualification.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

# An assert, so that mypy skips the POSIX-only rest of the module on Windows.
assert sys.platform != "win32", "The driver needs Linux (or WSL) or macOS"

from scripts.giab_qualification import (  # noqa: E402
    Bed,
    intersect,
    read_bed,
    select_scope,
    write_bed,
)
from scripts.longrun import LongRun  # noqa: E402

AUTOSOMES = [f"chr{i}" for i in range(1, 23)]
CALL_CHUNK = 10_000_000


@dataclass(frozen=True)
class Mode:
    tool: str
    args: tuple[str, ...] = ()
    # The index files it keeps in memory, and the share of their size it keeps.
    index: tuple[str, ...] = ("bwt.2bit.64", "pac")
    kept: float = 1.0
    working_gib: float = 2.25


NATIVE, AS_MEM2, AS_BWA = (), ("--compat=bwa-mem2",), ("--compat=bwa-mem",)
# Fastest first, so that a run stopped early has the most comparisons.
MODES = {
    "mem3": Mode("bwa-mem3", NATIVE),
    "mem3-as-mem2": Mode("bwa-mem3", AS_MEM2),
    "mem3-as-bwa": Mode("bwa-mem3", AS_BWA),
    "compact-as-bwa": Mode("compact", AS_BWA, kept=0.52, working_gib=3.0),
    "mem2": Mode("bwa-mem2", index=("bwt.2bit.64", "0123"), working_gib=3.0),
    "bwa": Mode("bwa", index=("bwt", "sa", "pac")),
}
PAIRS = [
    ("mem3-as-mem2", "mem2"),
    ("mem3-as-bwa", "bwa"),
    ("mem3", "mem2"),
    ("mem3", "bwa"),
    ("mem2", "bwa"),
    ("compact-as-bwa", "bwa"),
    ("mem3-as-mem2", "bwa"),
    ("mem3", "mem3-as-bwa"),
    ("compact-as-bwa", "mem3-as-bwa"),
]
# Tags that only these modes write: bwa-mem3's hit count, and the mate's MAPQ,
# which BWA-MEM2 leaves out. They are ignored where just one side has them.
OWN_TAGS = {
    "HN": {"mem3"},
    "MQ": {"mem3", "mem3-as-bwa", "compact-as-bwa", "bwa"},
}
FIELDS = ("position", "mapq", "flag", "cigar", "mate", "sequence", "quality")


def publish(path: Path, value: Any) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_header(stream: IO[bytes]) -> tuple[list[bytes], bytes]:
    """The SAM header lines, and the first alignment line (empty at the end)."""
    header = []
    while (line := stream.readline()).startswith(b"@"):
        header.append(line)
    return header, line


def map_reads(plan: dict[str, Any], mode: str, out: Path) -> None:
    """Map to a BAM in input order, hashing the SAM records as they pass."""
    tool = plan["tools"][MODES[mode].tool]["path"]
    command = [
        *(tool, "mem", *MODES[mode].args),
        *("-K", str(plan["batch_bases"]), "-t", str(plan["threads"])),
        *(plan["index"], plan["r1"], plan["r2"]),
    ]
    partial = out / "records.partial.bam"
    records = 0
    clock, start = time.time(), time.monotonic()
    with (out / "mapper.log").open("wb") as log:
        mapper = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log)
        writer = subprocess.Popen(
            ["samtools", "view", "--no-PG", "-@", "2", "-1", "-o", partial, "-"],
            stdin=subprocess.PIPE,
        )
        assert mapper.stdout is not None and writer.stdin is not None
        with mapper.stdout as sam, writer.stdin as bam:
            header, chunk = read_header(sam)
            bam.writelines(header)
            kept = b"".join(line for line in header if not line.startswith(b"@PG"))
            # The whole SAM without @PG is what native/bench and the compact
            # build's measurements hash.
            digest, whole = hashlib.sha256(), hashlib.sha256(kept)
            while chunk:
                digest.update(chunk)
                whole.update(chunk)
                records += chunk.count(b"\n")
                bam.write(chunk)
                chunk = sam.read(1 << 20)
        _, status, usage = os.wait4(mapper.pid, 0)
        mapper.returncode = os.waitstatus_to_exitcode(status)
    wall, elapsed = time.monotonic() - start, time.time() - clock
    if mapper.returncode or writer.wait() or not records:
        raise SystemExit(
            f"{mode}: mapper exit {mapper.returncode}, BAM writer exit "
            f"{writer.wait()}, {records} records; see {out / 'mapper.log'}"
        )
    subprocess.run(["samtools", "quickcheck", partial], check=True)
    partial.replace(out / "records.bam")
    publish(
        out / "result.json",
        {
            "command": command,
            # The two clocks disagree if the machine slept.
            "wall_seconds": wall,
            "clock_seconds": elapsed,
            "cpu_seconds": usage.ru_utime + usage.ru_stime,
            "peak_rss_gib": usage.ru_maxrss
            / (1 << 30 if sys.platform == "darwin" else 1 << 20),
            "records": records,
            "records_sha256": digest.hexdigest(),
            "sam_sha256": whole.hexdigest(),
            "header_sha256": hashlib.sha256(kept).hexdigest(),
        },
    )


def bam_of(steps: Path, mode: str) -> Path:
    """The BAM holding a mode's records, which an identical mode may share."""
    name = f"map-{mode}"
    shared = load(steps / name / "result.json").get("bam", name)
    return Path(steps, shared, "records.bam")


def name_of(line: bytes) -> bytes:
    return line.split(b"\t", 1)[0]


def primary_records(lines: list[bytes]) -> tuple[dict[int, list[bytes]], list[bytes]]:
    """Primary records by mate, and the supplementary and secondary ones."""
    primary, other = {}, []
    for line in lines:
        record = line.rstrip(b"\n").split(b"\t")
        flag = int(record[1])
        if flag & 0x900:
            other.append(line)
        else:
            primary[flag & 0xC0] = record
    return primary, other


def differing_fields(left: list[bytes], right: list[bytes]) -> list[str]:
    def view(record: list[bytes]) -> tuple[Any, ...]:
        reverse = int(record[1]) & 0x10
        mate = record[6:9]
        position = (*record[2:4], reverse)
        return position, record[4], record[1], record[5], mate, record[9], record[10]

    found = [
        name
        for name, a, b in zip(FIELDS, view(left), view(right), strict=True)
        if a != b
    ]
    tags = [{tag[:2]: tag for tag in record[11:]} for record in (left, right)]
    for name in sorted(tags[0].keys() | tags[1].keys()):
        if tags[0].get(name) != tags[1].get(name):
            found.append(f"tag {name.decode()}")
    if not found:
        found.append("tag order")
    return found


@dataclass
class Differences:
    """How two record streams in the same read order differ."""

    counts: Counter[str] = field(default_factory=Counter)
    core: int = 0
    confident_moves: int = 0
    pairs: int = 0
    examples: list[dict[str, str]] = field(default_factory=list)

    def add(self, left: list[bytes], right: list[bytes]) -> None:
        self.pairs += 1
        if len(self.examples) < 20:
            self.examples.append(
                {
                    "left": b"".join(left).decode(),
                    "right": b"".join(right).decode(),
                }
            )
        (primary, other), (primary_r, other_r) = map(primary_records, (left, right))
        if primary.keys() != primary_r.keys():
            raise ValueError(f"Primary records do not pair up: {left} vs {right}")
        for mate, record in primary.items():
            if record == primary_r[mate]:
                continue
            found = differing_fields(record, primary_r[mate])
            self.counts["primary records"] += 1
            self.counts.update(found)
            self.core += any(name in FIELDS for name in found)
            self.confident_moves += (
                "position" in found
                and max(int(record[4]), int(primary_r[mate][4])) > 19
            )
        if other != other_r:
            changed = Counter(other)
            changed.subtract(other_r)
            count = sum(map(abs, changed.values()))
            self.counts["supplementary or secondary records"] += count
            core = Counter(
                tuple(line.rstrip(b"\r\n").split(b"\t")[:11]) for line in other
            )
            core.subtract(
                tuple(line.rstrip(b"\r\n").split(b"\t")[:11]) for line in other_r
            )
            self.core += sum(map(abs, core.values()))
            if not count:
                self.counts["supplementary order"] += 1


def compare_streams(left: Iterator[bytes], right: Iterator[bytes]) -> Differences:
    result = Differences()
    last = b""
    a, b = next(left, b""), next(right, b"")
    while a or b:
        if a == b:
            last = a
            a, b = next(left, b""), next(right, b"")
            continue
        # One side can have extra supplementary records for the last read.
        names = {name_of(line) for line in (a, b) if line}
        name = name_of(last) if name_of(last) in names else name_of(a or b)
        groups: tuple[list[bytes], list[bytes]] = [], []
        while a and name_of(a) == name:
            groups[0].append(a)
            a = next(left, b"")
        while b and name_of(b) == name:
            groups[1].append(b)
            b = next(right, b"")
        if name != name_of(last) and not all(groups):
            raise ValueError(f"Reads are in a different order near {name!r}")
        result.add(*groups)
        last = (groups[0] or groups[1])[-1]
    return result


def compare(plan: dict[str, Any], steps: Path, out: Path) -> None:
    results = {mode: load(steps / f"map-{mode}/result.json") for mode in plan["modes"]}
    # Equal digests need no second comparison of the same two record sets.
    done: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    rows = []
    for left, right in PAIRS:
        if left not in results or right not in results:
            continue
        ignored = [
            tag
            for tag, modes in OWN_TAGS.items()
            if (left in modes) != (right in modes)
        ]
        digests = tuple(results[mode]["records_sha256"] for mode in (left, right))
        key = digests[0], digests[1], tuple(ignored)
        if key[0] != key[1] and key not in done:
            views = [
                subprocess.Popen(
                    ["samtools", "view", "-@", "2", *(f"-x{tag}" for tag in ignored)]
                    + [str(bam_of(steps, mode))],
                    stdout=subprocess.PIPE,
                )
                for mode in (left, right)
            ]
            assert views[0].stdout is not None and views[1].stdout is not None
            found = compare_streams(iter(views[0].stdout), iter(views[1].stdout))
            if any(view.wait() for view in views):
                raise SystemExit("samtools view failed")
            done[key] = {
                "ignored_tags": ignored,
                "differing_pairs": found.pairs,
                "core_differences": found.core,
                "moved_at_mapq_20": found.confident_moves,
                "classes": dict(found.counts.most_common()),
                "examples": found.examples,
            }
        rows.append(
            {
                "left": left,
                "right": right,
                "identical_records": key[0] == key[1],
                "identical_header": results[left]["header_sha256"]
                == results[right]["header_sha256"],
                **done.get(key, {"differing_pairs": 0, "core_differences": 0}),
            }
        )
    publish(out / "result.json", rows)


def pipeline(*commands: Sequence[object]) -> None:
    """Run commands joined by pipes; fail if any of them fails."""
    processes: list[subprocess.Popen[bytes]] = []
    for index, command in enumerate(commands):
        source = processes[-1].stdout if processes else None
        processes.append(
            subprocess.Popen(
                [str(part) for part in command],
                stdin=source,
                stdout=subprocess.PIPE if index < len(commands) - 1 else None,
            )
        )
        if source:
            source.close()
    statuses = [process.wait() for process in processes]
    if any(statuses):
        raise SystemExit(f"Exit codes {statuses}: {commands}")


def output(*command: object) -> str:
    return subprocess.check_output([str(part) for part in command], text=True)


def normalized(
    plan: dict[str, Any], source: Path | str, kind: str, bed: Path, target: Path
) -> int:
    """Split, left-aligned, unique alleles of one type that start in the BED."""
    pipeline(
        ["bcftools", "view", "-R", bed, "--regions-overlap", "2", "-Ou", source],
        ["bcftools", "norm", "-m", "-any", "-f", plan["fasta"], "-Ou"],
        ["bcftools", "view", "-c", "1", "-v", kind, "-Ou"]
        + ["-T", bed, "--targets-overlap", "0"],
        ["bcftools", "sort", "-T", f"{target}.sort", "-Ou"],
        ["bcftools", "norm", "-d", "exact", "-Oz", "-o", target],
    )
    subprocess.run(["bcftools", "index", "-tf", target], check=True)
    return int(output("bcftools", "index", "-n", target))


def call_scope(plan: dict[str, Any]) -> Bed:
    fai = Path(plan["fasta"] + ".fai").read_text(encoding="utf-8").splitlines()
    lengths = {row.split("\t")[0]: int(row.split("\t")[1]) for row in fai}
    regions = plan["regions"] or [f"{c}:1-{lengths[c]}" for c in AUTOSOMES]
    return select_scope(lengths, regions, autosomes=True)


def call_chunks(plan: dict[str, Any]) -> list[str]:
    return [
        f"{chrom}:{start + 1}-{min(start + CALL_CHUNK, end)}"
        for chrom, spans in call_scope(plan).items()
        for lo, end in spans
        for start in range(lo, end, CALL_CHUNK)
    ]


def call(plan: dict[str, Any], bam: Path, out: Path) -> dict[str, Any]:
    """The default bcftools caller's SNP and indel passes, scored by allele."""
    start = time.monotonic()
    ordered = out / "sorted.bam"
    threads = str(plan["threads"])
    subprocess.run(
        ["samtools", "sort", "--no-PG", "-@", threads, "-m", "400M", "-l", "1"]
        + ["-T", str(out / "sort"), "-o", str(ordered), str(bam)],
        check=True,
    )
    subprocess.run(["samtools", "index", "-@", threads, str(ordered)], check=True)
    sorted_at = time.monotonic()
    result: dict[str, Any] = {}
    chunks = call_chunks(plan)
    for kind in ("snps", "indels"):
        parts = [out / f"{kind}-{i:04}.bcf" for i in range(len(chunks))]

        def run(
            chunk: str, part: Path, skip: Sequence[str] = ("-I",) * (kind == "snps")
        ) -> None:
            pipeline(
                ["bcftools", "mpileup", "-B", "-C", "50", *skip, "-Ou"]
                + ["-r", chunk, "-f", plan["fasta"], ordered],
                ["bcftools", "call", "-P", "0", "-m", "-v", "-Ob", "-o", part],
            )
            subprocess.run(["bcftools", "index", "-f", str(part)], check=True)

        with ThreadPoolExecutor(plan["threads"]) as pool:
            list(pool.map(run, chunks, parts))
        called = out / f"{kind}.bcf"
        pipeline(["bcftools", "concat", "--no-version", "-Ob", "-o", called, *parts])
        subprocess.run(["bcftools", "index", "-f", str(called)], check=True)
        for part in parts:
            part.unlink()
            Path(f"{part}.csi").unlink()
        body = output("bcftools", "view", "-H", "-v", kind, called)
        query, truth = out / f"{kind}.query.vcf.gz", out.parent / f"{kind}.truth.vcf.gz"
        calls = normalized(plan, called, kind, out.parent / "assessed.bed", query)
        expected = int(output("bcftools", "index", "-n", truth))
        shared = output("bcftools", "isec", "-n=2", "-w1", "-c", "none", query, truth)
        matched = sum(not line.startswith("#") for line in shared.splitlines())
        result[kind] = {
            "matched": matched,
            "called": calls,
            "truth": expected,
            "precision": matched / calls if calls else None,
            "recall": matched / expected if expected else None,
            "f1": 2 * matched / (calls + expected) if calls + expected else None,
            "calls_sha256": hashlib.sha256(body.encode()).hexdigest(),
        }
    ordered.unlink()
    Path(f"{ordered}.bai").unlink()
    result["sort_seconds"] = sorted_at - start
    result["call_seconds"] = time.monotonic() - sorted_at
    return result


def call_groups(plan: dict[str, Any], steps: Path) -> dict[str, str]:
    """The mode whose calls stand for each mode's calls."""
    groups: dict[str, str] = {}
    digests = {
        mode: load(steps / f"map-{mode}/result.json")["records_sha256"]
        for mode in plan["modes"]
    }
    same = {
        frozenset((row["left"], row["right"]))
        for row in load(steps / "compare/result.json")
        # bcftools does not read the tags that -B leaves unused, so a full run
        # calls once for records that agree in the SAM columns before the tags.
        if row["identical_records"]
        or (plan["stage"] == "full" and not row["core_differences"])
    }
    for mode in plan["modes"]:
        groups[mode] = next(
            (
                other
                for other in dict.fromkeys(groups.values())
                if digests[mode] == digests[other] or frozenset((mode, other)) in same
            ),
            mode,
        )
    return groups


def calls(plan: dict[str, Any], steps: Path, out: Path) -> None:
    scope = call_scope(plan)
    bed = write_bed(
        out / "assessed.bed", intersect(read_bed(Path(plan["truth_bed"]), scope), scope)
    )
    truth = f"{plan['truth_vcf']}##idx##{plan['truth_index']}"
    for kind in ("snps", "indels"):
        normalized(plan, truth, kind, bed, out / f"{kind}.truth.vcf.gz")
    groups = call_groups(plan, steps)
    scored: dict[str, Any] = {}
    for mode in dict.fromkeys(groups.values()):
        directory = out / mode
        directory.mkdir(exist_ok=True)
        saved = directory / "result.json"
        if not saved.is_file():
            publish(saved, call(plan, bam_of(steps, mode), directory))
        scored[mode] = load(saved)
    publish(out / "result.json", {"called_from": groups, "scores": scored})


def report(plan: dict[str, Any], steps: Path, out: Path) -> None:
    scale = plan["full_pairs"] / plan["pairs"]
    lines = [
        f"{plan['pairs']:,} pairs, {plan['threads']} threads; "
        f"full run {plan['full_pairs']:,} pairs (x{scale:.1f}).",
        "",
        "|Mapper|Wall s|CPU s|Peak RSS GiB|Records|SHA-256|Projected h|",
        "|---|---:|---:|---:|---:|---|---:|",
    ]
    for mode in plan["modes"]:
        row = load(steps / f"map-{mode}/result.json")
        lines.append(
            f"|{mode}|{row['wall_seconds']:.1f}|{row['cpu_seconds']:.0f}"
            f"|{row['peak_rss_gib']:.2f}|{row['records']:,}"
            f"|`{row['records_sha256'][:16]}`|{row['wall_seconds'] * scale / 3600:.2f}|"
        )
    lines += [
        "",
        "|Compared|Identical records|Identical header|Tags ignored"
        "|Pairs still differing|Records differing before the tags|Classes|",
        "|---|---|---|---|---:|---:|---|",
    ]
    for row in load(steps / "compare/result.json"):
        classes = ", ".join(f"{k}: {v:,}" for k, v in row.get("classes", {}).items())
        lines.append(
            f"|{row['left']} vs {row['right']}|{row['identical_records']}"
            f"|{row['identical_header']}|{' '.join(row.get('ignored_tags', []))}|{row['differing_pairs']:,}"
            f"|{row['core_differences']:,}|{classes or 'none'}|"
        )
    if plan["truth_vcf"]:
        scored = load(steps / "calls/result.json")
        lines += [
            "",
            "|Mapper|Type|Matched / called / truth|Precision|Recall|F1|Calls SHA-256|",
            "|---|---|---:|---:|---:|---:|---|",
        ]
        for mode, source in scored["called_from"].items():
            for kind in ("snps", "indels"):
                row = scored["scores"][source][kind]
                metrics = "|".join(
                    "" if row[name] is None else f"{row[name]:.4%}"
                    for name in ("precision", "recall", "f1")
                )
                lines.append(
                    f"|{mode}|{kind}|{row['matched']:,} / {row['called']:,} / "
                    f"{row['truth']:,}|{metrics}|`{row['calls_sha256'][:16]}`|"
                )
    text = "\n".join(lines) + "\n"
    (out / "summary.md").write_text(text, encoding="utf-8")
    print(text)
    publish(out / "result.json", {"summary": str(out / "summary.md")})


def step_names(plan: dict[str, Any]) -> list[str]:
    calling = ["calls"] if plan["truth_vcf"] else []
    return [*(f"map-{mode}" for mode in plan["modes"]), "compare", *calling, "report"]


def step(plan: dict[str, Any], root: Path, name: str) -> None:
    steps = root / "steps"
    out = steps / name
    out.mkdir(parents=True, exist_ok=True)
    if (out / "result.json").is_file():
        # A full run stopped between a step's result and its PASS marker.
        print(f"{name}: kept")
        return
    if name.startswith("map-"):
        mode = name.removeprefix("map-")
        map_reads(plan, mode, out)
        result = load(out / "result.json")
        for other in plan["modes"][: plan["modes"].index(mode)]:
            earlier = load(steps / f"map-{other}/result.json")
            if earlier["records_sha256"] == result["records_sha256"]:
                result["bam"] = earlier.get("bam", f"map-{other}")
                publish(out / "result.json", result)
                (out / "records.bam").unlink()
                break
    elif name == "compare":
        compare(plan, steps, out)
    elif name == "calls":
        calls(plan, steps, out)
    else:
        report(plan, steps, out)


def lease_mib(plan: dict[str, Any], name: str) -> int:
    """The loaded index, 24 bytes for each base of a read batch, and working memory.

    Together at least 0.2 GiB over every peak measured for #3052 (6 to 16 threads).
    """
    mode = MODES[name]
    index = sum(Path(f"{plan['index']}.{part}").stat().st_size for part in mode.index)
    working = mode.working_gib * (1 << 30) + 24 * plan["batch_bases"]
    return int((index * mode.kept + working) / (1 << 20))


def step_command(plan: dict[str, Any], root: Path, name: str) -> list[str]:
    command = [sys.executable, "-m", "scripts.bwa_mem3_qualification", "_step"]
    command += [str(root / "plan.json"), name]
    if sys.platform == "darwin":
        command = ["caffeinate", "-i", *command]
    if not plan["lease"]:
        return command
    mapping = name.startswith("map-")
    if mapping:
        threads, mib = plan["threads"], lease_mib(plan, name.removeprefix("map-"))
    elif name == "calls":
        # samtools sort takes 400 MB a thread.
        threads, mib = plan["threads"], 1024 + 512 * plan["threads"]
    else:
        threads, mib = 2, 1024
    label = f"mem3 qualification {Path(plan['index']).name} {name}"
    lease = ["agent-coord", "run", "--label", label]
    lease += ["--cores", str(threads), "--mem", f"{mib}M"]
    if plan["max_wait"]:
        lease += ["--max-wait", plan["max_wait"]]
    return [*lease, "--", *command]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def truth_index(vcf: Path) -> Path:
    """Use HTSlib's preferred CSI or TBI, including short index names."""
    for suffix in (".csi", ".tbi"):
        for path in (Path(f"{vcf}{suffix}"), vcf.with_suffix(suffix)):
            if path.is_file():
                return path
    raise ValueError(f"No CSI or TBI index for {vcf}")


def make_plan(args: argparse.Namespace) -> dict[str, Any]:
    tools = {}
    for name in ("bwa", "bwa-mem2", "bwa-mem3", "compact"):
        path = getattr(args, name.replace("-", "_"))
        if path:
            path = path.resolve(strict=True)
            tools[name] = {"path": str(path), "sha256": sha256(path)}
    modes = [
        mode
        for mode, spec in MODES.items()
        if spec.tool in tools and mode in (args.mode or MODES)
    ]
    if len(modes) < 2:
        raise ValueError("Give at least two mappers or modes to compare")
    compared = {mode for pair in PAIRS if set(pair) <= set(modes) for mode in pair}
    if alone := [mode for mode in modes if mode not in compared]:
        raise ValueError(
            f"Nothing to compare with {', '.join(alone)}: add BWA or BWA-MEM2, "
            "or choose other modes with --mode"
        )
    used = {MODES[mode].tool for mode in modes}
    tools = {name: tool for name, tool in tools.items() if name in used}
    calling = (args.truth_vcf, args.truth_bed, args.fasta)
    if any(calling) and not all(calling):
        raise ValueError("Calling needs --fasta, --truth-vcf and --truth-bed together")
    return {
        "stage": args.stage,
        "modes": modes,
        "tools": tools,
        "threads": args.threads,
        "index": str(args.index.absolute()),
        "r1": str(args.r1.absolute()),
        "r2": str(args.r2.absolute()),
        "batch_bases": args.batch_bases,
        "pairs": args.pairs,
        "full_pairs": args.full_pairs,
        "fasta": str(args.fasta.absolute()) if args.fasta else None,
        "truth_vcf": str(args.truth_vcf.absolute()) if args.truth_vcf else None,
        "truth_index": str(truth_index(args.truth_vcf.absolute()))
        if args.truth_vcf
        else None,
        "truth_bed": str(args.truth_bed.absolute()) if args.truth_bed else None,
        "regions": args.region,
        "lease": args.lease,
        "max_wait": args.max_wait,
    }


def input_paths(plan: dict[str, Any]) -> dict[str, str]:
    """Every index file, read and truth file, by its role in the run."""
    suffixes = {"amb", "ann", "pac"}
    suffixes.update(*(MODES[mode].index for mode in plan["modes"]))
    paths = {f"index.{suffix}": f"{plan['index']}.{suffix}" for suffix in suffixes}
    roles = ["r1", "r2"]
    if plan["truth_vcf"]:
        roles += ["fasta", "truth_vcf", "truth_bed"]
        paths["fasta.fai"] = f"{plan['fasta']}.fai"
        paths["truth_vcf.index"] = plan["truth_index"]
        if Path(f"{plan['fasta']}.gzi").is_file():
            paths["fasta.gzi"] = f"{plan['fasta']}.gzi"
    return dict(sorted(paths.items())) | {role: plan[role] for role in roles}


def pinned_inputs(plan: dict[str, Any], pins: Path) -> dict[str, str]:
    """The pinned SHA-256 of every input, by role."""
    expected = {}
    for line in pins.read_text(encoding="utf-8").splitlines():
        digest, path = line.split(maxsplit=1)
        expected[str((pins.parent / path).absolute())] = digest.lower()
    inputs = {}
    for role, path in input_paths(plan).items():
        if path not in expected:
            raise ValueError(f"{pins} has no SHA-256 for {path}")
        inputs[role] = expected[path]
    return inputs


def check_slices(run: LongRun, plan: dict[str, Any], slices: list[Path]) -> None:
    """Both slices must have passed with this run's builds and settings.

    Whole-genome pairs predict run time and memory; only one region at full
    depth predicts calls. A slice can't be both.
    """
    reads: dict[str, set[tuple[str, str]]] = {"sizing": set(), "calling": set()}
    for root in slices:
        run.require_slice(root)
        earlier = load(root / "plan.json")
        for key in ("threads", "batch_bases"):
            if earlier[key] != plan[key]:
                raise ValueError(f"{root} has a different {key}")
        for mode in plan["modes"]:
            tool = MODES[mode].tool
            if (
                mode not in earlier["modes"]
                or earlier["tools"][tool]["sha256"] != plan["tools"][tool]["sha256"]
            ):
                raise ValueError(f"{root} did not test {mode} on this build")
        # Slices from before plans recorded their inputs prove nothing about them.
        inputs = earlier.get("inputs", {})
        shared = [role for role in plan["inputs"] if role.startswith("index.")]
        if earlier["truth_vcf"]:
            shared.extend(("fasta", "fasta.fai"))
            if "fasta.gzi" in plan["inputs"] or "fasta.gzi" in inputs:
                shared.append("fasta.gzi")
            if inputs.get("truth_vcf") == plan["inputs"]["truth_vcf"]:
                shared.append("truth_vcf.index")
        for role in shared:
            if inputs.get(role) != plan["inputs"].get(role):
                raise ValueError(f"{root} has a different {role}")
        reads_used = inputs["r1"], inputs["r2"]
        if not earlier["regions"]:
            reads["sizing"].add(reads_used)
        elif earlier["truth_vcf"]:
            reads["calling"].add(reads_used)
    if not reads["sizing"]:
        raise ValueError("No slice of whole-genome read pairs (without --region)")
    if not reads["calling"]:
        raise ValueError("No slice of one region with variant calling")
    if reads["sizing"] & reads["calling"]:
        raise ValueError("The sizing and calling slices map the same reads")


def qualify(args: argparse.Namespace) -> None:
    root = args.output.resolve()
    with LongRun(root, name=f"mem3-{root.name}", target=args.notify) as run:
        plan = make_plan(args)
        # A replaced input changes the plan, so no earlier result can stand for it.
        plan["inputs"] = pinned_inputs(plan, args.pins)
        if args.stage == "full":
            if not args.slice_from or not plan["truth_vcf"] or plan["regions"]:
                raise ValueError(
                    "A full run needs --slice-from and genome-wide truth files"
                )
            check_slices(run, plan, args.slice_from)
        receipt = root / "plan.json"
        if receipt.is_file() and load(receipt) != plan:
            raise ValueError(f"{root} holds a run with a different plan")
        for role, path in input_paths(plan).items():
            run.check_sha256(Path(path), plan["inputs"][role])
        publish(receipt, plan)
        if args.stage == "slice":
            command = [sys.executable, "-m", "scripts.bwa_mem3_qualification"]
            run.stage("slice", [*command, "_slice", str(receipt)])
        else:
            for name in step_names(plan):
                run.stage(name, step_command(plan, root, name))


def positive_pairs(value: str) -> int:
    count = int(value)
    if count <= 0:
        raise argparse.ArgumentTypeError("Read pair counts must be positive")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="stage", required=True)
    for stage in ("slice", "full"):
        sub = commands.add_parser(stage)
        for name in ("bwa", "bwa-mem2", "bwa-mem3", "compact"):
            sub.add_argument(f"--{name}", type=Path, help=f"{name} executable")
        for name in ("index", "r1", "r2", "pins", "output"):
            sub.add_argument(f"--{name}", type=Path, required=True)
        sub.add_argument(
            "--pairs", type=positive_pairs, required=True, help="Read pairs given"
        )
        sub.add_argument("--full-pairs", type=positive_pairs, default=355_791_257)
        sub.add_argument("--fasta", type=Path)
        sub.add_argument("--truth-vcf", type=Path)
        sub.add_argument("--truth-bed", type=Path)
        sub.add_argument("--region", action="append", default=[])
        sub.add_argument(
            "--mode",
            action="append",
            choices=MODES,
            help="Run only these; default: every mode of the given executables. "
            "Each needs another to be compared with",
        )
        sub.add_argument(
            "--batch-bases", type=int, default=100_000_000, help="Mapper -K"
        )
        sub.add_argument("--threads", type=int, default=16)
        sub.add_argument("--notify", required=True, help="agent-coord recipient")
        sub.add_argument(
            "--lease", action="store_true", help="Lease each step with agent-coord"
        )
        sub.add_argument("--max-wait", help="Longest wait for one step's lease")
    commands.choices["full"].add_argument(
        "--slice-from",
        type=Path,
        action="append",
        help="Passing slice; give a whole-genome one and a calling one",
    )
    for stage in ("_slice", "_step"):
        sub = commands.add_parser(stage)
        sub.add_argument("receipt", type=Path)
    commands.choices["_step"].add_argument("name")
    args = parser.parse_args(argv)
    if args.stage in {"slice", "full"}:
        try:
            qualify(args)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        return 0
    plan, root = load(args.receipt), args.receipt.parent
    if args.stage == "_step":
        step(plan, root, args.name)
        return 0
    for name in step_names(plan):
        if (root / "steps" / name / "result.json").is_file():
            print(f"{name}: kept", flush=True)
            continue
        result = subprocess.run(step_command(plan, root, name))
        if result.returncode:
            print(f"Step {name} failed", file=sys.stderr)
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
