# Compact index experiment for ARM Linux

This is an opt-in **CPU benchmark**, separate from the packaged x86-64/CUDA
binary. It uses the same pinned bwa-mem3 0.16.0 sources as
`packaging/wgse-bwa-mem3`. `prepare.cmake` checks the upstream files and
patches a generated copy, leaving the source tree and index writer alone.
Do not use these changes with the GPU or raw seeding API: those consumers
read the original checkpoints directly.

The loader accepts stock stride-8 `.bwt.2bit.64` files, including older
bwa-mem2 files without a rate tag. It rejects other layouts, shared
indexes and counts above 32 bits. Each block of 64 rows uses four 32-bit
counts and two 64-bit planes. The decoder excludes the sentinel and tail
padding when reconstructing A. There is no SVE or SME requirement.

Only even-numbered suffix samples are kept. The in-memory stride and mask
both change from 8 to 16 rows; unsampled lookups take more LF steps.
Each retained sample uses a low 32-bit word and one packed high bit.
References requiring more than 33 bits are rejected. Disk usage and index
construction are unchanged. For the public hs38 index the arrays plus
packed reference occupy 5.10 GiB by calculation, down from 10.10 GiB.
This excludes the aligner's working memory and is not a measured peak.

Start with a **fresh** upstream tree including its pinned submodules and
configured HTSlib. Use a separate build directory for each variant. From
the repository root, with `stock` set to the absolute path to that tree:

```sh
here=$PWD/native/bwa-mem3/compact
work=$PWD/out/compact
mkdir -p "$work"
for variant in compact scalar; do
    dir=$work/$variant
    cmake -DSOURCE="$stock" -DOUTPUT="$dir" -P "$here/prepare.cmake"
    cp -r "$stock"/{Makefile,version.txt,scripts,ext} "$dir/"
    flags=
    if [ "$variant" = scalar ]; then flags=-DWGSE_COMPACT_SCALAR; fi
    make -C "$dir" -j2 arch=arm64 EXE=bwa-mem3 CXX=g++ CC=gcc EXTRA_CXXFLAGS="$flags" all
done
make -C "$stock" -j2 arch=arm64 EXE=bwa-mem3 CXX=g++ CC=gcc all
for test in checkpoint samples; do
    g++ -std=gnu++14 -I"$stock/src" "$here/${test}_test.cpp" -o "$work/$test-test"
    "$work/$test-test"
done
bash "$here/smoke.sh" "$stock/bwa-mem3" "$work/compact/bwa-mem3" \
    "$work/scalar/bwa-mem3" "$work/smoke"
```

Use stock `index`, then `mem --compat=bwa-mem` with identical thread
counts and `-K` for both binaries. The scalar build tests the fallback
occurrence counts; unrelated upstream ARM kernels still use baseline NEON.
The smoke test compares every ordered SAM line except `@PG`, including
tags, reads touching both contig ends and reads containing N.
