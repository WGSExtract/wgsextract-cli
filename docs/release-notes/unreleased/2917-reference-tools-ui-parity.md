## New

- `tools install bonefish` and `tools remove bonefish` now manage the pinned
  `bonefish` 0.5.2 binary with SHA-256 verification on Linux and Apple Silicon.
- `data get bootstrap` pre-installs cytobands, gene maps, Ancestral Roots, and
  the combined Microarray Templates & Targets + AADR pack; Ancestral Roots and
  Microarray Templates & Targets remain removable with `data remove`.
- `tools list` reports approximate download sizes for all installable optional
  tools and marks bundled core tools as `Included`.

## Fixes

- Custom reference genome check-in (`ref index`) now automatically computes
  N-counts alongside `.fai`, `.gzi`, and `.dict` creation.
