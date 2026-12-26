## Fixes

- Native DeepVariant now stops on write errors during variant calling.
  Previously, a full disk could leave files incomplete while the run still
  reported success. Variant calls could be missing from the VCF and gVCF,
  and reference blocks from the gVCF. Fixed in native 0.4.2
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).

  Affected native versions: macOS Apple Silicon 0.1.0, 0.1.1, 0.3.1, 0.4.0
  and 0.4.1; Linux x86-64 0.2.0, 0.3.0, 0.3.1 and 0.4.0.

- Standalone native trio runs now stop if intermediate results are missing,
  unreadable or cannot be written completely. WGS Extract's single-sample
  commands are not affected by this trio-specific fix.
