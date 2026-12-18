## Changed

- Chunked alignment now stores intermediate groups as lightly compressed BAM
  files, even when the final output is CRAM. The disk estimate includes the
  space for those files. **Interrupted chunked alignments from earlier versions
  restart from the beginning** after this update.
- `reads sort` uses multiple threads to decode reads. When sorting with
  samtools, WGS Extract writes the index alongside the output.
- Annotation steps can reuse a normalized query when the file and matching
  reference have not changed. WGS Extract also caches version checks for
  unchanged tools between runs.

## Fixes

- If reference indexing stops after a download, WGS Extract can resume
  without downloading the file again when it verifies the existing copy
  ([#2783, reference downloads and processing](https://github.com/WGSExtract/wgsextract-cli/issues/2783)).
