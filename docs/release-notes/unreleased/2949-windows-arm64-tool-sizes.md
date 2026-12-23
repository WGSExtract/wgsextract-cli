## Fixes

- On native Windows ARM64, `tools list` reads download sizes from the ARM64 lock entries instead of showing Windows x64 sizes. When no ARM64 environment is locked, it leaves the size unknown. This does not enable Windows ARM64 installation ([#2949, tool download sizes](https://github.com/WGSExtract/wgsextract-cli/issues/2949)).
