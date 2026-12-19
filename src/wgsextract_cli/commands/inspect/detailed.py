"""`inspect --detailed`: the chromosome table, depth, breadth and sex call made
from an indexed alignment's counts."""

import csv
import io
from typing import Any

from wgsextract_cli.commands.inspect._reporting import reference_model_name
from wgsextract_cli.commands.inspect.metrics import (
    DEPTH_COUNTED,
    DEPTH_SAMPLED,
    LONG_READ_MIN_LEN,
    SEX_INFERENCE_VERSION,
    contig_key,
    generate_chrom_table,
    infer_sex_call,
)
from wgsextract_cli.commands.inspect.ncounts import n_lengths_digest

# The detailed chromosome table's CSV columns (`inspect --detailed --csv`).
CHROMOSOME_CSV_COLUMNS = [
    "Seq Name",
    "Model Len",
    "Model N Len",
    "# Segs Map",
    "Map Gbases",
    "Map ARD",
    "Breadth Coverage",
]


def _detailed_metrics(
    data: dict[str, Any],
    idx_stats: list[Any],
    total_unmapped: int,
    coverage_map: dict[str, str],
    n_lengths: dict[str, int],
    mapped_bases: dict[str, float] | None = None,
    input_file: str | None = None,
    reference: str | None = None,
) -> dict[str, Any]:
    total_reads = sum(s["mapped"] + s["unmapped"] for s in idx_stats)
    avg_len = data["avg_read_len"]
    ref_model_str = data["ref_model_str"]
    ref_model_name = reference_model_name(ref_model_str)

    mapped_by_key: dict[str, int] = {}
    for s in idx_stats:
        if s["name"] != "*":
            key = contig_key(s["name"])
            mapped_by_key[key] = mapped_by_key.get(key, 0) + s["mapped"]
    call = infer_sex_call(idx_stats, alignment=input_file, reference=reference)
    gender = call.sex

    chrom_table = generate_chrom_table(
        idx_stats,
        avg_len,
        gender,
        ref_model_name,
        coverage_map,
        n_counts=n_lengths,
        mapped_bases=mapped_bases,
    )
    total_row = next(r for r in chrom_table if r[1] == "Total")
    other_row = next((r for r in chrom_table if r[1] == "Other"), None)
    mapped_segs = total_row[4] + (other_row[4] if other_row else 0)
    total_bases = total_row[8] + (other_row[8] if other_row else 0)
    eff_len = total_row[2] - total_row[3] + 0.0001
    # Measured mapped bases exclude soft clips, so the unmapped reads are added
    # to them, rather than every record counted at the mean read length.
    raw_bases = (
        total_bases + total_unmapped * avg_len
        if mapped_bases is not None
        else total_reads * avg_len
    )

    present = {k for k, v in mapped_by_key.items() if v > 0}
    content = {
        "Auto": any(k.isdigit() for k in present),
        "X": "X" in present,
        "Y": "Y" in present,
        "Mito": "M" in present,
        "Other": any(not k.isdigit() and k not in {"X", "Y", "M"} for k in present),
        "Unmap": total_unmapped > 0,
    }

    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(CHROMOSOME_CSV_COLUMNS)
    for row in chrom_table:
        cw.writerow(
            [row[1], row[2], row[3], row[4], f"{row[5]:.2f}", f"{row[6]:.0f}", row[7]]
        )

    return {
        "gender": gender,
        "sex_call": list(call),
        "sex_inference_version": SEX_INFERENCE_VERSION,
        "refined_ns": bool(n_lengths),
        # The N counts depth and breadth left out; new ones recompute the table.
        "n_lengths_digest": n_lengths_digest(n_lengths),
        "file_content": ", ".join(k for k, v in content.items() if v),
        "depth_method": DEPTH_SAMPLED if mapped_bases is not None else DEPTH_COUNTED,
        "chromosome_depths": {
            row[1]: row[8] / (row[2] - row[3] + 0.0001)
            for row in chrom_table
            if row[1] not in {"Total", "Other"}
            and (mapped_bases is None or row[1] in mapped_bases)
        },
        # Marks the depths current; left out when long reads couldn't be
        # sampled, so the next run (or genotype QC) tries again.
        "contig_bases": {row[1]: round(row[8]) for row in chrom_table}
        if mapped_bases is not None or avg_len <= LONG_READ_MIN_LEN
        else None,
        "metrics": {
            "ard_mapped": total_row[8] / eff_len,
            "ard_raw": raw_bases / eff_len,
            "gbases_mapped": total_bases / (10**9),
            "gbases_raw": raw_bases / (10**9),
            "reads_mapped_m": mapped_segs / 1_000_000,
            "reads_raw_m": total_reads / 1_000_000,
            "reads_mapped_pct": (mapped_segs / total_reads * 100)
            if total_reads > 0
            else 0,
            "reads_raw_pct": 100.0,
        },
        "chrom_table_csv": si.getvalue(),
    }
