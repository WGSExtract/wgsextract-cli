## Fixes

- `reads bin-quality` preserves float auxiliary tags byte for byte in BAM and
  CRAM using optional pysam on macOS/Linux. Installations without pysam still
  refuse these inputs rather than round their tags. Inputs without float tags
  retain the faster SAM-text rewrite.
