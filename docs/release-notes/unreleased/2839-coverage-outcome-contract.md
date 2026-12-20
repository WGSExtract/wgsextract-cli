## Changed

- Coverage result replies now use generated native response models. The coverage
  lookup rejects incomplete or wrongly typed outcome and band objects, and extra
  fields in those objects, under the approved contract audit. Optional fields,
  explicit false values and open nested summary metadata remain supported;
  coverage calculations and native library scanning are unchanged
  ([#2839, native response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
