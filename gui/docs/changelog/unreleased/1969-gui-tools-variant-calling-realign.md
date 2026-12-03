## Added

- Added Advanced-only `Select All` and `Deselect All` buttons next to `Merged`
  in the Variant Calling caller matrix
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Added `WGSExtract-cli` as the first mandatory entry on the Tools page and
  noted that mandatory and pre-installed tool updates are handled in
  `Settings: Setup`
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).

## Changed

- Marked all three Diploid Consensus FASTA sections as Advanced-only and
  removed redundant per-page Reference Data Library pickers from BAM and VCF
  Inputs sections
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Renamed `wgse-deepvariant` to `deepvariant-WGSE` and `run_deepvariant` to
  `deepvariant` on the Tools page, treated host-installed non-removable tools
  such as native `java` and `multiqc` as pre-installed, and sorted optional
  tools strictly alphabetically without splitting by status
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Renamed caller-specific Variant Calling option labels across all locales and
  reordered `Clair3: model (optional)` and `DeepVariant: model` below
  `CNV baseline ploidy`
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Moved the Realign / Unalign action buttons onto a single row with the disk
  space estimate directly above them and grouped Advanced options into an
  `Additional Refinements` subsection below
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).

## Fixed

- Disabled `GATK` and `DeepVariant` action buttons when not installed and
  disabled Variant Calling buttons when none of their row checkboxes are
  selected
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
