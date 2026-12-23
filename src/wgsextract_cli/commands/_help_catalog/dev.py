"""Help entries for ``dev``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "dev fake-data": _h(
        "fake.cram, fake.bam, fake.vcf or fake_R1/_R2.fastq.gz, and the fake "
        "reference. Default scaled output has a repetitive reference: aligning "
        "its FASTQ reads can give MAPQ 0 and no variant calls. It is not suitable "
        "for validating an align-then-call round trip. For small round-trip "
        "tests, use tests.htslib_helpers.snp_sample (a unique 3 kb reference "
        "with exact SNP truth); extract FASTQ from its BAM before aligning. "
        "Keep caller filters unchanged.",
        "wgsextract dev fake-data --outdir out/fake --type bam,vcf --seed 1",
    ),
    "dev benchmark": _h(
        "runs/<timestamp>/ under --outdir (default out/benchmark): "
        "benchmark_report.md and benchmark_results.json (timings, tool versions) "
        "and per-step logs.",
        "wgsextract dev benchmark --profile smoke",
    ),
}
