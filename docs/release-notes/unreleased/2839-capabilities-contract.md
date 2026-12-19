## Changed

- The native server now rejects capabilities responses with unrecognised extra
  fields, missing required fields or incorrect field types. No shipped producer
  emits extra fields; the four capabilities fields still support `null` when
  information is unavailable ([#2839, Go response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
