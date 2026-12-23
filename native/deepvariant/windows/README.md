# Windows CPU research build

This is a standalone WGS experiment, not an installer or a supported caller.
`build.py` verifies the same upstream port and libssw archives as the parent
build, applies the common patches in order, then the two Windows patches.
The parent superbuild never applies this directory's patches.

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

For the native small model, prefer explicit FP32 FMA in input order with
bias added last over compiler-dependent contraction. This does not establish
identity with Google's TensorFlow release: its dense and convolution kernels
can group sums differently.
