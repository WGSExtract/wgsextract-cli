## Fixes

- Native DeepVariant now rejects failed or incomplete phase-switch TSV files.
  Previously lost switch rows could change phased genotype orientation or
  phase-set boundaries, without removing variants. This affects Linux
  `call small --caller deepvariant --model-type ONT_R104`, standalone native
  ONT/ONT_R104 or PACBIO runs, and direct postprocessing with read phasing.
  It does not affect ordinary WGS runs without read phasing. The affected
  tagged sources are Linux x86-64 0.3.0, 0.3.1 and 0.4.0, and standalone
  Apple Silicon macOS 0.3.1, 0.4.0 and 0.4.1; fixed in native 0.4.2
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).
