## New

- `vcf site-evidence` reports per-site SNP read counts and conservative reference
  support from local indexed BAM/CRAM files, or existing gVCF reference evidence.
  `health panel audit --alignment` adds read evidence for watched sites and
  haplotypes without inferring genotypes or diplotypes.

- Site evidence selects the requested gVCF sample, checks VCF site dictionaries,
  and includes alignment index and FASTA sidecars in server path checks.
  Panel alignment evidence also supports numeric chromosome names and retains
  reference evidence from an input gVCF.
