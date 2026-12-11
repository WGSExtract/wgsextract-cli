## Added

- Genome Viewer Snapshot button on the locus bar to export the full IGV panel
  as a PNG image ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Diploid FASTA (`.dfna.gz`) input option on the Ancestral Roots and yFull
  pages, plus an Advanced-mode checkbox on Generate dFASTA to explicitly fill
  uncalled positions with the reference base
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).

## Changed

- Genome Viewer now expands to fill the available window space and resizes with
  the window, condenses missing-resource notices to first-sentence summaries
  with tooltips, and moves the trailing capabilities note to a title tooltip
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Genome Viewer VCF tracks now color variant site bands and sample genotype
  rows using IGV's A/C/G/T/N nucleotide palette (splitting heterozygous SNVs
  top/bottom by allele)
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Variant Calling matrix now hides redundant unavailable status text beneath
  each caller button while keeping the full reason in tooltips
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).

## Fixed

- Fixed mouse clicks on GATK and other fixed-type Variant Calling checkboxes
  being blocked by label tooltip click handling
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
