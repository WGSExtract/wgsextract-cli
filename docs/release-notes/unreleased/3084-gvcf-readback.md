## Fixes

- Native DeepVariant 0.4.2 now stops if it cannot read back the calls it
  wrote while creating a gVCF. It also checks for missing or damaged
  reference-block files and stops on unreadable call records. Previously, a run
  could report success with missing calls in both the VCF and gVCF
  ([#3084, missing calls](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).
- Native DeepVariant also stops on read errors while combining phased
  reads. Previously, it could use incomplete phasing information without
  reporting the error.
