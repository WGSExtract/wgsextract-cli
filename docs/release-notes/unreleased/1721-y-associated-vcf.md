## New

- `extract ydna-vcf --y-scope associated` calls haploid variants on both the
  primary Y chromosome and its GRCh38 scaffold when present. The result
  manifest lists the selected contigs. Primary Y remains the default
  ([#1721, Y-associated contig support](https://github.com/WGSExtract/wgsextract-cli/issues/1721)).
