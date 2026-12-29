"""Compare VCF bodies, reporting QUAL/PL separately only for reordered alignments.

Inputs must be normalized, identically ordered plain-text VCFs (use bcftools view
-Ov for BCF/compressed inputs). No caller, filter, or normalization changes are
covered by --reordered-alignments. See docs/call-equivalence.md.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator
from itertools import zip_longest
from pathlib import Path
from typing import TextIO


def _records(source: TextIO, metadata: list[str]) -> Iterator[str]:
    seen_header = False
    for raw in source:
        line = raw.rstrip("\r\n")
        if line.startswith("##"):
            metadata.append(line)
            continue
        if line.startswith("#CHROM\t"):
            if seen_header:
                raise ValueError("Expected exactly one #CHROM header")
            seen_header = True
        elif line.startswith("#") or not seen_header:
            raise ValueError("Expected a #CHROM header before VCF records")
        yield line
    if not seen_header:
        raise ValueError("Missing #CHROM header")


def _without_confidence(line: str) -> tuple[list[str], dict[str, object]]:
    fields = line.split("\t")
    if len(fields) < 8:
        raise ValueError("Expected a VCF record with at least eight columns")
    confidence: dict[str, object] = {"QUAL": fields[5], "PL": []}
    fields[5] = "."
    if len(fields) > 8:
        keys = fields[8].split(":")
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate FORMAT key")
        if "PL" in keys:
            index = keys.index("PL")
            likelihoods = []
            for sample in range(9, len(fields)):
                values = fields[sample].split(":")
                if len(values) > len(keys):
                    raise ValueError("More sample values than FORMAT keys")
                values += ["."] * (len(keys) - len(values))
                likelihoods.append(values.pop(index))
                fields[sample] = ":".join(values)
            # Keep FORMAT itself exact: dropping or moving PL is not a value change.
            confidence["PL"] = likelihoods
    return fields, confidence


def compare_vcfs(
    left: TextIO,
    right: TextIO,
    report: TextIO,
    *,
    reordered_alignments: bool = False,
) -> bool:
    """Write every differing body row and a summary as JSONL; return equivalence.

    The default requires exact body equality. The opt-in ignores only QUAL and
    FORMAT/PL in the acceptance decision, never in the evidence. Sample names,
    alleles, GT, INFO/DP, FORMAT/DP, AD and all other fields remain exact.
    """
    differences = confidence_differences = rejected = compared_records = 0
    left_metadata: list[str] = []
    right_metadata: list[str] = []
    pairs = zip_longest(_records(left, left_metadata), _records(right, right_metadata))
    for row, (a, b) in enumerate(pairs, 1):
        if (
            a is not None
            and b is not None
            and not (a.startswith("#") or b.startswith("#"))
        ):
            compared_records += 1
        if a == b:
            continue
        differences += 1
        accepted = False
        detail: dict[str, object] = {"row": row, "left": a, "right": b}
        if (
            a is not None
            and b is not None
            and not (a.startswith("#") or b.startswith("#"))
        ):
            strict_a, confidence_a = _without_confidence(a)
            strict_b, confidence_b = _without_confidence(b)
            if confidence_a != confidence_b:
                confidence_differences += 1
                detail["confidence"] = {"left": confidence_a, "right": confidence_b}
            accepted = reordered_alignments and strict_a == strict_b
        rejected += not accepted
        detail["accepted"] = accepted
        report.write(json.dumps(detail) + "\n")
    report.write(
        json.dumps(
            {
                "summary": {
                    "mode": "reordered-alignments" if reordered_alignments else "exact",
                    "compared_records": compared_records,
                    "metadata_differs": left_metadata != right_metadata,
                    "differing_rows": differences,
                    "confidence_differing_rows": confidence_differences,
                    "rejected_rows": rejected,
                    "equivalent": rejected == 0,
                }
            }
        )
        + "\n"
    )
    return rejected == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument(
        "--report", type=Path, required=True, help="JSONL evidence destination"
    )
    parser.add_argument(
        "--reordered-alignments",
        action="store_true",
        help="Report QUAL/PL separately; require every other field to match exactly",
    )
    args = parser.parse_args()
    if args.report.resolve() in {args.left.resolve(), args.right.resolve()} or (
        args.report.exists()
        and any(args.report.samefile(source) for source in (args.left, args.right))
    ):
        parser.error("Report must not overwrite an input")
    with (
        args.left.open(encoding="utf-8") as left,
        args.right.open(encoding="utf-8") as right,
        args.report.open("w", encoding="utf-8") as report,
    ):
        return (
            0
            if compare_vcfs(
                left, right, report, reordered_alignments=args.reordered_alignments
            )
            else 1
        )


if __name__ == "__main__":
    raise SystemExit(main())
