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

The fourth patch reads the three arrays in parallel using bwa-mem3's
checked `pread` loop and worker count. Each worker reads a contiguous
range in blocks of up to 1 MiB, validates the input and converts directly
into its portion of the final array. Block boundaries never split a packed
output byte. No second index, mapped copy or on-disk change is needed.
`BWA3_LOAD_THREADS=1` selects the upstream single-reader setting.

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
tags, reads touching both contig ends and reads containing N. Its index
crosses the two-reader threshold. Both one and two readers must match
stock, including the final partial block.

## ARM Linux measurements before parallel loading

Keep all three steps for the experiment. Each reduced peak resident
memory on chr1–3, and no paired run on either input added more than 8.12%
user cycles. The limit was 10%. The last step saved little on chr20, but
saved 5.18% on chr1–3.

The inputs are the [public benchmark data](../../bench/data.tsv): all
114,120 chr20 pairs and the first 30,000 chr1–3 pairs. Run upstream
0.16.0 and each cumulative step with GCC 16, NEON, mimalloc 3.3.0,
`mem --compat=bwa-mem -K 100000000 -t 2`, in forward, reverse, then
forward order. The table shows median process peak RSS (`wait4`, including
resident file-backed pages) and user-mode cycles (`perf_event_open`,
including worker threads). Percentages are medians of the three paired
changes from the preceding row, not ratios of medians.

| Build | chr20 MiB | chr20 Gcycles | chr1–3 MiB | chr1–3 Gcycles | chr1–3 RSS change | chr1–3 cycle change |
|---|---:|---:|---:|---:|---:|---:|
| Stock | 1034.3 | 39.888 | 2573.1 | 10.889 | | |
| Compact checkpoints | 980.4 | 29.160 | 1946.4 | 6.991 | −24.83% | −36.62% |
| Stride 16 | 940.3 | 30.466 | 1540.3 | 7.394 | −20.87% | +5.36% |
| Packed high bits | 938.6 | 30.297 | 1460.4 | 7.422 | −5.18% | +1.02% |

All twelve runs per input matched the ordered SAM SHA-256 (excluding only
`@PG`), including every alignment tag:

- chr20, 228,844 records: `0059c6944ace6ba99d4907ab52c56b49c785ebdd6408650a145f6df674764c5b`
- chr1–3, 60,097 records: `aef62c253d2062dbf2ad405c8e7f3d05150996a304e07594efde7d56820549ae`

In a separate exclusive chr20 run, stock and the final build ran in
three interleaved pairs at each thread count. Median elapsed time includes
index loading and SAM writes, but not hashing. All digests matched.

| Threads | Stock → compact seconds | µs per input read | Peak RSS MiB |
|---|---:|---:|---:|
| 4 | 2.596 → 2.124 | 11.375 → 9.306 | 1160.6 → 1074.8 |
| 12 | 1.358 → 1.216 | 5.949 → 5.326 | 1544.7 → 1461.8 |

Building the chr20 index once with stock `index -t 4` took 3.845 seconds,
peaked at 703,100 KiB RSS and wrote 225,556,085 bytes across four files.
The subgenome runs do not establish a whole-hs38 memory limit.

## Whole hs38 before parallel loading: 5 million HG002 pairs

The compact CPU prototype stayed below 9 GiB at both tested thread counts.
It saved about 5 GiB of peak RSS but took about 46 seconds longer. Index
loading accounted for about 45 seconds of the difference.

| Threads | Peak RSS GiB, stock → compact | RSS saved | Elapsed seconds | Index load seconds |
|---|---:|---:|---:|---:|
| 4 | 12.54 → 7.56 | 39.7% | 159.89 → 206.39 | 14.18 → 58.78 |
| 12 | 13.19 → 8.16 | 38.1% | 113.13 → 159.40 | 13.85 → 58.42 |

These are single memory qualification runs, stock first, under Linux
x86-64 on WSL with eight virtual CPUs. Both builds used upstream 0.16.0,
GCC 15.3, AVX2 and mimalloc 3.3.0. Each ran `mem --compat=bwa-mem
-K 100000000` on the public `full-5m` input with the same stride-8 index.
RSS is the aligner process's `wait4` high-water mark, including resident
file-backed pages. Elapsed and index load times are from bwa-mem3's
`main_mem` profile, not repeated exclusive timings. No whole-hs38 cycle
comparison was made.

All four runs produced **10,062,598 records** with the same ordered SAM
SHA-256 after excluding only `@PG`:
`a072b52cc77ce404f8ee7b8e8d8b5b89fc5cf383fe068ac5a6b121b746f77a89`.

The [14.7 GiB measurement](../../../docs/hardware.md#bwa-mem3-on-linux)
was for a separate 16-thread CLI run writing BAM. The prototype leaves
more room on a 16 GB machine, but this test did not measure that pipeline
or a 16-thread compact build. Keep automatic selection unchanged until
the packaged CPU path has been tested with BAM output on 16 GB hardware,
including ARM.

## Parallel index loading

On the same WSL host, the serial converter spent 55.31 of 57.19 seconds
in 189,207 `fread` calls on the three index arrays. It read 16 KiB at a
time for the high bytes and 64 KiB for the other two arrays. Neither
version incurred major faults in these phases. These are per-phase
diagnostics from a four-thread hs38 load with empty input, not mapping
times. Both versions read the same stride-8 file.

| Phase | Serial seconds | Parallel seconds | Parallel `pread` calls |
|---|---:|---:|---:|
| Checkpoint conversion | 30.38 | 7.76 | 5,913 |
| Retain and pack suffix high bits | 11.28 | 0.88 | 740 |
| Retain even suffix low words | 15.53 | 3.61 | 2,957 |
| Seed jump table | 0.013 | 0.011 | |
| Reference and metadata | 0.99 | 1.10 | |
| Complete `main_mem` index load | 58.77 | 13.83 | |

Without instrumentation, three interleaved pairs per input gave median
index loads of 1.35 → 0.38 seconds on chr20 at four threads and
14.84 → 4.42 seconds on chr1–3 at two threads. All twelve ordered digests
matched the corresponding results above.

The uninstrumented parallel loader also matched the whole-hs38 digest
and record count above at both thread counts. The table compares the
two compact loaders, not stock. Wall times for the new runs include
process startup and draining the SAM stream.

| Threads | Index load seconds, serial → parallel | Peak RSS GiB, serial → parallel | New wall seconds |
|---|---:|---:|---:|
| 4 | 58.78 → 17.10 | 7.56 → 7.63 | 221.54 |
| 12 | 58.42 → 18.07 | 8.16 → 8.14 | 166.87 |

Loading saved about 41 seconds, but the full runs took longer than the
earlier serial runs. The `PROCESS()` phase alone rose from 147.59 to
204.16 seconds at four threads and from 100.96 to 148.76 at twelve.
The runs were in different sessions on a shared host. Repeat under
comparable load before drawing conclusions about end-to-end speed.

## ARM Linux whole-hs38 confirmation

On a 16 GB ARM64 laptop, the parallel compact build aligned the same
5 million HG002 pairs under an 8.5 GiB cgroup limit with swap disabled.
Both runs used NEON, GCC 16.1.1, mimalloc 3.3.0 and the same `--compat`
and `-K` settings as x86-64. Each had eight cores available. Both passed the
50,000-pair sizing run, then matched all **10,062,598 ordered records**
and the x86-64 SAM digest above, excluding only `@PG`.

| Build | Threads | Aligner exit | Peak RSS GiB | `memory.peak` GiB | Wall seconds | Swap | OOM kills |
|---|---:|---|---:|---:|---:|---:|---:|
| Parallel compact | 4 | 0 | 7.508 | 7.656 | 125.38 | 0 | 0 |
| Parallel compact | 8 | 0 | 7.519 | 7.656 | 79.80 | 0 | 0 |
| Stock, sizing run only | 4 | SIGTERM | 8.224 | ≥8.281 | 3,673.24 | 0 | 0 |

RSS is the aligner's `wait4` peak, including resident file-backed pages.
`memory.peak` covers the whole cgroup, including the sizing run and file
cache. Stock was still loading the index after an hour. The monitor
timed out without stopping it, so we stopped it with SIGTERM. The table
uses the last live cgroup reading before the signal. Stock recorded
829,445 `memory.high` events but no `memory.max`, OOM or OOM-kill events.
It emitted no records and never reached the 5-million-pair run.

These measurements support the compact CPU path under the tested cap.
They do not establish a stock completion time, a stock OOM, or the peak
of an entire BAM-writing pipeline.
