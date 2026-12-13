## Changed

- Reference bootstrap v1.0.3 now ships the four T2T CHM13 liftOver chains gzip-compressed (`.chain.gz`), matching the Ensembl chains and saving ~19 MB on disk.
- All AADR v66.p1 SNP panels (HO, 1240K, and 2M) are now installed together as a single optional reference-library package via `wgsextract ref aadr --install` (~38 MB download), removing the bundled 14 MB `v66.p1.tsv.gz` table from the CLI package.
