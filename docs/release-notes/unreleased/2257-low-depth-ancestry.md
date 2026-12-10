## Fixes

- `ancestry admixture` no longer shifts its shares by several points on
  low-coverage BAM/CRAM files, such as 2x genomes. It now fits each sample's
  read error rate instead of assuming 1%. With `--paint`, a BAM/CRAM below 15x
  is read directly rather than through unreliable diploid calls. The manifest
  adds `ancestry_panel_depth` and `ancestry_read_error`, and confidence is at
  most medium below 1x. Rerun low-coverage files to update their shares; the
  sample workspace needs a rerun for any file's ancestry to show again
  ([#2257, shifts at lower coverage](https://github.com/WGSExtract/wgsextract-cli/issues/2257)).
