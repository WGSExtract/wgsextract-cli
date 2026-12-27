## New

- `qc segments` now also reads microarray raw data files. Two files are compared
  at the markers they share, without a SNP panel; a microarray file and a VCF
  are compared at the panel sites the microarray covers. The block size adapts
  to the shared marker density, and files with too few shared markers are
  refused instead of reported as unrelated. Any two inputs with no called SNP in
  common are refused too, VCFs included. Segments gain a linear cM estimate
  (`length_cm`), with `--min-cm` to filter by it
  ([#2161, shared segments](https://github.com/WGSExtract/wgsextract-cli/issues/2161)).
