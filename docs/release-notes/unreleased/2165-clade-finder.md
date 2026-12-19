## New

- `lineage y --engine clade-finder` adds independent Clade Finder-style
  scoring on the same tree and SNP evidence as native Yleaf. Its JSON report
  keeps tied candidates, branch counts, conflicts and child evidence.
  Personal reports link the primary tree's terminal SNPs and label tied
  candidates without selecting a winner. The
  default Yleaf engine is unchanged; this is not a parity claim with YSEQ's
  tool ([#2165, Clade Finder engine](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
