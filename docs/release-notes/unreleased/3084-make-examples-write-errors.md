## Fixes

- Native DeepVariant 0.4.2 checks big-model examples, small-model calls and
  gVCF reference shard writes/closes in make_examples, and the final
  call_variants CVO flush/close. Previously an ignored error could leave an
  empty shard or one cut at a record boundary and still report success,
  losing calls downstream. A cut inside a record is not generally silent:
  the native examples/CVO reader rejects partial records
  ([#3084, native output errors](https://github.com/WGSExtract/wgsextract-cli/issues/3084)).

  Affected tagged builds: macOS Apple Silicon 0.1.0, 0.1.1, 0.3.1, 0.4.0
  and 0.4.1; Linux x86-64 0.2.0, 0.3.0, 0.3.1 and 0.4.0. This list is
  verified from tagged source, not tests of each published binary.

- Standalone native trio runs now reject missing or unreadable CVO inputs,
  failed merge writes and close errors. WGS Extract's single-sample commands
  do not use this merger.
