# Native ARM64 GLIMPSE2

Bioconda now ships `glimpse-bio` 2.1.0 natively for `osx-arm64` and
`linux-aarch64`, so `pixi.toml` installs Bioconda's packages on all four Unix
platforms. This fallback recipe builds the same upstream
[v2.1.0](https://github.com/odelaneau/GLIMPSE/tree/v2.1.0) source (commit
`698e2b0b2248c55e3dd012de06adc7392967579a`) for `osx-arm64` and
`linux-aarch64`. The recipe verifies the source archive's SHA-256 and packages
both upstream MIT licenses. Upstream v2.1.0 includes the SIMDe NEON headers and
explicit `signed char` variant-type sentinels; Clang 21 and SIMDe 0.8.2 lower
the phase program's AVX2/FMA intrinsics to ARM NEON.

The [Native GLIMPSE2](../../.github/workflows/glimpse2.yml) workflow checks
the executables and runs the real HG002 chr20 fixture on both architectures
before publishing. Dispatch it with `target=arm64` and a new
`glimpse2-arm64-N` release tag if a custom ARM64 build is ever needed again.
Windows keeps the separate [existing recipe](../glimpse2/README.md).

Both recipes use the GLIMPSE2 archive and HTSlib 1.25 version from
[`../windows/upstream.yaml`](../windows/upstream.yaml). Pass `--experimental`
to the pinned `rattler-build` when building the recipe directly.
