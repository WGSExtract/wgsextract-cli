## Changed

- Consolidated microarray generation and chip identification under the
  `microarray` command group and retired the now-empty `info` CLI group and
  `api.info` module
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  `microarray make` generates consumer microarray and AADR exports alongside
  `microarray compare`, `microarray merge`, and `microarray liftover`, while
  `microarray identify` replaces `info chip` for vendor/revision detection,
  `--detailed` raw-data summaries, and `--list`. HTTP and MCP use the new
  names (`microarray/make`, `microarray/identify`); Python operations live in
  `api.microarray` (`make` with `MicroarrayMakeParams`, `identify` with
  `MicroarrayIdentifyParams`). Saved jobs, manifests and step journals are
  migrated on disk on first use after upgrade; update scripts that invoke the
  old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `microarray` | `microarray make` |
  | `info chip` | `microarray identify` |
