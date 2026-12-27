## Fixes

- Native DeepVariant now stops immediately if it cannot read an alignment,
  reference or population variant file, and reports the file and region.
  Previously, some damaged CRAM inputs could produce a successful run with
  missing calls. WGS Extract already rejects inputs with a missing end marker,
  but that check does not detect damage inside the file. Tested damaged BAM
  inputs already failed at close; they now fail at the read error instead.
  Fixed in native 0.4.2
  ([#3088, native input read errors](https://github.com/WGSExtract/wgsextract-cli/issues/3088)).

  Affected native versions: macOS Apple Silicon 0.1.0, 0.1.1, 0.3.1, 0.4.0
  and 0.4.1; Linux x86-64 0.2.0, 0.3.0, 0.3.1 and 0.4.0.
