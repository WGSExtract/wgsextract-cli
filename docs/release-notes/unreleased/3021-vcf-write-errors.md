## Fixes

- Native DeepVariant 0.1.0 through 0.4.1 could skip a VCF record and report
  success when conversion or formatting failed before file I/O. Native 0.4.2
  stops on that first error and checks the final VCF/BGZF close before
  reporting completion. In VCF-only runs, disk write failures already made the old binary
  abort on close, even if later writes succeeded. gVCF runs also used an
  unchecked temporary variant file: 0.4.2 checks its writes and close as well
  as the already-checked final VCF/gVCF merge
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).

  Affected tagged builds: macOS Apple Silicon 0.1.0, 0.1.1, 0.3.1, 0.4.0
  and 0.4.1; Linux x86-64 0.2.0, 0.3.0, 0.3.1 and 0.4.0. This list is
  verified from tagged source, not tests of each published binary.
