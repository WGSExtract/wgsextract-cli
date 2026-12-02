## Added

- **BAM / CRAM: Extract & Transform > Variant Calling** shows a matrix of variant types
  (SNP, InDel, SV, CNV) against callers, with a run button per caller. Callers
  that are not installed or cannot run on this platform are greyed out, with a
  tooltip saying why. Clair3 (long reads), Delly, Sniffles and pbsv have their
  own rows
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- **VCF / gVCF: Extract & Transform > VCF Management** has a **Merge VCFs** button
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- The microarray generator has **Select all**, **Deselect all** and
  **Recommended** buttons and footnotes marking targets that are not Build 37
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).

## Changed

- Variant Calling has a single **Skip the GPU memory check** option. The
  microarray generator names **Nucleus Genomics** and shows **Allow missing**
  above its buttons. The RAW: Extract & Transform merge and diploid FASTA sections are
  collapsible, and **Report a problem** says a free GitHub login is needed
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
