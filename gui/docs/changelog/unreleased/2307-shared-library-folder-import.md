## Added

- New UI Library (`Add files` → **Scan a folder**) and Classic My Genomes now
  support folder-level scanning with **Folder layout** (`auto`,
  `single-tester`, `subfolders-per-tester`, `multi-tester`) and
  **Original vs. generated** (`auto`, `top-lab-subfolders-generated`, `mixed`)
  qualifiers, plus pre-import review to rename/merge people, flip file origins,
  and move files between proposed entries
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- New UI person pages now display `Lab original` and `Generated` badges, a
  **Hide generated files** toggle, and per-file menu actions to toggle origin
  or move a file to another person
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).

## Changed

- New UI Library and Classic My Genomes now share the same catalog database so
  switching views preserves entries and edits
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Generated outputs are no longer flagged for fixes, missing reference genomes
  appear only as non-blocking warnings without fix offers, stale indexes on
  original files offer quick index refresh, and uncompressed original FASTQs
  are flagged
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Updated New UI terminology across all locales from `kit` / `DNA-test` to
  `microarray` / `genotyping result` and from `Proportions` / `Estimate
  proportions` to `Ancestral Roots (an Admixture calculator)` / `Estimate
  Mixture` ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
