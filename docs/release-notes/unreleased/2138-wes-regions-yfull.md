## New

- `extract bam-subset --wes` keeps only the reads in the reference library's
  exome (WES) regions, as WGS Extract v4 did: the TruSeq Exome v1.2 BED for
  GRCh37/hg19 or the xGen Exome BED for GRCh38, matched to the alignment's
  chromosome names. With `--fraction` too, it keeps that share of them.
  `--fraction` is no longer required on its own.
- `info calculate-coverage --wes` reports the depth over each exome region
  (mean, median, the share at 10x, 20x and 30x, and the enrichment on versus
  off target), restoring v4's detailed WES coverage.
- `info` tells an exome alignment from low-coverage whole-genome sequencing:
  below 10x genome-wide it measures the depth over the exome regions and,
  when that is 10x or more and five times the genome's, reports the file as
  WES with its exome depth (`sequencing_type`, `ard_wes`) instead of warning
  of low coverage. My Genomes shows such a file's exome depth, as `120x WES`.
- `extract y-mt-extract --t2t` writes the chrY and mtDNA reads on T2T CHM13
  v2.0, as yFull asks for, from any BAM or CRAM: an alignment to another
  build has its Y, Y-associated and mtDNA reads realigned to the library's
  T2T CHM13 v2.0 first.
