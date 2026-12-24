## Fixes

- Native DeepVariant now stops if a full disk or a write error leaves
  incomplete read-phasing results. Previously, ONT calls could have incorrect
  phased genotype orientation or phase-set boundaries without an error;
  variant presence and unphased alleles were unchanged. This affects Linux
  `call small --caller deepvariant --model-type ONT_R104`, standalone native
  ONT or PacBio runs, and direct postprocessing with read phasing. Ordinary
  WGS runs without read phasing are not affected. Fixed in native 0.4.2
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).

  Affected native versions: Linux x86-64 0.3.0, 0.3.1 and 0.4.0;
  macOS Apple Silicon 0.3.1, 0.4.0 and 0.4.1.
