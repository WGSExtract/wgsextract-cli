## Added

- **Desktop UI & preflight parity for diploid consensus FASTA (`.dfna` / `.dfna.gz`)** (#2324):
  - **New UI:** Person pages now keep generated `.dfna` files as first-class inputs, recognize `.dfna` as a genome source for Ancestry, Lineage (Y/mtDNA), and Relatedness, expose dedicated quick tasks (*Inspect dFASTA*, *Compare dFASTA*, *Trio-phase dFASTA*, *Decode to gVCF*, plus *Polygenic scores* and *Pharmacogenomics*), and add `raw/info`, `raw/compare`, and `raw/phase` to the tools catalog and recipes.
  - **Classic UI:** Added **dFASTA (.dfna)** as an input source on *Generate DNA Test Files*, added **Diploid FASTA Inspection** (`raw info`) and **Compare dFASTA / Microarray** (`raw compare`) sections on the *RAW: Analyze & Report* page, and added **Trio/Duo Phase dFASTA** (`raw phase`) alongside **dFASTA to gVCF** (`raw from-fasta`) under Advanced on *RAW: Extract & Transform*.
  - **Server preflight:** Added bounded `.dfna` readiness checks (header readability, BGZF and `.fai`/`.gzi` index freshness warnings, cross-file build compatibility for `raw/compare` and `raw/phase`, relatedness pair counting, and reference-free readiness for direct `.dfna` workflows).
