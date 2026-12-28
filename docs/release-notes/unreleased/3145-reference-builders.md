## Fixes

- `health panel bed` now targets the whole mitochondrial chromosome on T2T
  unless the reference confirms rCRS coordinates. The original CHM13 sequence
  starts at a different position despite having the same length.
- On macOS and Linux, uninstalling now keeps a detached Pixi project if any
  environment in it lacks the record that identifies its installation.
