## New

- `lineage mt --closest [N]` lists the N (default 10) published mitogenomes in
  mitoLEAF Table S4 closest to the sample, keeping every tie at the Nth
  distance. It needs `--contamination` on a BAM or CRAM, compares only
  callable positions outside the Marshall 2020 mask, and writes
  `closest_mitogenomes.tsv` plus a list of skipped table records.
  `tools needs` now reports the missing mitoLEAF table when `--closest` needs it
  ([#2167, closest published mitogenomes](https://github.com/WGSExtract/wgsextract-cli/issues/2167)).
