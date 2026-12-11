## Fixes

- The job server now asks before opening online-only reference FASTAs and
  indexes selected for dFASTA jobs. It also discloses indexes for format-tagged
  dFASTA inputs with names such as `consensus.vcf`
  ([#2551](https://github.com/WGSExtract/wgsextract-cli/issues/2551),
  [#2562](https://github.com/WGSExtract/wgsextract-cli/issues/2562)).
- CLI `ancestry relate` and `lookup` also require approval if a dFASTA reference
  becomes online-only after the command has checked its inputs.
