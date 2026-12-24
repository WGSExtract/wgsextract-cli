## Fixes

- Native DeepVariant now stops if it cannot write or format a variant call.
  In affected gVCF runs, a full disk or a write error could leave calls
  missing from both the VCF and gVCF while reporting success. A formatting
  error could also silently omit calls in VCF-only runs. Fixed in native
  0.4.2 ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).

  Affected native versions: macOS Apple Silicon 0.1.0, 0.1.1, 0.3.1, 0.4.0
  and 0.4.1; Linux x86-64 0.2.0, 0.3.0, 0.3.1 and 0.4.0.
