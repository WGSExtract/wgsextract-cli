## Changed

- `reads align` and `reads realign` of Ultima reads to CRAM no longer write a
  full-size BAM between GATK's duplicate marking and the CRAM on macOS and Linux.
  A test slice needed 29% less disk space at its peak and took 32% less time.
  `rgatk` and Windows keep the temporary BAM
  ([#1125, full-size temporary files](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).

## Fixes

- A failed or cancelled alignment of Ultima reads no longer leaves a new or
  partial duplicate metrics file beside the previous alignment
  ([#1125, full-size temporary files](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
