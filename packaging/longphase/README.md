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

## Qualifying a replacement for both Linux ARM64 selections

Build 3 uses libcurl 8.23.0 and OpenSSL 3.6.5 in the host environment.
OpenSSL's run export declares the crypto library used by bundled HTSlib.
Rattler-Build fails on undeclared linked libraries (`overlinking_behavior:
error`). There is no direct zstd dependency: libcurl supplies its own matching
zstd requirement. `_openmp_mutex >=4.5` permits the GNU provider in `phasing`
and the LLVM provider in `clair3`; a direct `libgomp` requirement would change
the Clair3 selection.

The standard package test is necessary but not sufficient: its solver can
choose libraries newer than either project lock. Before considering a pin:

1. Build from this production recipe and upstream source URL, with normal
   package access and all standard tests enabled. Never publish an audit
   archive from `broken/`, even if a later manual test passes.
2. Inspect the final archive's dependencies and ELF payload. Require declared
   OpenSSL 3 and the OpenMP mutex, no direct zstd requirement, and no OpenSSL 4
   linkage. Unpinned host packages can acquire newer run-export minimums;
   check the final artifact rather than inferring compatibility from a recipe.
3. Solve **both** Linux ARM64 selections in scratch manifests, replacing only
   LongPhase and making every other package mandatory by version, build and
   SHA-256. Compare URLs, hashes, dependencies and constraints with the project
   lock; do not relax a pin to obtain a solution.
4. Install both scratch locks into fresh prefixes. Verify all installed
   identities and the candidate archive hash (76 packages for `phasing`, 142
   for `clair3` at the time of this repair).
5. Hide host OpenSSL 4 without changing the host. In that same isolation,
   require the old `wgse_2 --help` control to exit 127 for missing
   `libcrypto.so.4`. Trace the candidate's loader closure and require all
   non-system libraries to resolve inside its prefix. Run the four existing
   parser checks, keeping `timeout` outside the isolation. Retain read-only
   CPU topology access when using LLVM OpenMP; hiding `/sys` can make its
   affinity initialization abort before phasing.
6. Run two-thread phasing in each environment, exercising both OpenMP
   providers. Compare variant records against `wgse_2` on the same saved small
   inputs; the old binary's reference run needs OpenSSL 4 visible separately
   from the negative control. Record any header exclusions explicitly.

Apply the results independently, so Clair3 integration does not delay the
standalone repair:

| Proposed pin | Required additional integration |
| --- | --- |
| `phasing` (#3244) | `call phase` with the installed candidate |
| `clair3` (#3206) | Native Clair3 launcher with LongPhase explicitly enabled and bundled PyPy, without a LongPhase executable override |

Small artificial-input checks do not establish scientific equivalence on
realistic data. Realistic-data qualification is still required before either
pin ships, under its own approved data and resource scope. Publication, final
artifact review and project lock updates require separate approval; recipe
qualification alone changes neither pin nor the default phaser.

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

After pin and lock-update approval, run `pixi lock` on a Linux ARM64 host and
check that only Linux ARM64 LongPhase changes in each approved selection;
retain all other package identities. Test
`pixi install --locked -e phasing` in an empty prefix, then run `test_options.sh`
against that installed executable and repeat the unpatched negative control.
A CI rebuild may have a different archive checksum from a locally qualified
candidate; qualify the published package, not just the local archive.

Until a repaired package is published and the phasing lock is updated, the CLI
still refuses the known broken Linux ARM64 build.

Increment the recipe's build number when changing its packaged tests.
Rattler-Build can reuse cached tests for the same package build.
