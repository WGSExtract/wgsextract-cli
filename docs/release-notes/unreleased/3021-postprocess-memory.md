## Fixes

- Native DeepVariant 0.4.2 uses less memory when producing gVCF output.
  WGS runs with 0.4.2 or newer now get a smaller preflight memory estimate;
  ONT runs and older or unknown native versions keep the previous estimate.
  Earlier versions kept all parsed variant calls in memory during this step.
  The chr20 comparison produced byte-identical VCF and gVCF files. Whole-genome
  testing covered the updated postprocessing step, not a complete 0.4.2
  package; other stages can still require more memory
  ([#3021, Linux ARM64 qualification](https://github.com/WGSExtract/wgsextract-cli/issues/3021)).
