# Native DeepVariant patch application fixture

`deepvariant-port-patch-inputs.tar.gz` contains 30 complete, unmodified files
from IPNP-BIPN/deepvariant commit `0b7b9c57ad84c55918fc0429dacf16f943808c0b`:
the original files touched by the common and Windows patch series, plus the
upstream BSD-3-Clause `LICENSE`. Files introduced by patches are not included.
There are no models, reads, generated results or executable binaries.

Source archive:
`https://github.com/IPNP-BIPN/deepvariant/archive/0b7b9c57ad84c55918fc0429dacf16f943808c0b.tar.gz`

Source SHA256:
`a66c61c564752faf58fba086d0ff971124d4c6cfa66555b0ef0746003e341d9b`

The offline test applies **every** common patch in filename order, then every
Windows patch with `--fuzz=0`, as the standalone Windows build does. This caught
Windows patch 0003 relying on a function deleted by common patch 0026 (#3166).
The fixture preserves full original files, not synthesized hunk contexts.

To regenerate after changing the upstream pin or adding patches to other
existing files, verify the full archive against the CMake pin, then select its
regular-file members named by `--- a/` headers in either patch directory,
plus `LICENSE`. Strip the archive's top-level directory. Store members sorted,
with mode 0644, uid/gid and mtime zero; gzip with mtime zero and no filename.
Do not include generated files from an already-patched tree. Re-run
`pytest tests/test_deepvariant_patch_series.py` against both the old and new
patch series when diagnosing a patch-order regression.
