## Fixes

- On Linux ARM64, WGS Extract reports the installed LongPhase 2.1.1 `h02b7777_0` package as unavailable instead of starting its non-terminating option parser. Other platforms and package builds are unchanged; phaser selection is not changed. See [#2971, LongPhase ARM64 option parsing](https://github.com/WGSExtract/wgsextract-cli/issues/2971).
