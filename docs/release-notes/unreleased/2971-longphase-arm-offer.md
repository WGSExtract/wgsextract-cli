## Fixes

- On Linux ARM64, `tools list` and `tools install` no longer offer LongPhase
  while the packaged build is the one that never finishes reading its options
  (2.1.1, build `h02b7777_0`). They say why and name `--phaser whatshap`
  instead. A working LongPhase you installed yourself is still used. LongPhase
  is offered again once a repaired build is packaged; if a broken copy on PATH
  would still run instead of it, `tools install` names that copy and how to fix
  it. See
  [#2971, LongPhase ARM64 option parsing](https://github.com/WGSExtract/wgsextract-cli/issues/2971).
