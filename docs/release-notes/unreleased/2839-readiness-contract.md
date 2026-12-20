## Changed

- The file readiness response contract now rejects unrecognised envelope
  properties in development-time validation. Native readiness JSON is unchanged;
  repair hints still permit additional properties
  ([#2839, Go response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
