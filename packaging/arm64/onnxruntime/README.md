# ONNX Runtime: reuse packed convolution filters on Arm64

`patches/0001-reuse-sme-convolution-filters.patch` targets ONNX Runtime
`v1.31.0` (`402979ac1bef89dcd55add41eaa7277c407599eb`) with its pinned
KleidiAI `v1.30.0`. The [Linux ARM64 CPU package](../../../native/deepvariant/README.md#linux-arm64-cpu-package)
uses this series. Rattler verifies the SHA-256 of the source archive before
`build.sh` applies each patch with no fuzz. The package installs a private
`libwgse-deepvariant-ort.so.1`, so it can coexist with conda's runtime.
The modification notice and upstream licences go into
`share/licenses/wgse-deepvariant`.

## Test the MLAS hooks separately

For a standalone test, set `WGSE` to this repository's absolute path. From
a clean checkout of the pinned ONNX Runtime source on ARM64 Linux, run:

```sh
for patch in "$WGSE"/packaging/arm64/onnxruntime/patches/*.patch; do
    git apply --check "$patch" && git apply "$patch" || exit 1
done
cmake -S cmake -B build-mlas -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DFETCHCONTENT_TRY_FIND_PACKAGE_MODE=NEVER -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    -Donnxruntime_USE_KLEIDIAI=ON -Donnxruntime_BUILD_UNIT_TESTS=ON
cmake --build build-mlas --target onnxruntime_mlas_test --parallel 2
build-mlas/onnxruntime_mlas_test --gtest_filter='Conv2d_Float.BatchedFilterPaddingTailsAndFallback*'
```

The tests count images that actually use the packed filter, with and without
the MLAS thread pool. They check unaligned buffers, padding, partial tiles,
grouped fallback, disabled KleidiAI and changed weights. They skip without
SME or KleidiAI. The package disables test hooks. For release qualification,
compare the complete VCF and gVCF bytes and the raw model probabilities.

## Scope

MLAS selects the SME backend at runtime. The first two patches change only
KleidiAI sources and a test. The third makes a stateless ORT optimizer helper
static for GCC 16. The series is applied only to the Linux ARM64 package.
Builds without KleidiAI, including x86, keep their existing kernels.

For batched, ungrouped 2D NCHW convolutions that expand the full input
before SGEMM, the filter is the same left operand for each image. Pack it
once per convolution call. The packed data never survives a call, so a
later call can change weights at the same address. Other layouts, groups,
small matrices and nonzero beta retain the existing path.
