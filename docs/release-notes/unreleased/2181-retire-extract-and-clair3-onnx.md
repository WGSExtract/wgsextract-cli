## Changed

- Moved the remaining `extract` commands into `reads` and `report`, moved
  `vcf clair3-onnx` into `call`, and retired the empty `extract` CLI group and
  `api.extract` module
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  HTTP and MCP use the new operation names (`reads/region`,
  `report/hirisplex-s`) without legacy aliases; Python operations live in
  `api.reads.region`, `api.report.hirisplex_s`, and `api.call.clair3_onnx`
  (`api.CallClair3OnnxParams`). Saved jobs, manifests, and step journals are
  migrated on disk on first use after upgrade (`MIGRATION_VERSION = 13`);
  update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `extract region` | `reads region` |
  | `extract hirisplex-s` | `report hirisplex-s` |
  | `vcf clair3-onnx` | `call clair3-onnx` |
