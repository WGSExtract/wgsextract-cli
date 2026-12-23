## Fixes

- `tools list` and `tools install` no longer offer Pixi environments for a
  different operating system. On Apple silicon, DeepVariant keeps its native
  installation instructions instead of offering the Linux-only environment.
  On Windows, `tools list` now reports uninstalled `delly` and `vep` as
  unavailable rather than missing and explains why.
