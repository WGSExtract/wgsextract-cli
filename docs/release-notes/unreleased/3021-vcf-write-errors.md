## Fixes

- Native DeepVariant 0.1.0 through 0.4.1 could skip a VCF record and report
  success when conversion or formatting failed before file I/O. Native 0.4.2
  stops on that first error and checks the final VCF/BGZF close before
  reporting completion. Disk write failures already made the old binary
  abort on close, even if later writes succeeded. The gVCF merge already
  checked record writes and final closes
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).
