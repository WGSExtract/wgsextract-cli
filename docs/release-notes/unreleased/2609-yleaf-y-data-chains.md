## Changed

- `lineage y` data no longer contains UCSC liftOver chains
  ([#2609](https://github.com/WGSExtract/wgsextract-cli/issues/2609)):
  - The Yleaf data packs are repacked as `yleaf-data-v4.1.6-2` without
    upstream Yleaf's liftOver chains, which native Yleaf never read. The
    tables are unchanged, so an installed library doesn't download them again.
    Chains an older pack installed are left in place and ignored.
  - The YFull YTree 14.06.0 hg19 and T2T marker positions (release
    `yleaf-yfull-v14.06.0-2`) and the FTDNA/ISOGG polarity corrections
    (`yleaf-polarity-v3`) are rebuilt on reference bootstrap v1's chains:
    Ensembl's GRCh38-to-GRCh37 and the T2T consortium's GRCh38-to-CHM13 v2.0.
    hg38 positions are unchanged. On hg19, 425,068 of 425,122 YFull markers
    are unchanged and 50 fewer lift. On T2T, 97.5% of markers are unchanged,
    1,134 more lift, and markers whose T2T base matches neither allele fall
    from 678 to 127. Haplogroup calls on five real male genomes (three T2T, two
    hg19; YFull, FTDNA and ISOGG trees) are unchanged.
  - The T2T Poz region BED (`extract ydna-bam --poz`) is lifted with the T2T
    consortium's chain: 11.47 Mb instead of 11.60 Mb, 98% of it shared.
