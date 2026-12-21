## Added

- Added a 2-row reference-aligned cFASTA track (`.cfa`, `.cfa.gz`, `.bfa`, `.bfa.gz`)
  with purple insertion markers and click popups to the built-in IGV Genome Viewer,
  plus active My Genomes library entry preselection in Classic UI
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Added **Allowed Folders** management to Classic UI Settings, direct folder selection
  with automatic root allowance, and an **Allow access only** option in both UIs
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Added **Repair Delly VCF** and optional merged VCF filename to Classic UI
  **VCF Management**, and added gVCF support to the **yFull** pane
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).

## Changed

- Consolidated Classic UI file comparison into a single **Compare two files** section
  accepting RAW and/or cFASTA files
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Reordered Variant Calling columns to `SNP`, `InDel`, `CNV`, `SV` with column heading
  tooltips in both UIs, moved **Merge VCFs** before Repair, and placed Repair actions
  on an Advanced-only second row
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).

## Fixed

- Restricted IGV vertical auto-expansion to BAM/CRAM alignment tracks, preserved
  Classic UI session jobs and tabs across UI switches, fixed Generate cFASTA default
  dropdown hydration, and moved the Library Entry Close button onto the Files header
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
