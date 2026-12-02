## New

- `info --input` now describes any sample file: a BAM/CRAM as before, and a
  FASTQ, VCF or microarray raw-data file through that kind's own command
  (`fastq info`, `vcf info`, `info chip`), whose manifest and output it
  writes. A FASTA, or an option only a BAM/CRAM takes (`--format`, `--csv`,
  `--no-cache`, and `--detailed` except for a raw-data file), is a usage error
  naming the right command
  ([#1937, file-type sidebar and info for any sample file](https://github.com/WGSExtract/wgsextract-cli/pull/1937)).
- `fastq info` describes a sample's FASTQs, found from any one of them: each
  file's compression, mate, lane, run and read count, and the sample's layout,
  reads, bases, read length, base quality and platform.
- `raw to-fasta` also takes a BAM/CRAM: it calls the sample's gVCF
  (`bcftools.g.vcf.gz`, kept as an output) and converts it to a diploid
  consensus FASTA (`.dfna.gz`) in one run.
