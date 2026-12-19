# Read evidence at selected sites

`vcf site-evidence` checks local indexed BAM or CRAM reads at selected sites.
It does not call genotypes. It runs offline and uses only the supplied FASTA
or a unique matching indexed FASTA in the configured local reference library.

```sh
wgsextract vcf site-evidence --sites sites.tsv --alignment sample.cram \
  --alignment-reference reference.fa
```

`--sites` accepts a single-base BED (zero-based, half-open), a VCF (plain or
gzip-compressed), or a tab-separated list with `chrom`, `pos`, optional `ref`
and optional `alt` columns. TSV positions are one-based; the header is optional.
ALT can list comma-separated SNP alleles. Input order and repeated sites are
preserved. Contig names must match the alignment and FASTA exactly. REF, when
supplied, must match the FASTA. The alignment must have an index and one sample
identified by named read groups with SM tags. `--sample` checks that sample;
it does not select one sample from a mixed alignment.

The output is `site_evidence.tsv`, plus the standard result manifest containing
input paths, sample, reference build when known, tool versions and evidence
policy. Without `--outdir` or a configured output directory, results go into
`WGSEv6/` beside the alignment (or beside the gVCF in gVCF mode).

## Counts and states

The first version assesses autosomal diploid SNP sites only. Other alleles,
sex chromosomes, missing contigs and out-of-range positions get explicit
`not_assessed` rows with a reason and null counts. This command assumes diploidy
on autosomes; it does not detect copy-number changes.

Usable depth is the sum of A/C/G/T observations after mapping quality and base
quality filters (both at least 20). Counts are reported by base and strand,
with REF counts, requested ALT counts, all non-REF fraction, and requested ALT
fraction. Fractions use usable depth; fractions at zero depth and counts that
are unavailable are null, not zero. Without a requested ALT, ALT fields are null.

- `reference_supported`: at least 10 usable observations, REF on both strands,
  zero usable non-REF observations, no indel, deletion, reference skip or
  ambiguous-base evidence, and no depth saturation. `callable` is true only
  for this conservative reference-evidence state, not a genotype call.
- `non_reference_reads`: at least one usable non-REF observation, including
  off-target ALT bases. Even a singleton is retained; this is not a genotype.
- `not_assessed`: insufficient or ambiguous evidence, unsupported site, or
  raw depth at least 10,000. See `reason` for the distinction.

BAQ is disabled explicitly; no mapping-quality adjustment is applied.
Samtools overlapping-mate correction counts overlapping paired reads once;
effective base qualities after that correction are filtered. Unmapped,
secondary, supplementary, duplicate, QC-failed and orphan reads are excluded,
as are reads with unavailable mapping or base qualities. Indel evidence vetoes
reference support; indels are not genotyped. These filters cannot remove
reference bias or establish clinical confidence.

Alternatively, `--gvcf sample.g.vcf.gz` uses existing caller reference evidence
instead of reads. The gVCF must be indexed and single-sample (or selected with
`--sample`). Read counts and fractions remain null; `reason` records the gVCF
evidence state. This mode does not reconstruct missing read counts or validate
a supplied REF. VCF sites with declared contig lengths are checked against the
evidence source; BED/TSV sites have no build metadata, so verify their build
before running.

## Research panels

```sh
wgsextract health panel audit --panel panel.toml --vcf-input variants.vcf.gz \
  --alignment sample.bam --alignment-reference reference.fa --research-panel
```

Explicit `--alignment` and `--gvcf` are mutually exclusive. An alignment disables
companion gVCF discovery. Only watched `[[sites]]` and `[[haplotypes]]` receive
`read_evidence` in the panel JSON. Panel chromosome names are matched to the
alignment with or without the `chr` prefix. An input gVCF keeps its own
reference evidence for exon callability and calibration. Existing VCF genotype fields, including
filtered, no-call and overlapping records, are unchanged. Where the callset
has no record, ALT observations are labelled `uncalled_variant_reads`.
Reference-supported reads do not become `0/0`, resolve a diplotype or invent
phase. Exon callability and calibration still require their existing evidence;
a sparse read scan cannot answer them.

These rules have synthetic small-file tests. Whole-genome performance and
agreement with GIAB benchmark truth have not yet been measured.
