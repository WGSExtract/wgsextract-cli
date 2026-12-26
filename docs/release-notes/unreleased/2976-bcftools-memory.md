## Changed

- `call small`, its gVCF and `microarray make` now run fewer contigs at once
  when the available RAM can't hold one per thread. The calls are the same. The
  RAM estimate for bcftools follows the size of each contig, so an 8-thread run
  on hs38 is budgeted at 3.7 GiB instead of 8.25 GiB
  ([#2976, running well on a 16 GB computer](https://github.com/WGSExtract/wgsextract-cli/issues/2976)).
