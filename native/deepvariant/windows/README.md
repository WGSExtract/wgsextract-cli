# Windows CPU comparison build

The Windows x64 package is built by the parent superbuild through
[`packaging/windows/recipes/wgse-deepvariant`](../README.md#windows-x64-cpu),
with the patches here. `build.py` is the smaller standalone build behind the
measurements below, which also covers Windows ARM64; it is not an installer.
It verifies the same upstream port and libssw archives as the parent build,
applies the common patches in order, then the Windows patches.

1. `0001` imports the Windows ONNX Runtime SDK, maps the weight file read-only,
   writes binary TFRecords, and replaces POSIX globbing with sorted Windows
   filename matches. It omits the multi-call symlinks. The tested inputs use
   local indexed BAM and BGZF FASTA files with short ASCII paths.
2. `0002` accumulates each dense output in input order, using one FP32
   `std::fma` per term, then adds bias. On x64 only the runtime-selected
   routine targets FMA. Do not use `-mfma`, `-march=native` or fast math for
   the executable. `--force-generic` exercises the library fallback. The build
   runs the ploidy check and a bitwise dense test with cancellation, unaligned
   rows and a three-output tail.

## Reproduce

Use native Windows Python 3.12 or later, GNU `patch`, a private 64-bit MSYS2
prefix with its own compiler, binutils, CMake, Ninja, protobuf (including
`protoc`), Abseil, RE2, Boost headers, zlib and shared HTSlib. Use the **same
architecture** for the compiler, libraries and ONNX Runtime SDK. The ARM64
experiment used CLANGARM64, Clang 23.1.8, protobuf 36.2, Abseil 20260817.0,
RE2 20251105, Boost 1.93, HTSlib 1.25 and ONNX Runtime 1.31.1. The x64
comparison used the existing UCRT64 GCC build with static HTSlib 1.25.
The script expects the shared library import archive `lib/libhts.dll.a`.

Supply local copies of the [port archive](https://github.com/IPNP-BIPN/deepvariant/archive/0b7b9c57ad84c55918fc0429dacf16f943808c0b.tar.gz),
[libssw](https://github.com/mengyao/Complete-Striped-Smith-Waterman-Library/archive/v1.2.5.tar.gz)
and the extracted [Windows CPU SDK](https://github.com/microsoft/onnxruntime/releases/tag/v1.31.1).
The scripts do not install software, fetch models or change `PATH`. Use a new
output directory per build and run. From the checkout:

```powershell
$scripts = "native/deepvariant/windows"
python "$scripts/build.py" --port $portArchive --ssw $sswArchive `
  --patch $patchExe --prefix $mingwPrefix --ort $ortRoot --out out/dv-win
python "$scripts/qualify.py" --exe out/dv-win/build/bin/deepvariant.exe `
  --reads $bam --ref $fasta --weights $weights --region pilot `
  --reference $pilotControl --out out/dv-pilot
```

Use the public DeepVariant case study's HG002 NovaSeq PCR-free 35× chr20
BAM, GRCh38 no-alt analysis set reference, and locally converted WGS
weights matching [the seven WGS digests](../weights-sha256.txt). Never
include weights in a source or results archive. Repeat with `--region slice`
and `--region full`, changing the reference and output directories. The
regions are `chr20:10000000-10200000`, `chr20:10000000-20000000` and
`chr20:1-64444167`. CPU, three workers and batch 256 are explicit.

Each control directory must contain `calls.vcf.gz` and `calls.g.vcf.gz`
for exactly that region. The script runs the three commands from the
dry-run plan directly. It checks complete ordered non-header records,
including duplicate positions, all sample fields and gVCF blocks. It writes
both sides of every differing position to JSONL and exits nonzero on any
difference. Do not treat F1, genotype agreement or a small score delta as a
byte match.

Inspect the saved comparisons without running the caller again:

```powershell
python "$scripts/fields.py" out/dv-full/calls.vcf.gz.jsonl out/dv-full/calls.g.vcf.gz.jsonl
python "$scripts/scores.py" "$control/inter/cvo.tfrecord" out/dv-full/inter/cvo.tfrecord 18690191
```

`fields.py` lists each changed column or sample field and counts changes
per file. `scores.py` compares the uncompressed big-model `CallVariantsOutput`
files for two runs of the same region by position, alleles and alternate
indices. It reports the maximum absolute probability change and changes to
the most likely class. Optional positions print each hypothesis before
allele pruning. Both scripts are diagnostics; the complete-record check
in `qualify.py` remains the identity test.

## CPU comparison on HG002

The explicit-FMA Windows ARM64 build matched the Linux ARM64 native caller
on the pilot and 10 Mb slice (23,991 VCF and 241,062 gVCF records on the
slice). Both x64 paths matched all 632 VCF and 5,125 gVCF pilot records.
On the slice, changing the x64 dense loop to ordered FP32 FMA removed 13
of 14 differences in each file. Only chr20:18690191 remained: QUAL 24.9
on ARM64 and 24.8 on x64. No genotype, allele or filter changed.

To isolate that score, keep the ARM64 run directory and its small-model
calls and reference blocks. Rerun its `postprocess_variants` command from
`plan.txt`, changing only the second `--infile` entry (`inter/cvo.tfrecord`)
to the x64 big-model file and choosing fresh VCF and gVCF paths. This
reproduced both x64 record-body hashes. Swapping in the Linux ARM64 file
reproduced both ARM64 hashes.

All 4,844 big-model probability vectors matched between ARM64 builds and
between the original and fused x64 builds. Across architectures, 4,807
vectors differed by at most 1.44e−6, with no change in the most likely
genotype. At the differing site, `-10 log10(1 - (p_het + p_hom_alt))`
was 24.8500793 on ARM64 and 24.8499289 on x64. The two values round to
different tenths. The CPU backends use architecture-specific kernels
([ONNX Runtime dispatch](https://github.com/microsoft/onnxruntime/blob/v1.31.1/onnxruntime/core/mlas/lib/platform.cpp)).
The replay identifies big-model inference as the source, not a particular
convolution or instruction.

### Whole chr20

Against the Linux ARM64 CPU control, the original and fused Windows x64
builds produced 210,390 VCF records and 1,743,980 gVCF records each.
The counts below apply to **each** file. The same positions differed in
both files.

| Windows x64 dense loop | Changed records | QUAL | GQ | PL | All other fields |
|---|---:|---:|---:|---:|---:|
| Compiler-selected contraction | 53 | 42 | 3 | 8 | 0 |
| Ordered `std::fma` | 6 | 6 | 0 | 0 | 0 |

All 47 small-model differences disappeared. The six remaining records
were unchanged from the earlier x64 run. Only QUAL differed, by 0.1;
genotypes, filters, alleles, depths, annotations and reference blocks
matched. The two x64 runs had identical probability triples for all
81,898 big-model hypotheses (maximum absolute difference zero).

| chr20 position | Linux ARM64 QUAL | Windows x64 QUAL | x64 before rounding |
|---:|---:|---:|---:|
| 18690191 | 24.9 | 24.8 | 24.84992889 |
| 28416023 | 2.5 | 2.4 | 2.44999650 |
| 28836454 | 20.3 | 20.2 | 20.24998992 |
| 37450327 | 6.6 | 6.5 | 6.54999918 |
| 49947213 | 20.1 | 20.2 | 20.15000516 |
| 51504999 | 23.5 | 23.6 | 23.55002251 |

At 37450327 the table uses the retained substitution, not the discarded
deletion or the joint hypothesis. Every listed x64 score lies within
0.000072 Phred of the rounding boundary. To distinguish convolution or
matrix-product drift from softmax rounding, compare pre-softmax logits
for these examples in diagnostic builds. First verify that exposing the
logits preserves each platform's original probabilities and optimized
kernel selection. A different execution plan would confound the comparison.

### Arithmetic recommendation

Use **ordered FP32 `std::fma`, bias last** for all native small-model
dense layers, including the three-output layer. Dispatch x64 hardware FMA
at runtime, retaining the library fallback. In three interleaved synthetic
tests of 64 examples the software path took about 32 times the hardware
path's median process cycles for the dense loops alone. Both paths gave
the same results. The software test disabled UCRT FMA3 in the test process
on an FMA-capable CPU; it was not a test on an older processor.

Keep the optimized FP32 big-model kernels. The remaining scores do not
justify forcing a slower execution path or changing QUAL rounding. This
recommendation does not establish identity with Google's TensorFlow
release: its dense and convolution kernels can group sums differently.
