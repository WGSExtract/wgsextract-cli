## Changed

- Consolidated file inspection commands into the polymorphic `inspect` command
  and moved alignment reference identification to `inspect build`
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  `inspect` auto-detects BAM/CRAM, FASTQ, VCF/gVCF/BCF, and diploid consensus
  FASTA (`.dfna`) inputs and preserves format-specific flags while rejecting
  inapplicable explicit options. HTTP and MCP use the new names (`inspect`,
  `inspect/build`); Python operations live in `api.inspect` (`inspect`,
  `build`). Saved jobs, manifests and step journals are migrated on disk on
  first use after upgrade; update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `info` | `inspect` |
  | `vcf info` | `inspect` |
  | `fastq info` | `inspect` |
  | `raw info` | `inspect` |
  | `bam identify` | `inspect build` |
