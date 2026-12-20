## Changed

- Long-read `reads align` and `reads realign` disk estimates for BAM output
  now budget the final alignment's index at 1/500 of the output instead of
  1/100, closer to the measured index size. The allowance never falls below
  what a BAI's linear index needs to span the reference, and CRAM output keeps
  the 1/100 allowance
  ([#2870, long-read disk estimates](https://github.com/WGSExtract/wgsextract-cli/issues/2870)).
