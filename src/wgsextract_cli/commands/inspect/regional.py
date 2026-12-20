"""Coverage reporting that does not read or update whole-file metrics."""

import csv
import io
from pathlib import Path

from wgsextract_cli.commands.inspect._tables import CHROMOSOME_TABLE
from wgsextract_cli.commands.inspect.metrics import IdxStat, contig_key
from wgsextract_cli.commands.inspect.render import region_file_tag
from wgsextract_cli.commands.qc import coverage as reports
from wgsextract_cli.core.ref_library.models import sequence_lengths
from wgsextract_cli.core.region_selection import literal_region
from wgsextract_cli.core.results import current_result, human_output
from wgsextract_cli.core.table_writer import table_path, write_table


def report_region(
    input_file: str,
    resolved_ref: str | None,
    header: str,
    outdir: str,
    region: str,
    n_lengths: dict[str, int],
    metadata: dict[str, str],
    *,
    coverage_mode: str | None,
    table_format: str | None,
    as_csv: bool,
    with_bins: bool,
) -> None:
    # Header lengths are enough to choose sampled windows. Regional work
    # must not gather global read counts, sex, or first-record QC.
    lengths = sequence_lengths(header)
    stats = [
        IdxStat(name=name, length=length, mapped=0, unmapped=0)
        for name, length in lengths.items()
    ]
    coverage = reports.coverage_map(
        coverage_mode,
        input_file,
        resolved_ref,
        stats,
        outdir,
        region,
        n_lengths,
    )
    name, start, end = literal_region(region, lengths, clip=True)
    current_result().set_details(
        {
            "region": region,
            "breadth": coverage,
            "refined_ns": start == 0
            and end == lengths[name]
            and n_lengths.get(contig_key(name), 0) > 0,
        }
    )
    if as_csv and not with_bins:  # with bins, their CSV is the one stream
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["Seq Name", "Breadth Coverage"])
        writer.writerows(coverage.items())
        human_output(stream.getvalue(), end="")
    elif not as_csv:
        human_output(
            f"Region: {region}\nSeq Name\tBreadth Coverage\n"
            + "".join(f"{name}\t{breadth}\n" for name, breadth in coverage.items())
        )
    if table_format:
        path = table_path(
            Path(outdir, Path(input_file).name + region_file_tag(region) + "_breadth"),
            table_format,
        )
        write_table(
            path,
            [CHROMOSOME_TABLE[0], CHROMOSOME_TABLE[-1]],
            [
                (name, float(value.lstrip("~").rstrip("% ").strip()))
                for name, value in coverage.items()
            ],
            table_format,
            metadata={
                **metadata,
                "breadth": "sampled estimate (qc coverage --quick)"
                if coverage_mode == "quick"
                else "exact (qc coverage)",
            },
        )
        current_result().add_output(path, "coverage_table")
    if with_bins:
        from wgsextract_cli.commands.qc.bins import run_depth_bins

        bins_path = run_depth_bins(
            input_file,
            resolved_ref,
            sequence_lengths(header),
            outdir,
            region,
            "tsv",
            metadata,
            reuse=True,
            n_lengths=n_lengths,
            display="csv" if as_csv else "table",
        )
        current_result().add_output(bins_path, "coverage_bins")
