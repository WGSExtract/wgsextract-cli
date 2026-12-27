# LongPhase 2.1.1 for Linux

The recipe keeps `getopt_long` return values as `int` in `phase`, `haplotag`
and `modcall`. On Linux ARM64, plain `char` is unsigned and turns the
end-of-options return value (`-1`) into `255`, so those commands loop.
`compare` already uses `int`.

On a Linux host of the target architecture, build and test with:

```sh
pixi exec --spec rattler-build==0.77.0 -- rattler-build build \
  --recipe-dir packaging/longphase -m packaging/longphase/variants.yaml \
  -c conda-forge -c bioconda \
  --output-dir out/conda
```

The package test runs the executable in the test environment, not another
LongPhase on `PATH`. It checks `--help` and makes each affected command reach
input validation. The `phase` check uses the flags WGS Extract passes for ONT
reads, with missing input files. Each invocation has a timeout.

To check a specific installed build on Linux, pass its executable:

```sh
bash packaging/longphase/test_options.sh /path/to/bin/longphase
```

The recipe builds a candidate only. Until a repaired package is published and
the phasing lock is updated, the CLI still refuses the known broken Linux ARM64
build.

Increment the recipe's build number when changing its packaged tests.
Rattler-Build can reuse cached tests for the same package build.
