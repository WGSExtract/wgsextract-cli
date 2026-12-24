## Changed

- With less than 12 GiB available, `data get vep` now budgets 8 GiB and
  builds the human GRCh38 vep-rs cache in stages when the cache includes
  known variants. That full cache built under an 8 GiB limit and kept all
  known variants. Windows checks both free RAM and commit headroom. With at
  least 12 GiB available, or with `--no-variations`, the builder uses one
  pass and budgets 12 GiB.
