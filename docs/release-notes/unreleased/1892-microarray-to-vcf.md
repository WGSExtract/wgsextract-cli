## New

- `microarray to-vcf` exports reference-checked SNP calls from plain, gzip or ZIP
  microarray files to a sorted BGZF VCF with CSI and a site-audit TSV, offline.
  It keeps the declared or coordinate-verified build by default, supports opt-in
  local-chain liftover, masks unresolved strand/palindromes, no-calls, I/D codes
  and duplicate conflicts, and records microarray provenance. SNP-only template
  checks count discordant coordinates, mask isolated conflicts and suspect
  chromosomes, and refuse broad build disagreements rather than rejecting a
  sample for one indel-coordinate difference. Absent array sites
  are never filled as reference calls ([#1892, microarray VCF export](https://github.com/WGSExtract/wgsextract-cli/issues/1892)).
