# wgse-clair3: streaming Clair3 on Apple MPS

Code-only osx-arm64 package. The 0.2.0 recipe uses Clair3 2.0.6;
the currently published build uses 2.0.5. CPU remains the default.
`call small --caller clair3 --gpu` selects MPS only on Apple Silicon and refuses before
processing reads if the patched package or PyTorch MPS is unavailable.
There is no automatic installation, download, or CPU fallback.
The pinned `clair3-mps` environment is separate from the 2.0.6 CPU environment.

The patch propagates `--device=mps` through both Python pipelines,
`CallVarBam`, `CallVariantsFromCffi` and `CallVariants`. It deliberately
keeps `--use_gpu=False`: upstream's `True` selects CUDA's disk-tensor pipeline
and different high-depth handling. FP32 prediction, CPU feature generation,
streaming and high-depth scaling are unchanged. CUDA's existing Docker path
is untouched. Both CFFI streaming and the Python/pipe caller support gVCF.
MPS uses models from its selected package environment and its verified Clair3
version for CRAM compatibility, independently of any CPU launcher on `PATH`.
Missing or unusable packages report `missing_dependency` (exit 3); unavailable
MPS hardware remains a separate failure.
The MPS package also finalizes candidate-free pileup exits through Clair3's
normal merge/gVCF code, rather than copying diploid calls or losing reference
blocks before haploid handling runs.

## gVCF likelihood cache

The 0.1.1 recipe (build 3) backported the
[Clair3 2.0.6 likelihood cache](https://github.com/HKU-BAL/Clair3/blob/aa4bb3773a54fe1e2ddad5b210dfe92f14945635/preprocess/utils.py).
Each calculator has fixed scoring settings and reuses at most 4,096 results
by reference and total read counts. Each site still gets its own reference
base, position and list of genotype likelihoods. Block formation and
haploid handling were unchanged. The 0.2.0 recipe gets the cache directly
from upstream 2.0.6.

On an Apple M-series Mac with 16 GB, builds 2 and 3 gave identical VCF and
gVCF records on the GPU for public HG002 ONT (chr20:10–15 Mb) and HiFi
(300 kb) reads. Two runs of the same build also matched. In three alternating
pairs with two threads, median time for 1 Mb of ONT reads fell from 31.86 to
15.93 s, and for the HiFi slice from 15.99 to 12.14 s. Peak memory and calls
without a gVCF were unchanged. Each worker briefly needs 1.1–1.7 GB of memory,
mostly for the GPU, so more threads need more memory in either build.

The 0.2.0 candidate was checked the same way on a 32 GB M1 Pro, with public
HG002 reads and real MPS inference. The comparison copy of the package differed
only in calling the likelihood function directly instead of through the cache.
Every VCF and gVCF record and header line matched, apart from the recorded
command line:

| Reads | Region | Mean depth | gVCF records |
| --- | --- | ---: | ---: |
| ONT CRAM | chr20:10.0–11.0 Mb | 55× | 34,205 |
| ONT, subsampled | chr20:10.0–10.3 Mb | 10× | 39,222 |
| ONT, each read repeated four times | chr20:10.0–10.1 Mb | 239× | 1,412 |
| ONT, haploid calling | chrX:20.0–20.3 Mb, chrY:7.0–7.2 Mb | 24× | 98,260 |
| HiFi | chr20:10.0–10.5 Mb | 54× | 3,410 |

`call small --caller clair3 --gpu --reference-evidence gvcf` also gave identical
records with and without the cache, for the ONT CRAM and for male chrX and chrY
calls that included a pseudoautosomal region (diploid) and the rest (haploid).

In three alternating runs of the 1 Mb ONT slice with two threads, median time
was 39.3 s with the cache, 62.5 s without it and 66.6 s for the published
build. CPU time was 35.3, 58.7 and 58.0 s. Other work was running on the Mac.
Against the published build, that slice had the same variants and genotypes;
five records differed in DP, AD and AF only, from Clair3 2.0.6's
[allele-count fix](../../docs/ont.md#clair3-optional), as did one record in the
pseudoautosomal calls. The other slices matched.

The device check and WGS Extract gVCF provenance identify both the upstream
Clair3 and the installed `wgse-clair3` versions.

## Packaging and release

The recipe in `packaging/wgse-clair3` installs upstream Python caller code in
`share/wgse-clair3`, without overwriting Bioconda's caller. Its pinned
`clair3=2.0.6=py311h9aa1f4a_0` dependency supplies the matching native CFFI
library and tools through relative links. The launcher fixes worker Python to
its own dependency environment. `wgse-clair3 --wgse-device-check` reports
the streaming-MPS protocol and MPS availability as JSON.

Build explicitly (network access may be needed for build inputs):

```sh
pixi exec --spec rattler-build==0.77.0 -- rattler-build build \
  --no-build-id -c conda-forge -c bioconda \
  --recipe-dir packaging/wgse-clair3 --target-platform osx-arm64 \
  --output-dir out/clair3-conda
```

For local development, add the resulting `.conda` explicitly with
`pixi add --feature clair3-mps --platform osx-arm64 /absolute/path/to/package.conda`,
then `pixi install -e clair3-mps`. Do not commit the local URL or its lockfile.

**Releases.** The pinned build is
[`macos-clair3-2`](https://github.com/WGSExtract/wgsextract-cli/releases/tag/macos-clair3-2),
pinned by URL and SHA-256 under `[feature.clair3-mps.dependencies]`
in `pixi.toml`. On Apple Silicon, `pixi install -e clair3-mps` installs it
with the matching Bioconda Clair3 build. It was built locally from the reviewed
source commit named in its release notes, because this workflow was not yet on
the default branch. Build 2 adds interpreter isolation, real synthetic-model
streaming regressions and candidate-free MPS ploidy/gVCF finalization. Its downloaded
asset was verified as SHA-256
`c7235628d6f74acf547df475f7996211c8bb9cec8f9d015a61df9b2f39ced674`;
the previous `macos-clair3-1` release remains available.
For later releases, dispatch **macOS Clair3** with a new
`macos-clair3-*` tag (or publish a verified local build to a prerelease
targeting its reviewed source commit), verify the artifact and SHA-256, update
the URL/SHA-256 pin and regenerate `pixi.lock`. Never pin a nonexistent release
or make a normal invocation fetch the package. Upload only the `.conda` file,
not the build output directory: that contains upstream source and
dependency/test-environment metadata.

### Remaining steps for 0.2.0

The 0.2.0 build 1 recipe and the cache qualification above are already in
main. Do not reapply the old 0.1.1 backport: upstream 2.0.6 supplies the
cache. The remaining work is release and integration, not another cache patch:

1. Build and test the reviewed source on Apple Silicon with
   `bash scripts/macos-build/clair3.sh "$PWD/out/clair3-release" 4`.
   Retain the build log, source commit and SHA-256 of
   `wgse-clair3-0.2.0-py311_osxarm64_wgse_1.conda`. The recipe tests check
   likelihood equivalence through depth 100 and cache eviction, plus
   synthetic streaming and haploid gVCF finalization.
2. Obtain owner approval to publish. Publish only the verified `.conda`
   under a new `macos-clair3-*` prerelease, naming its source commit and
   checksum. Qualification does not itself publish or change the CLI pin.
3. Download the release asset and verify its checksum. Update only the
   `clair3-mps` URL/SHA-256 pin in `pixi.toml`, regenerate `pixi.lock`, and
   inspect the lock diff for unrelated environment changes. Install from
   that lock on Apple Silicon; rerun the package and CLI MPS tests before
   landing the pin. CPU, CUDA and ONNX are outside this release's scope.
4. Update the current-build descriptions here, in [ONT calling](../../docs/ont.md#clair3-optional)
   and in [resource estimates](../../docs/resource_estimates.md#clair3-on-the-gpu),
   and add a CLI release-note fragment. Preserve version labels on historical
   measurements. Explain the 2.0.6 allele-count change as well as the cache;
   the candidate is not byte-identical to the published 2.0.5 build.

The CLI still uses the CPU-derived 2.4× gVCF time warning for MPS. The cache
qualification does not measure gVCF versus VCF-only overhead, so it does not
justify a new multiplier. Recalibration needs paired MPS runs with and
without gVCF on the same input, model, threads and package; it is not a
reason to change CPU or CUDA estimates in this release.

Clair3 code is BSD-3-Clause; `LICENSE.md` is retained in the package and
its conda license metadata. WGSE integration is GPL-3.0-or-later, with the
repository licence retained as `WGSE-LICENSE`.
**No model weights are included or downloaded by
this recipe/workflow.** ONT Rerio weights have a research-only licence;
Clair3's code licence does not grant permission to redistribute them.
Models are selected and checked through the existing `--model`,
`clair3_model`, metadata and Bioconda bundled-model resolution, unchanged.
Do not upload dependency packages or a resolved environment with this artifact.

## Qualification

See [ONT calling](../../docs/ont.md#clair3-optional) and
[resource estimates](../../docs/resource_estimates.md#clair3-on-the-gpu).
Recipe tests run the installed launcher on synthetic reads and synthetic
PyTorch checkpoints through CFFI streaming and the Python/pipe gVCF pipeline.
Only MPS availability and device transfers/checkpoint placement are redirected
to CPU; feature generation, inference, worker dispatch and final VCF/gVCF
generation are real. They check model-device propagation and haploid output;
these artificial checkpoints are not an accuracy qualification.
Whole-genome qualification remains open in #1101 (Clair3 MPS acceleration);
slice agreement is not a whole-genome speed or accuracy claim.
