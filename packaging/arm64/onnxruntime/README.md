# ONNX Runtime: reuse packed convolution filters on Arm64

`patches/0001-reuse-sme-convolution-filters.patch` targets ONNX Runtime
`v1.31.0` (`402979ac1bef89dcd55add41eaa7277c407599eb`) with its pinned
KleidiAI `v1.30.0`. This is an optional source patch for native DeepVariant
CPU inference. It does not change the installed runtime or CLI defaults.

Apply the series in order in a clean checkout of the pinned ONNX Runtime source:

```sh
for patch in "$WGSE"/packaging/arm64/onnxruntime/patches/*.patch; do
    git apply --check "$patch" && git apply "$patch" || exit 1
done
```

Here `WGSE` is the path to this repository. Build the Arm64 CPU runtime
with `onnxruntime_USE_KLEIDIAI=ON`. Keep the target architecture generic:
MLAS selects the SME backend at runtime. The patch changes only KleidiAI
sources and a test. Builds without KleidiAI, including x86, keep their
existing kernels.

For batched, ungrouped 2D NCHW convolutions that expand the full input
before SGEMM, the filter is the same left operand for each image. Pack it
once per convolution call. The packed data never survives a call, so a
later call can change weights at the same address. Other layouts, groups,
small matrices and nonzero beta retain the existing path.

With `onnxruntime_BUILD_UNIT_TESTS=ON`, build `onnxruntime_mlas_test` and run
`onnxruntime_mlas_test --gtest_filter='Conv2d_Float.BatchedFilterPaddingTailsAndFallback*'`.
The tests count images that actually use the packed filter, with and without
the MLAS thread pool. They check unaligned buffers, padding, partial tiles,
grouped fallback, disabled KleidiAI and changed weights. They skip without
SME or KleidiAI. The counter is absent from builds without test hooks.
For release qualification, compare
the complete VCF and gVCF bytes as well as the raw model probabilities.
