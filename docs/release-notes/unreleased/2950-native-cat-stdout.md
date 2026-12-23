## Fixes

- The Windows ARM64 samtools candidate recipe keeps standard output open when
  merging BAM files into a pipeline, and reports an error if the next program
  in the pipeline stops reading. Updated binaries still require qualification.
