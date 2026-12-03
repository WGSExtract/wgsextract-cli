## Fixes

- Personal reports keep folder-wide overrides when the workspace's genomic
  files identify one person, and include results from CRAMs whose headers
  match the selected sample. If a folder has alignments for several people
  and no VCF to select from, use `report --input` to choose one.
  PharmCAT uses contamination measured on the matching `--alignment` when
  labelling calls from a joint VCF
  ([#1967, verified report evidence](https://github.com/WGSExtract/wgsextract-cli/issues/1967)).
