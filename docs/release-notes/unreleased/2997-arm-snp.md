## Changed

- On ARM64, `call small` groups reference-only positions when calling SNPs
  in one stream for one sample with the standard bcftools profile and BAQ
  off. On an Apple silicon Mac this saved about 9–11% of the time at 3×
  depth on chromosome 20. At 30× the difference was smaller and varied
  between runs. Variant records matched exactly. Two VCF header lines
  reflect the new bcftools commands.
