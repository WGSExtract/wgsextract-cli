## Changed

- Moved diploid consensus FASTA comparison and Mendelian phasing into the
  `consensus` command group and retired the now-empty `raw` CLI group and
  `api.raw` module
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)). HTTP and
  MCP use the new operation names (`consensus/compare`, `consensus/phase`);
  Python operations live in `api.consensus` (`compare`, `phase`) with
  `ConsensusCompareParams` and `ConsensusPhaseParams`. Saved jobs, manifests,
  reports and step journals are migrated on disk on first use after upgrade
  (`MIGRATION_VERSION = 13`); update scripts that invoke the old names.

  | Old CLI command | New CLI command |
  | --- | --- |
  | `raw compare` | `consensus compare` |
  | `raw phase` | `consensus phase` |
