"""Help entries for ``dev``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "dev fake-data": _h(
        "fake.cram, fake.bam, fake.vcf or fake_R1/_R2.fastq.gz, and the fake "
        "reference.",
        "wgsextract dev fake-data --outdir out/fake --type bam,vcf --seed 1",
    ),
    "dev benchmark": _h(
        "runs/<timestamp>/ under --outdir (default out/benchmark): "
        "benchmark_report.md and benchmark_results.json (timings, tool versions) "
        "and per-step logs.",
        "wgsextract dev benchmark --profile smoke",
    ),
}
