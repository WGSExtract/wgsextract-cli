## Fixes

- Resuming a gnomAD SV installation now rebuilds damaged parts. The yBrowse
  installer records the snapshot it read even if the original file changes.
- Mitochondrial matching uses read counts when allele fractions are out of
  range. Reports leave partial mutserve genotypes unassessed and exclude
  them from call counts.
- `ancestry roh` detects conflicting reference builds in population
  frequencies and imprinted regions. `report diff` checks repeated build
  declarations and reports gene status changes even without findings.
- Variant calling applies female ploidy regardless of the order of rules in a
  custom table. When only female samples have specific rules, male samples
  use the table's wildcard default.
- Workflow cleanup treats brackets in sample names literally. Tabix errors
  omit private URL parameters.
- Discovery findings use the carried allele's ClinVar annotations. `vcf export`
  uses other available scores when the first score is not finite.
- Exome detection compares depth and enrichment before rounding the displayed
  depth ([#3143, CLI fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3143)).
