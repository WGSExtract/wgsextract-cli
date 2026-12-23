## Changed

- On ARM64, `call small` runs faster when it calls SNPs in a single
  stream for one sample with the standard bcftools settings and BAQ off.
  The variant records are unchanged.
