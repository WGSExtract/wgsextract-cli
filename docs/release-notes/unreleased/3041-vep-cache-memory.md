## Changed

- With less than 12 GiB available, `data get vep` now budgets 8 GiB and
  builds the human GRCh38 vep-rs cache in stages. The full cache built
  under an 8 GiB limit and kept all known variants. Larger machines still
  use one pass when at least 12 GiB is available.
