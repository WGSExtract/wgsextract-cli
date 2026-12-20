## Changed

- The file inventory response contract now rejects unrecognised properties in
  development-time validation. Shipped producers emit only documented fields;
  native file inventory JSON and desktop readers are unchanged
  ([#2839, Go response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
