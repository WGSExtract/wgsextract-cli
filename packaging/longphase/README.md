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

## Allocator page size

Build 4 configures bundled jemalloc with `--with-lg-page=16` on **Linux ARM64
only**: 16 is the base-2 logarithm of 65,536 bytes, not 16 KiB. Linux x86-64
keeps upstream page-size detection. The ARM64 build checks the generated header
for `LG_PAGE=16` before compilation and prints both `LG_PAGE` and `LG_HUGEPAGE`.
It requires a numeric `LG_HUGEPAGE` at least as large as `LG_PAGE`, without
setting a new huge-page default. This pinned source always defines that macro,
using 21 when huge-page detection is unavailable; missing or malformed values
indicate a configuration failure, not an ordinary host without huge pages.

The allocator's configured page size must be at least the kernel's base page
size. Jemalloc's source indicates that the previous 4 KiB-configured allocator
is expected to fail initialization on a larger base-page kernel; that failure
has not been observed on such a kernel in this qualification. Production
build 4 from the `linux-longphase-2` release has passed parser,
artificial-input and realistic-data checks on **one 4 KiB ARM64 kernel**,
using both GNU and LLVM OpenMP library selections.

| Kernel base page size | Evidence for production build 4 |
| --- | --- |
| 4 KiB | Tested on one machine; HG002 ONT R10.4.1 chr20 and 5 Mb of chr21 |
| 16 KiB | Expected to work from jemalloc's source; **untested** |
| 64 KiB | Expected to work from jemalloc's source; **untested** |

Do not claim support for 16 or 64 KiB kernels until tested on those systems.
Direct phasing outputs matched `wgse_2` after removing only `##commandline=`
headers, including nonzero error probabilities and GNN corrections. Haplotag
`HP`/`PS` tags also matched. In three whole-chr20 pairs at four threads,
build 4 took 0.40–1.04% longer and used 3.3–3.9% less peak memory (including
file cache) than `wgse_2`. These runs do not qualify whole-genome or PacBio use.

## Qualifying a replacement for both Linux ARM64 selections

Build 4 retains libcurl 8.23.0 and OpenSSL 3.6.5 in the host environment.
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
   linkage. Retain and compare the logged `LG_PAGE` and `LG_HUGEPAGE` values
   for each compared build, so a host-dependent huge-page change is not mistaken
   for an allocator-page effect. Unpinned host packages can acquire newer
   run-export minimums; check the final artifact rather than inferring
   compatibility from a recipe.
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

| Pin | Completed integration qualification |
| --- | --- |
| `phasing` (#3244) | `tests/test_phasing.py`: 58 passed, no skips, including `call phase --haplotag` cases with real LongPhase; realistic direct phasing and haplotag comparisons on HG002 ONT |
| `clair3` (#3206) | Stage A and whole-chr20 native launcher runs with LongPhase explicitly enabled and bundled PyPy, without a LongPhase executable override; direct stage A phasing at two and four threads also matches the qualified output in the project-locked LLVM OpenMP environment |

The published archive was rebuilt from the production recipe and upstream
source, then checked with fresh scratch installs and host OpenSSL 4 hidden.
Realistic-data qualification covers HG002 ONT R10.4.1 chr20, plus 5 Mb of chr21
for direct phasing, on one 4 KiB Linux ARM64 machine. There was no end-to-end
`call phase` run on those realistic inputs: direct runs used its exact arguments,
and the tests cover the wrapper. The native Clair3 comparison is one run per
phaser, not a controlled speed or memory comparison. Neither pin changes the
default phaser. Publication and recipe qualification alone do not approve pins;
project-lock qualification and owner approval are separate requirements.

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

The repaired package is published as `linux-longphase-2`. The CLI still refuses
`h02b7777_0`, which can remain on `PATH` or in an older environment.

Increment the recipe's build number when changing its packaged tests.
Rattler-Build can reuse cached tests for the same package build.

For an existing Linux ARM64 Clair3 environment, run
`pixi install --locked -e clair3` before enabling LongPhase in the native
launcher. WhatsHap remains the default; the launcher bypasses the CLI checks
that refuse the broken package.
