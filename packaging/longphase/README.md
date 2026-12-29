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

## Publishing Linux ARM64

After qualification and publication approval, check CI capacity with
`python scripts/ci_capacity.py`, then dispatch **Linux ARM64 LongPhase** once
with an unused `linux-longphase-N` tag:

```sh
gh workflow run linux_longphase.yml --ref main -f release_tag=linux-longphase-N
```

An empty tag builds and tests without publishing. The workflow builds only
Linux ARM64, runs the recipe's option-parser regression against the packaged
binary, and publishes a non-latest prerelease with `SHA256SUMS`. Its notes
record the source commit and workflow run. Wait for the entire run to succeed;
check the downloaded asset against `SHA256SUMS` before pinning its release URL
and SHA-256 in `pixi.toml`.

Run `pixi lock` on a Linux ARM64 host and check that only the entries for Linux
ARM64 LongPhase and any dependency the package requires change. Test
`pixi install --locked -e phasing` in an empty prefix, then run `test_options.sh`
against that installed executable and repeat the unpatched negative control.
A CI rebuild may have a different archive checksum from a locally qualified
candidate; qualify the published package, not just the local archive.

Until a repaired package is published and the phasing lock is updated, the CLI
still refuses the known broken Linux ARM64 build.

Increment the recipe's build number when changing its packaged tests.
Rattler-Build can reuse cached tests for the same package build.
