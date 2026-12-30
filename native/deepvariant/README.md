# wgse-deepvariant: DeepVariant without Docker

`wgse-deepvariant` is a native build of
[DeepVariant](https://github.com/google/deepvariant) 1.10.0, without Docker,
TensorFlow or Python. It runs make_examples and postprocess_variants natively
on the CPU, and call_variants:

- on **Apple Silicon** (macOS 14+, arm64), on the GPU (Metal, FP32), in a
  self-contained binary. Google publishes DeepVariant for x86-64 only, and its
  image can't run under Docker Desktop's emulation on Apple Silicon (#665).
- on **Linux x86-64**, with ONNX Runtime: on an NVIDIA GPU through CUDA, or on
  the CPU (see [Linux x86-64 and NVIDIA GPUs](#linux-x86-64-and-nvidia-gpus-cuda)).
- on **Linux ARM64**, as a [CPU package](#linux-arm64-cpu-package)
  with a private ONNX Runtime build, published in `linux-deepvariant-6`.
- on **Windows x64**, with ONNX Runtime on the CPU (see [Windows x64](#windows-x64-cpu)).

The WGS model is qualified on Apple Silicon and Linux x86-64, and on Linux
x86-64 the ONT_R104 model too (#739). The ARM64 package is experimental.
The unreleased Windows package matches the Linux ARM64 build's WGS calls
on chr20 except for six rounded QUAL values ([results](#windows-x64-cpu));
a whole genome hasn't been run on it (#1120).

It is the native port of DeepVariant by IPNP-BIPN
([IPNP-BIPN/deepvariant](https://github.com/IPNP-BIPN/deepvariant),
`feature/apple-silicon-native-v2` at `0b7b9c5`, proposed upstream as
google/deepvariant#1085) with the patches in [`patches/`](patches):

- **0001** makes its WGS make_examples match Google's 1.10.0 image: the
  realigner keeps reads at their original alignment as upstream does
  (`--normalize_reads` is off except for the pangenome model), alleles are
  counted only from realigned reads that still overlap the region (upstream's
  `in_memory_sam_reader.query(region)`), and ties in the realigner's haplotype
  order break as GCC's `std::sort` breaks them. It also writes gzip-compressed
  examples (`examples.tfrecord@N.gz`), as upstream does: uncompressed ones took
  about 12 GB for chr20 alone.
- **0002** builds from one prefix of static dependencies instead of Homebrew.
- **0003** adds `run --dry_run=true`, which prints the make_examples,
  call_variants and postprocess_variants commands in run_deepvariant's format,
  so a caller can run and resume them one by one as it does Google's
  (single-sample runs only; trio, somatic and pangenome runs refuse it).
- **0004** reads `--reads` from https URLs and accepts `.csi` BAM indexes.
  Reading a remote BAM partition by partition fetches far more than the BAM
  (33 GB in 14 minutes for 20 Mb of chr1), so for more than a small region
  copy the reads first (`samtools view -b URL REGION`).
- **0005** makes postprocess_variants call one contig at a time: it held every
  site of the run in memory, tens of GB for a whole genome.
- **0006** lets `--regions` name BED (or gzipped BED) files, so a selection of
  any size fits on the command line, and merges the regions into one set in
  reference order, as upstream does.
- **0007** always trims reads to the pileup window, as Google's make_examples
  does: it sets `trim_reads_for_pileup` whenever `--alt_aligned_pileup` is set,
  and that flag always holds a mode name, `none` included. Without trimming, a
  read whose only overlap with the window was a long deletion became a blank
  row ahead of the reads that cover the window. On HG003's whole genome
  (wgse-deepvariant 0.1.0) this changed 20 low-quality records at 6 loci, none
  in GIAB's confident regions.
- **0008** builds it on Linux (GCC, against a conda environment's abseil,
  protobuf, re2, htslib and Boost) with call_variants on ONNX Runtime: the
  Inception-v3 graph is built in memory from the same `.dvw` weights
  (`onnx_inference.cc`), and runs on an NVIDIA GPU (CUDA, FP32 with TF32 off)
  or the CPU (`--inference_backend=auto|cuda|cpu`). `--model_type=ONT_R104`
  is accepted as Google's name for `ONT`. It also stops call_variants aborting
  the process when inference fails.
- **0009** phases ONT and PacBio reads as Google's make_examples does (#739).
  DirectPhasing's read phases now go into the reads' HP tags, so pileups are
  sorted by haplotype and fill the haplotype channel; DirectPhasing phases
  the partition's own (capped) reads with the candidates of the region padded
  by 20%, rather than reading the padded region again; alt-aligned pileups
  align reads to the alt haplotypes with the realigner's scores instead of
  zeros; and make_examples adds upstream's phase info (`ALT_PS`), which the
  ONT model's fuzzy read-support channel reads. postprocess_variants writes
  phased genotypes and phase sets (`PS`) stitched across regions from the
  read phases, as Google's does.
- **0010** (0.3.1) writes a PL value for every genotype of the gVCF's variant
  records, those with the `<*>` allele included, as Google's does: 0.3.0 left
  them out, so `A T,<*>` had 3 values instead of 6 (#999).
- **0011** (0.4.0) implements Google's haploid/PAR likelihood recalibration
  and reference confidence (#1103). `run`, `make_examples` and
  `postprocess_variants` accept `--haploid_contigs` (comma- or space-separated)
  and `--par_regions_bed` (zero-based half-open BED, plain or gzip).
  Heterozygous probability mass is zeroed and the remaining mass normalized
  after multiallelic merging and allele simplification, before GT/GQ/QUAL/
  FILTER. Haploid gVCF reference likelihoods use log10(Phet) = -999 before
  normalization and GQ binning, and reference blocks split at PAR boundaries.
  Likelihood inputs are rescaled to at most 100 reads (rounding reference
  counts up), while MIN_DP/MED_DP retain the original depths.
  Empty-read partitions still emit zero-depth reference evidence rather than
  leaving gaps; ambiguous reference bases remain omitted, as in Google's gVCF.
  GT and Number=G PL retain Google's diploid encoding, not single-allele GTs.
  The build runs native likelihood and PAR-edge regressions; the smoke test
  checks staged flag propagation, retained PAR heterozygotes and gVCF coverage.
- **0012** (0.4.1) traverses the Apple small model's hidden-layer weights
  contiguously, so independent outputs use SIMD without changing each output's
  input accumulation order or adding fast-math flags. The three-output final
  layer and Linux computation are unchanged.
- **0013** (0.4.1) compiles the realigner's fixed CIGAR regular expression once
  per worker instead of once per read/haplotype alignment, with unchanged
  parsing and no shared matching-cache contention.
- **0014** (0.4.1) gates every Apple package build on bit-for-bit equality of
  the production `DenseFp32` kernel with the exact pre-0012 scalar loop.
  It checks 70/94/106 → 750 and 750 → 750 with deterministic signed zeros,
  denormals, large magnitudes, mixed signs, rounding-sensitive cancellation
  and varied finite FP32 inputs. Both use the same Objective-C++ build flags
  and contraction settings; no tolerance or fast-math override is used.
- **0015** (0.4.2) removes the genome-wide parsed-variant buffer from gVCF
  postprocessing: resolved contigs are written to the existing temporary
  TFRecord immediately. Memory still grows with the total serialized CVOs
  plus the largest parsed contig. Calling and merge order are unchanged.
  HG002 chr20 postprocess peak RSS fell from **877,500 to 824,544 KiB** with
  byte-identical VCF and gVCF. The 24-contig synthetic memory regression is
  not a whole-genome estimate. A subsequent whole-genome postprocess run
  completed in 605.3 s with peak RSS 3,990,448 KiB under a 4 GiB hard cap;
  memory.high reclaim may have affected both time and peak, so this is not
  an uncapped measurement. Whole-genome GIAB v4.2.1 scoring on confident
  autosomes gave SNP precision/recall/F1 0.9989/0.9940/0.9964 and indel
  0.9979/0.9936/0.9958 (PASS calls, no extra QUAL threshold). RTG excluded
  five overly complex chr6 regions and skipped 19 problematic truth variants.
  Make_examples
  and inference used the original ARM package; postprocessing used b0c33fed9.
  No complete 0.4.2 package has run a genome; this is not an old/new
  whole-genome byte comparison. CLI preflight
  keeps an extra 0.5 B/called-base for WGS on 0.4.2+ (about 6.5 GiB postprocess on
  GRCh38, plus driver headroom), retaining 5 B/base for older/unknown builds
  and for ONT_R104 until measured.

The ARM genome emitted 7,709,239 VCF and **91,402,054 gVCF records**, versus
72,210,019 gVCF records in the earlier Mac run below. The entire difference
of 19,192,035 records is in reference blocks (83,692,815 versus 64,500,780).
ARM counts are 71,147,497 gVCF records on chr1–22, 18,015,121 on chrX
(17,732,291 reference blocks), 2,239,348 on chrY (2,180,461 blocks), and 88
on chrM. Chr20 has 1,743,980, matching the earlier chromosome test. The ARM
run explicitly used empty `--haploid_contigs` and PAR flags, with default
GQ bin size 5 and 1,000-base partitions, and 12 workers versus the Mac's 10.
This called the male sample's sex chromosomes as diploid. That is a possible
source of extra blocks, but **the count difference is not explained: the
earlier gVCF and its per-contig counts were unavailable for comparison**.
The ARM VCF hash does not match the earlier hash under either non-header
convention (dropping `#` or only `##` lines), so identical genotype calls
cannot be inferred from equal record counts. No patch in this change alters
those defaults, and different reference blocks are not claimed equivalent.
The reported F1 evaluates chr1–22 only: chrX/Y haploid settings do not affect
that autosomal score, but it does not establish gVCF block equivalence.

Standalone postprocessing uses `<output_vcf>.variants.tmp.tfrecord` beside
its output. A failed check, signal or OOM can leave that spool and partial
VCF/gVCF files behind; discard those incomplete outputs and remove the spool
and its `.wgse-count` file before rerunning. The CLI uses a work directory
and publishes only successful outputs.

The haploid contract follows Google DeepVariant **v1.10.0**:
[`postprocess_variants.py`, lines 1070–1092](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/postprocess_variants.py#L1070-L1092)
(probability adjustment), [1197–1204](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/postprocess_variants.py#L1197-L1204)
and [1300–1307](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/postprocess_variants.py#L1300-L1307)
(biallelic and multiallelic calls), and
[`variant_caller.py`, lines 220–257](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/variant_caller.py#L220-L257)
and [323–334](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/variant_caller.py#L323-L334)
(haploid reference confidence and base-wise PAR membership). Variant PAR
membership uses overlap of the simplified variant; reference confidence uses
the individual reference base, as upstream does. Its cached reference confidence
rescales counts at [76–102](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/variant_caller.py#L76-L102)
and [215–218](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/variant_caller.py#L215-L218),
with the default 100-read cache limit set by
[`very_sensitive_caller.py`, lines 46–50](https://github.com/google/deepvariant/blob/v1.10.0/deepvariant/very_sensitive_caller.py#L46-L50).

## Same results as Google's image

On HG002 chr20 (the DeepVariant case study's NovaSeq 35x BAM, GRCh38), against
`google/deepvariant:1.10.0` on x86-64:

| | Official x86-64 | wgse-deepvariant |
| --- | ---: | ---: |
| Candidates (and small/big-model routes) | 210,390 | 210,390, identical |
| Sites, genotypes, FILTER | | identical |
| QUAL | | 5,036 sites differ, by at most 0.5 |
| GQ | | 228 sites differ, by at most 2 |

So hap.py against GIAB v4.2.1 gives the same counts (SNP F1 0.997409, INDEL
F1 0.996074). The QUAL and GQ differences come from call_variants: Metal's FP32
convolutions sum in a different order from TensorFlow's on x86-64, as the
Linux ARM64 build's do (docs/deepvariant-arm64.md: QUAL at most 0.5, GQ at
most 2 on chr20).

Before the patches the port found 229 more candidates and differed at 894
sites (66 genotypes, 56 filters), all outside GIAB's confident regions.
call_variants on the GPU (FP32) gives the same calls from the same examples;
FP16 on the Neural Engine does not, so it isn't used. See #647 for the
measurements.

On HG003's whole genome (the case study's NovaSeq 35x BAM), 0.1.1 against
Google's published `wgs_HG003` 1.10.0 VCF:

| | Official x86-64 | wgse-deepvariant 0.1.1 |
| --- | ---: | ---: |
| Records | 7,714,297 | 7,714,297 |
| PASS genotypes | | identical |
| Other genotypes, FILTER, alleles | | 2 QUAL-0 RefCalls differ |
| QUAL | | 241,686 differ, by at most 28.6 |
| GQ | | 10,321 differ, by at most 30 |
| hap.py, GIAB v4.2.1: SNP F1 / INDEL F1 | 0.996136 / 0.995980 | identical, as are TP, FN and FP |

The two RefCalls are outside GIAB's confident regions. At chr15:22254920, a
repeat, the RefCall names a different insertion allele, as Google's own
make_examples does when it runs on a window around that locus. At
chr16:33733297 the hom-ref GQ sits on the 19.5 boundary of the GQ-20 no-call
threshold. The largest QUAL change is a site Google caps at 99 (its small
model's probability rounds to exactly 1.0); most changes are below 1. These are
within the bounds of the Linux ARM64 build's whole-genome qualification
(docs/deepvariant-arm64.md: 29.7 / 30).

## Speed and memory

HG002 chr20 on an M1 Pro (10 cores, 32 GB), 10 threads, each stage on its own:

| Stage | Time | Peak memory |
| --- | ---: | ---: |
| make_examples | 189 s | < 1 GB |
| call_variants (GPU, batch 1024) | 104 s | 4.3 GB resident, 12.9 GB footprint |
| postprocess_variants | 2 s | 0.6 GB |
| Intermediate files | | 0.8 GB |

Google's image took 287 + 409 + 12 s on a 12-thread Ryzen 5600X. make_examples
scales with threads (2: 583 s, 4: 294 s, 8: 201 s, 10: 167 s before gzip); the
calls are identical whatever the thread count. call_variants' batch size
follows the Mac's memory (512 on 16 GB) unless `--batch-size` sets it.

HG003's whole genome on the same M1 Pro (0.1.1, 10 threads, batch 1024) took
**2 h 42 min**: make_examples 1 h 56 min (at most 1.1 GB resident),
call_variants 46 min (at most 4.6 GB resident and 13.2 GB footprint, which
counts GPU buffers) and postprocess_variants 1 min (at most 2.2 GB). It ran in
five parts of a few chromosomes each, with at most 3.8 GB of intermediate files
per part; the VCF is 137 MB. That time excludes the 29 minutes spent copying
each part's reads from the case study's bucket first. For scale, Google's
image and the Linux ARM64 build took 3 h 39 min and 3 h 56 min of wall time
on HG002 with 16 vCPUs (docs/deepvariant-arm64.md).

On a **16 GB base M1**, release **0.1.1** runs the same chr20 through the CLI
in **409 s** at six threads and batch 512, with **2.24 GB peak RSS** and
**6.56 GB peak GPU-inclusive footprint**, without additional swap-outs.
RTG SNP/indel F1 is **0.997409 / 0.995993** (RTG, not the hap.py figures above).
See the [16 GB measurements](../../docs/apple-silicon-16gb.md#native-deepvariant)
for the version-labelled whole-genome timing projection; a whole genome was
measured with 0.1.0, **not** 0.1.1.

### Apple Silicon CPU hill-climb (0.4.1)

The CPU changes in 0.4.1 were checked on the same HG002 35x chr20 input on
an M1 Pro (eight performance and two efficiency cores, 32 GiB). Three
interleaved, unprofiled observations per variant, with the same Apple Clang 21
toolchain and Homebrew dependencies, gave these make_examples medians:

| Change, ten workers | Wall seconds | CPU seconds, user + system |
| --- | ---: | ---: |
| Unchanged 0.4.0 source control | 149.55 | 1,378.19 |
| Contiguous small-model hidden layers | 130.60 | 1,212.30 |
| Plus per-worker CIGAR regex cache | **124.41** | **1,169.03** |

That is **16.8% less wall time and 15.2% less CPU time** in make_examples for
the combined changes, not a 16.8% whole-pipeline speedup. These development
builds are not directly comparable with the older qualification timings or
the self-contained release binary.

The exact self-contained 0.4.1 superbuild was also checked against released
0.4.0, with three unprofiled make_examples observations each: median wall
**137.62 → 122.84 seconds** (10.7% less), median CPU **1,272.61 → 1,148.23
seconds** (9.8% less). One complete staged run with gVCF took **252.37 →
242.00 seconds** (4.1% less); inference and postprocessing were not changed.
Do not substitute the development-build percentage for this release comparison.

Each individual change retained all **210,390 VCF calls**, the sites, alleles,
GT and FILTER of **1,743,980 gVCF records**, and all **1,533,590 complete
reference-block rows** against released 0.4.0. The synthetic-genome smoke
also checks staged VCF/gVCF equality with two versus three workers, haploid/PAR
calls and reference coverage through an empty contig.

Eight- and twelve-worker pilots took 139.22 and 124.19 seconds respectively;
these pilots do not justify introducing a new thread default. Eight uses
less CPU, but takes longer; twelve is effectively tied with ten here.
macOS scheduled the workers; they were not pinned to P or E cores.
Weights, inference backend, batch-size policy and CLI thread defaults are
unchanged.

Whole-genome confirmation on **2026-11-20**, HG002 NovaSeq PCR-free 35x on
the same 32 GiB M1 Pro, ten workers, Metal FP32 batch 1024, gVCF enabled:

| Measurement | Released 0.4.0 | Candidate 0.4.1 |
| --- | ---: | ---: |
| Wall seconds | 8,831.4 | 7,984.3 |
| CPU seconds, user + system | 50,708.6 | 46,455.5 |
| Peak RSS, GB (`time`) | 11.95 | 13.32 |
| Peak temporary space, GB (5 s sampling) | 29.4 | 29.5 |
| Swap growth, bytes | 0 | 0 |

This measured whole-pipeline reduction is **9.6% wall / 8.4% CPU**, with
approximately **1.4 GB more RSS**. One run per version, M1 Pro only; this
does not qualify the **16 GB base M1**, whose whole-genome memory/swap
confirmation remains follow-up. Decimal GB; RSS does not include all Metal
buffers, and temporary space excludes inputs, reference and final outputs.

The full non-header VCF and gVCF bodies are **exactly identical**, all columns:
**7,709,239 VCF records**, **72,210,019 gVCF records**, including
**64,500,780 entire reference blocks**. Matching SHA-256 hashes:

- VCF: `f2f01ee66a6baca00e2d0c43dffb9020f5efaa12519d136f96339aef0a526942`
- gVCF: `a21d0be63888a41df749ffd37af8ff1ae76a274601be04b2aed4a2a58ccf4b80`

This is native 0.4.0 versus 0.4.1 equality, not byte equality with Google's
image. [Raw result](https://github.com/WGSExtract/wgsextract-cli/issues/1116#issuecomment-7042830878);
[resource estimates](../../docs/resource_estimates.md#apple-silicon-cpu-hill-climb)
retain the measured envelopes and qualification limits.

The 0.4.1 comparison used a local candidate build, before publication. At
that time, shipping it required a separate `macos-deepvariant-N` release;
ordinary main/PR builds did not publish it, and the Linux Pixi environment
was still pinned to 0.4.0. Existing WGS weights were unchanged.

For current installations, the Linux Pixi environment pins 0.4.3 from
`linux-deepvariant-6`; see [Installing on Linux](#installing-on-linux).
Mac users install 0.4.3 from `macos-deepvariant-7` on PATH; the CLI discovers
it there, so there is no macOS Pixi binary pin. See [Installing](#installing).

## Linux x86-64 and NVIDIA GPUs (CUDA)

The Linux build is conda packages (`packaging/wgse-deepvariant`, built by
`.github/workflows/linux_deepvariant.yml` and published as
`linux-deepvariant-N` prereleases with the weights):

- **cuda129**: call_variants on an NVIDIA GPU (any driver new enough for CUDA
  12.9), or on the CPU. It depends on conda-forge's ONNX Runtime and the CUDA
  libraries it uses (cuDNN, cuBLAS: about 3.9 GB installed), which Pixi or conda installs with
  it; nothing else is needed but the NVIDIA driver.
- **cpu**: call_variants on the CPU only, without the CUDA libraries.

`--inference_backend=auto` (the default) uses the GPU when a probe run on it
succeeds and the CPU otherwise; `cuda` fails rather than fall back; `cpu` never
touches the GPU (`--cuda_device` picks a GPU, numbered as `nvidia-smi` numbers
them). The batch defaults to 256 examples on Linux (`--batch_size`), and
`--version` says whether the build has CUDA.

On HG002 chr20 (the case-study BAM), against `google/deepvariant:1.10.0` on
the same machine (Ryzen 5 5600X, RTX 3090), 4 threads:

| | Google's image (CPU) | wgse-deepvariant, CPU | wgse-deepvariant, CUDA |
| --- | ---: | ---: | ---: |
| Candidates, examples | 210,390, 81,898 | identical | identical |
| Sites, genotypes, FILTER | | identical | identical |
| QUAL | | 5,042 differ, by at most 0.5 | 5,043 differ, by at most 0.5 |
| GQ | | 222 differ, by 1 | 223 differ, by 1 |
| GIAB v4.2.1 (confident regions) | TP 82,196, FP 66, FN 393 | the same | the same |
| make_examples | 597 s | 240 s, 0.2 GB | (the same) |
| call_variants | 896 s | 563 s, 1.5 GB | 21.3 s, 1.5 GB RAM, 2.3 GB GPU |
| postprocess_variants | 31 s | 2 s | 2 s |

The host was shared during these runs, so the CPU times are pessimistic (the
image takes 287 + 409 + 12 s uncontended at 12 threads). With the GPU to
itself, call_variants took 19.5 s (three interleaved rounds; batch 1024 was no
faster), against 79 s for Google's TensorFlow GPU image on the same GPU and
examples. The CUDA and CPU
builds' VCFs differ at 6 sites, in QUAL (±0.1) or GQ (±1). Their QUAL and GQ
differences from Google's image are the same as the Mac's: they come from the
port's make_examples and small model, not the inference. ONNX Runtime on
Google's own examples reproduces TensorFlow's probabilities to 4.6e-6 (210,376
of 210,390 records identical after Google's postprocess_variants).

### ONT_R104

From 0.3.0 (patch 0009) the ONT_R104 model matches Google's image too. On
HG002's chr20 (ONT R10.4.1, `PAO83395.pass_aligned.v30.cram`, GRCh38), against
`google/deepvariant:1.10.0` on the same machine, 4 threads:

| | Google's image (CPU) | wgse-deepvariant, CPU | wgse-deepvariant, CUDA |
| --- | ---: | ---: | ---: |
| Candidates, examples | 387,476, 143,653 | 387,476, 143,652 | (the same) |
| Examples (pileups and variants) | | 143,652 identical | (the same) |
| Sites, phased genotypes, phase sets, FILTER | | 2 sites differ | 2 sites differ |
| QUAL | | 5,116 differ | 5,125 differ |
| GQ | | 533 differ | 533 differ |
| GIAB v4.2.1 (confident regions) | TP 81,006, FP 1,787, FN 1,583 | the same | the same |
| make_examples | 897 s | 462 s | (the same) |
| call_variants | 1,335 s | 854 s | 45 s |
| postprocess_variants | 89 s | 9 s | 8 s |

Every difference comes from the small model, whose FP32 sums differ from
TensorFlow's in the last bits (probabilities by at most 6.8e-5): 5,066 of the
QUAL differences are small-model calls, most of them below 1 but up to 29.6
where Google's probability rounds to exactly 1 and its QUAL to the cap of 99;
the deepvariant model's QUALs differ at 50 sites. One candidate
(chr20:29148519 G>A) passed the small model's GQ threshold here and went to
the big model in Google's run, and one hom-ref GQ is 19 against Google's 20,
the no-call threshold; both are outside GIAB's confident regions. On
1 Mb of it (chr20:10,000,000-11,000,000) the examples, the small model's
calls, the read phases and the VCF's sites, phased genotypes, phase sets and
filters are all identical to Google's, as is a synthetic genome's VCF
(`tests/smoke.sh`) byte for byte.

### Installing on Linux

From a checkout of this repository, `pixi install -e deepvariant` installs the
CUDA build from `linux-deepvariant-6` (0.4.3, build 0), pinned by its checksum (about
3.9 GB; built with CUDA 12.9, needs an NVIDIA driver supporting CUDA 12).
`call small --caller deepvariant` finds it there without `PATH`.
Updating WGS Extract preserves an existing optional
`deepvariant` environment. To upgrade an older native package,
rerun `pixi install -e deepvariant` from the updated checkout. Version 0.4.3
includes the CUDA shutdown fix and the 0.4.2 output-integrity fixes; updating
the CLI alone does not replace an existing optional environment. A `wgse-deepvariant` on `PATH` comes first, so remove an
older standalone install (such as 0.2.0, which sends ONT reads to Google's
image) from `PATH`. Then download, check and unpack just the weights, which
have the WGS and ONT_R104 models, and set `deepvariant_weights` in
`config.toml` to the `wgse-deepvariant-weights-1.10.0` folder (see below):

```bash
mkdir wgse-deepvariant-weights && cd wgse-deepvariant-weights
gh release download linux-deepvariant-6 -R WGSExtract/wgsextract-cli \
  -p 'wgse-deepvariant-weights-*' -p SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS && tar -xzf wgse-deepvariant-weights-1.10.0.tar.gz
```

Otherwise, download the whole `linux-deepvariant-6` prerelease into an empty
directory and check it:

```bash
mkdir wgse-deepvariant && cd wgse-deepvariant
gh release download linux-deepvariant-6 -R WGSExtract/wgsextract-cli
sha256sum -c SHA256SUMS
tar -xzf wgse-deepvariant-weights-1.10.0.tar.gz
```

The published 0.4.3 assets have these SHA-256 digests:

| Asset | SHA-256 |
| --- | --- |
| `wgse-deepvariant-0.4.3-linux64_cpu_wgse_0.conda` | `ad8f11e66f5f7c5163518bb24af304f389e208f31caa9bbdd475d18c0d55371e` |
| `wgse-deepvariant-0.4.3-linux64_cuda129_wgse_0.conda` | `30373d6770985378c34f64c52d47f0d358dd3e591349f49b7fca983239295717` |
| `wgse-deepvariant-0.4.3-linuxaarch64_cpu_wgse_0.conda` | `1b707a2bf194bd5679613e1b870423e4e332eed4dd7fb084493b73e1aed8f870` |
| `wgse-deepvariant-weights-1.10.0.tar.gz` | `20e30bf1a6a35643498ce1cef111169ee068fd68287aca7ffdd01326e267bdb3` |

Continue only if every file reports `OK`. Then install the package into a Pixi
environment of its own, with this `pixi.toml` beside it (for the CPU-only
build, name `wgse-deepvariant-0.4.3-linux64_cpu_wgse_0.conda` and use `platforms = ["linux-64"]`):

```toml
[workspace]
name = "wgse-deepvariant"
channels = ["conda-forge", "bioconda"]
platforms = [{ name = "linux-64-cuda", platform = "linux-64", cuda = "12" }]

[dependencies]
wgse-deepvariant = { path = "./wgse-deepvariant-0.4.3-linux64_cuda129_wgse_0.conda" }
```

```bash
pixi install                      # about 3.9 GB with CUDA's libraries, 0.2 GB without
export PATH="$PWD/.pixi/envs/default/bin:$PATH"
wgse-deepvariant --version        # "... (call_variants: ONNX Runtime 1.31.1, CUDA or CPU)"
```

That `export` lasts only for this shell. So that new terminals find it too,
add the environment's absolute `bin` path to your shell profile; run this in
the same folder, which writes that folder's path in place of `$PWD`:

```bash
echo "export PATH=\"$PWD/.pixi/envs/default/bin:\$PATH\"" >> ~/.bashrc   # or ~/.zshrc
```

Then set `deepvariant_weights` in `config.toml` to the weights folder, as on a
Mac; `call small --caller deepvariant` runs WGS and ONT (ONT_R104) calls with it on the CPU,
and `call small --caller deepvariant --gpu` on the GPU instead of Parabricks (WES and PacBio
still use Parabricks; see [docs/hardware.md](../../docs/hardware.md)). With
0.2.0 (`linux-deepvariant-1`) ONT reads keep Google's image and Parabricks,
and with its WGS-only weights (`wgse-deepvariant-weights-1.10.0-wgs`) an ONT
run stops at the missing ONT_R104 files.

Version 0.4.0 supports male chrX/Y non-PAR and mitochondrial haploid calling,
while retaining diploid PAR heterozygotes and reference confidence in gVCF.
The CLI's minimum-version check still rejects older native binaries for
non-diploid policies.

To build it, `cmake -S native/deepvariant` in an environment with conda-forge's
`libabseil`, `libprotobuf`, `re2`, `htslib`, `libboost-headers`, `zlib` and
`onnxruntime-cpp`, with `-DCMAKE_PREFIX_PATH` naming it, or build the package
with `rattler-build build -c conda-forge -c bioconda --recipe-dir packaging/wgse-deepvariant -m
packaging/wgse-deepvariant/variants.yaml`.

## Windows x64 (CPU)

The Windows package is optional, CPU-only and has the WGS model's code only.
It has not been released yet. [docs/windows.md](../../docs/windows.md#deepvariant-on-windows-x64)
has the setup for users: they download Google's model and
`wgsextract tools model deepvariant` converts it on their computer. That
command needs neither TensorFlow nor this repository's `convert_weights.py`;
its output has to match the same hashes in `weights-sha256.txt`.

[`packaging/windows/recipes/wgse-deepvariant`](../../packaging/windows/recipes/wgse-deepvariant/recipe.yaml)
builds it with MSYS2's UCRT64 GCC. htslib has the same Windows patches as the
other native Windows tools plus one that removes its socket code, and abseil, protobuf, re2 and Boost are the pinned
sources of the macOS build, all linked statically. On top of the common
patches it applies those in [`windows/patches`](windows/patches):

- **0001** builds the CPU caller with MinGW (file mapping, binary files, globs).
- **0002** sums the small model's dense layers in input order with one FP32
  `std::fma` per term, then adds the bias. This gives Linux ARM64's
  small-model results exactly; the [comparison](windows/README.md#cpu-comparison-on-hg002)
  has the measurements.
- **0003** gives `run --dry_run` the program's own path, and turns off the
  usage events that Microsoft's ONNX Runtime builds for Windows record.

The package has Microsoft's ONNX Runtime 1.31.1 CPU library under a name of its
own and depends on conda-forge's `vc14_runtime`. The build runs the ploidy check
and the bitwise dense-layer check. It stops if the program or ONNX Runtime
imports any DLL outside a short list, which has no Winsock or other network DLL.
Reads and references must be local files.

With `MSYS2_ROOT` naming an MSYS2 installation that has the packages in
[`msys2-packages.txt`](../../packaging/windows/msys2-packages.txt):

```powershell
pixi exec --spec rattler-build==0.77.0 rattler-build build --experimental `
  --recipe packaging/windows/recipes/wgse-deepvariant `
  --channel conda-forge --output-dir out/conda --target-platform win-64
```

A package built this way on 2026-12-23 and installed into an empty Pixi
environment was checked on HG002 chr20 (the case-study BAM, GRCh38, three
threads, batch 256) against the Linux ARM64 CPU build:

| | Linux ARM64 | Windows x64 package |
| --- | ---: | ---: |
| VCF records | 210,390 | 210,390 |
| gVCF records | 1,743,980 | 1,743,980 |
| Sites, alleles, genotypes, FILTER, GQ, PL | | identical |
| QUAL | | 6 records differ, by 0.1 |
| GIAB v4.2.1 (RTG vcfeval, confident regions) | | TP 82,196, FP 66, FN 393 |
| Precision / sensitivity / F1 | | 0.9992 / 0.9952 / 0.9972 |

The six records are those listed for the
[comparison build](windows/README.md#whole-chr20). SNP and indel F1 are 0.9974
and 0.9960. The run took 21.5 minutes on a shared 12-thread computer
(make_examples 8.5, call_variants 12.7).

`call small --caller deepvariant` was run with the package on Windows for
chr20:10,000,000-10,200,000, from BAM and CRAM, in a folder with a space and an
apostrophe in its name. All 632 VCF and 5,125 gVCF records matched Linux ARM64,
as they did when a run stopped during call_variants was resumed. The program
itself also gives the same records in a folder with a non-Latin name. The
install was tested on the computer that built it, with only Windows' own folders
on `PATH`; it has not been tried on a second computer.

## Linux ARM64 CPU package

The published CPU package is in `linux-deepvariant-6`. Download and verify its
archives as in [Installing on Linux](#installing-on-linux), then use this
`pixi.toml` in a separate directory:

```toml
[workspace]
name = "wgse-deepvariant-arm64"
channels = ["conda-forge", "bioconda"]
platforms = ["linux-aarch64"]

[dependencies]
wgse-deepvariant = { url = "https://github.com/WGSExtract/wgsextract-cli/releases/download/linux-deepvariant-6/wgse-deepvariant-0.4.3-linuxaarch64_cpu_wgse_0.conda", sha256 = "1b707a2bf194bd5679613e1b870423e4e332eed4dd7fb084493b73e1aed8f870" }
```

Run `pixi install`, put that environment's `bin` directory on `PATH`, and set
`deepvariant_weights` to the extracted weights folder. This does not add ARM64
to the repository's optional CUDA environment.

### Building the ARM64 package

On a Linux aarch64 host with Pixi, run this from the repository root. Rattler
builds the CPU package and tests the installed executable and its library
linkage. The build downloads sources and build dependencies, but no weights.

```bash
CPU_COUNT=2 pixi exec --spec rattler-build==0.77.0 rattler-build build \
  --no-build-id -c conda-forge -c bioconda \
  --recipe-dir packaging/wgse-deepvariant \
  -m packaging/wgse-deepvariant/variants.yaml \
  --target-platform linux-aarch64 --output-dir "$PWD/out/conda"
```

To test WGS calls with the existing DeepVariant 1.10.0 weights in `out/weights`:

```bash
pixi exec -c "file://$PWD/out/conda" -c conda-forge -c bioconda \
  --spec 'wgse-deepvariant==0.4.3=linuxaarch64_cpu_wgse_0' --spec samtools \
  -- bash -c 'bash native/deepvariant/tests/smoke.sh "$(command -v wgse-deepvariant)" out/weights out/smoke-arm64'
```

To call with it from WGS Extract, put it on `PATH`:

```bash
pixi global install -c "file://$PWD/out/conda" -c conda-forge -c bioconda \
  'wgse-deepvariant==0.4.3=linuxaarch64_cpu_wgse_0'
```

Then set `deepvariant_weights` in `config.toml` to the weights folder.
`call small --caller deepvariant` uses the package (0.4.2 or later) for the WGS
model from then on; `deepvariant_native = "off"` goes back to the
[Docker image](../../docs/deepvariant-arm64.md#docker-image). The CLI refuses
ONT reads on Linux ARM64, though the package can run that model.

The [ARM64 recipe](../../packaging/arm64/onnxruntime/README.md) builds a
private ONNX Runtime library with KleidiAI. A direct CMake build still uses the
ORT supplied by the caller.

## Installing

Download a `macos-deepvariant-N` prerelease into an empty directory with `gh`
(which avoids the browser's quarantine flag on these ad-hoc-signed
executables), and check the archives against the published digests:

```bash
mkdir wgse-deepvariant && cd wgse-deepvariant
gh release download macos-deepvariant-7 -R WGSExtract/wgsextract-cli
shasum -a 256 -c SHA256SUMS
```

`macos-deepvariant-7` contains the qualified 0.4.3 executable and WGS weights:

| Asset | SHA-256 |
| --- | --- |
| `wgse-deepvariant-0.4.3-macos-arm64.tar.gz` | `457e1ceaf876548eae385f04a2a0300c7d37ea8f4aecaa57dc6f7f1e8f201444` |
| `wgse-deepvariant-weights-1.10.0-wgs.tar.gz` | `a0f8164ab3f6c6bc5a4d51f27716c1ca2ca2115cd33edcf4a98a4bfd158ed3ae` |

Continue only if every archive reports `OK`. Then unpack both and put the
binary's `bin` folder on `PATH` (add the `export` line to your shell profile to
keep it):

```bash
for archive in wgse-deepvariant-*.tar.gz; do tar -xzf "$archive"; done
export PATH="$PWD/$(ls -d wgse-deepvariant-*-macos-arm64)/bin:$PATH"
wgse-deepvariant --version
```

The weights folder, `wgse-deepvariant-weights-1.10.0-wgs`, is what
`--checkpoint` (`wgs.dvw`) and `--small_model_path` (`wgs_small_weights`)
name:

```bash
w=wgse-deepvariant-weights-1.10.0-wgs
wgse-deepvariant run --model_type=WGS --ref=ref.fa --reads=sample.bam \
  --checkpoint=$w/wgs.dvw --small_model_path=$w/wgs_small_weights \
  --output_vcf=sample.vcf.gz --intermediate_results_dir=work --num_shards=8
```

## CRAM input through the CLI

`wgsextract call small --caller deepvariant --input sample.cram --ref reference.fa` supplies
the native reader with a temporary, local MD5 cache of the supplied FASTA.
This avoids relying on the CRAM header's `UR` (which may name a missing file
on the machine that made it): native 0.4.0 does not use `--ref` for CRAM
decoding and can otherwise silently write an empty VCF (#1061).
The CLI checks matching contigs' `M5` checksums before starting the reader.

This applies to both CPU and CUDA calling, with existing native binaries;
no native rebuild or weights download is needed. The standalone
`wgse-deepvariant` command does not get the CLI's cache.
The cache uses approximately one byte per reference base (about 3.2 GB for
hs38DH), not a copy of the alignment, and is streamed with bounded memory.
It is removed after make_examples, including on failure. After an abrupt
termination, the next non-dry run reclaims abandoned caches under the journal
lock, after checking that no old tools are still running, before disk preflight.
Planning, BAM input
and resuming already-finished make_examples do not build it. Nothing is
downloaded, and inherited reference-server/cache settings are not used by
the native reader.

## Weights

The weights are Google's DeepVariant 1.10.0 WGS and ONT_R104 models and
small models (the macOS release has only WGS's) from
`google/deepvariant:1.10.0` (the image digest is in the workflow),
repackaged by [`convert_weights.py`](convert_weights.py): the big model's
float32 variables in the port's `.dvw` layout and the small model's dense
layers as `.npy` files. The conversion is deterministic; the release build
checks its output against `weights-sha256.txt`.

## Building

The build downloads and checks each dependency (abseil, protobuf, re2, htslib
with libdeflate and liblzma, Boost headers and the port), builds them as static
libraries and links a binary that uses only macOS's own libraries:

```bash
cmake -S native/deepvariant -B out/dv-build -DCMAKE_BUILD_TYPE=Release
cmake --build out/dv-build -j "$(sysctl -n hw.ncpu)"
cmake --install out/dv-build --prefix out/dv-prefix
native/deepvariant/tests/smoke.sh "$PWD/out/dv-prefix/bin/wgse-deepvariant" <weights> out/dv-smoke
```

It needs the macOS 26 SDK (Xcode 26 or its command-line tools), and CMake 3.27+; the smoke test
needs samtools. The macOS DeepVariant workflow
(`.github/workflows/macos_deepvariant.yml`) converts the weights in Google's
image, builds and smoke-tests the binary and, when run with a release tag,
publishes both with a `SHA256SUMS`.

The `deepvariant` build target always runs `wgse_ploidy_check` and, on
macOS, `wgse_dense_check`, including package builds with `BUILD_TESTING=OFF`.
A mismatch fails the build before installation or the synthetic-genome smoke
test. The dense check links the production small-model library, not a second
optimized implementation. To rerun it in the superbuild's `port-build-*`
directory, use `cmake --build <port-build> --target wgse_dense_check` or
`ctest --test-dir <port-build> -R wgse_dense_scalar_reference --output-on-failure`.
The scalar-reference check is Apple-only; Linux's qualified math and conda
recipe remain unchanged.

## Postprocess release gates (0.4.2)

Before publishing a changed postprocess package, run these **manual release
gates** on Linux under the host's resource coordinator. Retain the baseline
binary, commands, hashes, logs and RSS JSON with the release evidence. These
are not run by `linux_deepvariant.yml`: its installed-package smoke does not
build the explicit fixture targets or retain a pre-0015 binary. Building a
second native port just for that comparison adds a full native build to CI.
Do not substitute smoke success for these gates.

On the fresh 0.4.2 Linux package, `tests/smoke.sh` must also run and pass
its ONT_R104 section with ONT weights present. The script otherwise exits
successfully without running ONT. Let `new` be the fresh installed executable
and `weights` the converted weights directory; require its ONT success line:

```sh
(
  set -e
  test -s "$weights/ont_r104.dvw"
  test -d "$weights/ont_r104_small_weights"
  mkdir -p out
  sh native/deepvariant/tests/smoke.sh "$new" "$weights" out/release-smoke \
    > out/release-smoke.log 2>&1
  grep -F 'smoke: ONT_R104 called ' out/release-smoke.log
)
```

Retain this log and `out/release-smoke/ont.log`, including the passing read
phasing assertions, before publishing. A skipped ONT section does not pass.

The affected-version lists in the release notes are attributed from tagged
source, not tests of every published archive. Before these checks, ignored
intermediate write errors could remove calls from both VCF and gVCF. The
reference-block TFRecord reader also treated partial records and some
read failures as EOF, silently dropping gVCF reference blocks.

Build `wgse_postprocess_fixture`, `wgse_postprocess_merge_fixture` and
`wgse_tfrecord_close_test` explicitly in the patched port. Let `old` be the
pre-0015 binary, `new` the candidate, and `bin` the port build's `bin` directory:

```sh
python native/deepvariant/tests/postprocess_memory.py "$old" "$new" \
  "$bin/wgse_postprocess_fixture" out/postprocess-memory
python native/deepvariant/tests/postprocess_merge.py "$old" "$new" \
  "$bin/wgse_postprocess_merge_fixture" out/postprocess-merge
cc -shared -fPIC native/deepvariant/tests/fail_vcf_write.c -ldl \
  -o out/fail_vcf_write.so
python native/deepvariant/tests/postprocess_write_errors.py "$new" \
  out/postprocess-memory out/fail_vcf_write.so out/postprocess-write-errors
"$bin/wgse_tfrecord_close_test" out/close-test.tfrecord
```

The memory gate expects 720,000 records in each output, exact old/new VCF
and gVCF bytes, candidate peak RSS at most **256 MiB**, and less than half the
baseline. Run it with `old` in both binary arguments too: it must fail the
memory assertion. Do not raise the ceiling to pass a regression.
The merge gate combines reference blocks on several contigs (one with no
calls), overlapping deletion/SNP calls, a multiallelic site, haploid chrX,
and a second out-of-order shard. It requires byte identity and checks the
output's contig order, reference-only block, multiallelic and haploid calls;
it records both output hashes. These fixtures do not replace realistic
chromosome and whole-genome qualification.

Patch **0016** (0.4.2) makes a direct VCF record write failure fatal, as the
existing gVCF merge already does. The error regression tests both modes,
including `/dev/full` and an injected pre-I/O record-formatting failure:
a successful close must not hide a skipped record. One real `write(2)`
ENOSPC on the old binary caused an abort on close for both plain VCF and
BGZF, even though later writes succeeded; the disk-full false-success claim
was incorrect. Patch **0017** (0.4.2)
propagates TFRecord file-close errors. Its Linux test injects a close error
and separately checks a buffered write failing at flush. Neither patch
changes successful output records.

Patch **0018** (0.4.2, #3084) also checks small-model CVO and gVCF shard
serialization, writes and closes in make_examples. Those writers previously
ignored the result, including a failed buffered flush at close. A full disk
could therefore silently remove small-model calls or reference blocks.
Using the reference/BAM retained by `tests/smoke.sh`, run this additional
Linux release gate (no inference required):

```sh
cc -shared -fPIC native/deepvariant/tests/fail_output_write.c -ldl \
  -o out/fail_output_write.so
python native/deepvariant/tests/make_examples_write_errors.py "$new" \
  out/smoke/reference.fa out/smoke/reads.bam "$weights/wgs_small_weights" \
  out/fail_output_write.so out/make-examples-write-errors
```

It injects one failure at the actual output file's `write(2)` or `close(2)`
for each shard type. Run the same regression against the pre-0018 binary
and retain the matching red result. Compare successful control calls and
gVCF bytes after postprocessing; raw protobuf TFRecords can serialize map
entries in different orders without changing their contents.

Patch **0019** checks the big-model ExampleWriter in every make_examples
mode and the final call_variants CVO flush/close. Its release regression
uses all 18 smoke SNPs as big-model examples, gzip final-flush faults,
raw examples larger than 1 MiB, a valid one-record prefix followed by ENOSPC,
two threads, and trio example generation. Each child has a 120-second bound.

```sh
python native/deepvariant/tests/pipeline_write_errors.py "$new" \
  out/smoke/reference.fa out/smoke/reads.bam "$weights" \
  out/fail_output_write.so out/pipeline-write-errors
```

Retain the matching pre-0019 red run. Build `wgse_tfrecord_equivalence`
explicitly to compare protobuf contents (`example`, `cvo` or `variant` mode,
then two input paths). It canonicalizes map serialization, including the
Variant encoded inside an Example, without ignoring fields. Run one binary
twice as well as comparing old/new: the tested raw differences disappear
under deterministic serialization. Final control VCF/gVCF must still match
byte for byte.

Patch **0020** checks standalone trio CVO concatenation, including missing
inputs, read/write failures and close errors. All requested small-model
shards are created even when empty; no absent-shard skip is intended.
WGS Extract's single-sample commands do not run this merger. Build the
explicit `wgse_trio_merge_test` target and test it without trio inference:

```sh
python native/deepvariant/tests/trio_merge_errors.py \
  "$bin/wgse_trio_merge_test" out/pipeline-write-errors/cvo-control.tfrecord \
  out/fail_output_write.so out/trio-merge-errors
```

The control concatenates two nonempty shards and an empty shard in the
original order. Missing and unreadable inputs and write/close failures must
fail within ten seconds, including partial loss at a record boundary.

Patch **0021** checks the phase-switch TSV writer and its readback row count.
This path is used by native `run` with ONT/ONT_R104 or PACBIO and by direct
postprocess with `--phased_reads_input_path`; WGS Extract uses it for Linux
`call small --caller deepvariant --model-type ONT_R104`. Missing switch rows
could previously change genotype phasing/orientation or phase-set boundaries,
not variant presence. An incomplete switches file now fails, including a
cut at a complete line boundary. WGS runs without read phasing do not use it.
Build `wgse_phase_switches_test` and run:

```sh
cc -shared -fPIC native/deepvariant/tests/fail_input_read.c -ldl \
  -o out/fail_input_read.so
python native/deepvariant/tests/phase_switches_errors.py \
  "$bin/wgse_phase_switches_test" "$new" \
  out/pipeline-write-errors/cvo-control.tfrecord out/smoke/reference.fa \
  out/fail_output_write.so out/fail_input_read.so out/phase-switches-errors
```

This bounded, inference-free fixture covers open, write, buffered final-flush,
close and line-boundary readback failures. Successful switch TSV and control
VCF bytes must match the pre-fix run.

Also exercise small-CVO and gVCF `WriteRecord`, not only their final flush:

```sh
python native/deepvariant/tests/make_examples_dense_fixture.py out/dense-input
python native/deepvariant/tests/make_examples_write_errors.py "$new" \
  out/dense-input/reference.fa out/dense-input/reads.bam \
  "$weights/wgs_small_weights" out/fail_output_write.so out/dense-errors --large
```

`--large` requires both successful control shards to exceed 1 MiB. The
fixture produces 18,666 small calls and 37,466 reference records on the
qualified Linux build. Write faults reach the production `WriteRecord`
checks; partial faults retain exactly one complete TFRecord. Keep the
pre-0018 red run and compare successful protobuf contents and final VCF/gVCF
bytes as above. Failed runs may leave partial companion shards; do not use
them as successful outputs.


Patch **0022** (#3088) checks make_examples BAM/CRAM and PON queries and
iteration before consuming partial results, in both single-sample and trio
workers. Successful iteration ending with no reads remains valid. Haplotype
pileups and phasing consume these checked read vectors; their in-memory
queries do not perform file I/O. Realigner reference fetches now propagate
errors rather than falling back to original reads. Indexed FASTA errors carry
the path and region, and short fetches are rejected before entering the cache.
Other make_examples reference fetches already use fatal `ValueOrDie` checks.
Missing alignment/PON contigs and out-of-range realigner windows retain their
previous skip or unchanged-read result; they are not I/O errors. Alignment
presence checks use htslib's lookup, including `@SQ AN:` aliases, just like
Query. This preserves standalone behavior; the CLI still checks primary
alignment contig names against the reference dictionary.

Run this Linux release regression alongside the write-error regressions above:

```sh
python native/deepvariant/tests/make_examples_read_errors.py "$new" \
  out/smoke/reference.fa out/smoke/reads.bam "$weights" \
  out/fail_input_read.so "$(command -v samtools)" out/read-errors
```

Run with a pre-0022 binary and `--baseline` to record old behavior. The fixture
first runs the complete native `run` command on healthy and internally damaged
CRAMs. The healthy control must produce 18 calls. The damaged input must stop
before postprocessing, without creating a VCF. This tests the native command,
not WGS Extract's separate preflight checks. The stage-level test then
corrupts a middle BAM compression block, truncates BAM and CRAM while retaining
their indexes, injects real `read(2)` EIO, and also retains the CRAM EOF marker
after removing interior data. The latter passes `samtools quickcheck` but lost
all 18 planted calls with exit 0 in the old binary. BAM cases already aborted
at reader close; they did not falsely report success. WGS Extract validates
alignment headers and EOF before calling, so ordinary truncation is rejected
earlier; interior corruption and later read errors remain exposed. The tests
include empty regions, CRAM controls, two worker counts, trio and FASTA errors,
with the realigner enabled. PON helper/decoder faults were tested directly;
that is not a complete somatic model run.

Also require the valid-input regression against the pre-0022 binary:

```sh
python native/deepvariant/tests/make_examples_read_boundaries.py "$old" "$new" \
  "$weights" "$(command -v samtools)" out/read-boundaries \
  "$bin/wgse_tfrecord_equivalence"
```

It compares complete VCF/gVCF bytes at both contig ends, including indels,
circular soft clips, short and N-only contigs, missing alignment contigs,
unmapped-only input and region/BED boundaries. It executes all three planned
stages with explicit one/two-worker settings: native `run --num_shards=1`
auto-detects workers rather than requesting one. Trio make_examples is checked
without unqualified model weights. Its complete Examples are compared after
deterministic protobuf serialization across shards, retaining duplicates;
atomic region scheduling can change which worker writes a region. No fields
are dropped. Full DeepTrio model qualification remains separate.

Patch **0023** (#3084, #3088) checks the temporary call file and reference
blocks during gVCF merging. It rejects missing shards, read errors, partial
records and incorrect length or payload checksums. The merge must read back
as many calls as postprocessing wrote, even if the temporary file ended on a
record boundary. Postprocessing also rejects unreadable call messages instead
of skipping them. The phase-switch test also injects a read error partway
through a 3,000-region phased-read file. The merge must stop before creating
switches from the partial input.

Run this after the small make_examples write test, with
both fault libraries from the commands above:

```sh
python native/deepvariant/tests/postprocess_spool_errors.py "$new" \
  out/smoke/reference.fa out/make-examples-write-errors/small-control \
  out/fail_output_write.so out/fail_input_read.so out/spool-errors
```

The spool test also cuts the file at and just before a record boundary
after a successful close. An intact reference-block shard can be empty.

Patch **0024** (#3100) checks panel of normals (PON) lookups in standalone
somatic postprocessing. A missing index or unreadable record stops the run
and identifies the panel and region. A contig absent from an indexed panel
still has no matches. Run with `bgzip` and `tabix` on `PATH`:

```sh
python native/deepvariant/tests/postprocess_pon_errors.py "$new" \
  "$bin/wgse_postprocess_merge_fixture" out/pon-errors
```

Patch **0025** (#3087) records the number of records and file size beside
each Example, call, reference-block and phased-read shard. For example,
`cvo.tfrecord` has a hidden `.cvo.tfrecord.wgse-count` file in the same
directory. Keep these files together when copying or resuming a run:
`cp work/* dest/` skips hidden files, `cp -R work/. dest/` copies them.
The writer clears the count before starting and writes `records bytes`
followed by a newline only after closing the data file successfully.
An empty count file means the write did not finish. A missing count file
is an error before the first record is read, because the file may have lost
whole records at the end together with its count.

For intermediates written before patch 0025, rerun the stage that wrote
them, or pass `--allow_missing_record_counts=true` to a separate `call_variants` or
`postprocess_variants`. The reader then warns and still checks TFRecord
framing, checksums and parsing, but cannot detect loss of whole records at
the end, and later stages count only the records that were left. Existing
count files are still checked. `run` and the trio, somatic and pangenome
pipelines refuse the flag, and WGS Extract never passes it. Its resume
journal tracks the count files, so a rerun repeats a stage whose counts are
missing or changed.

Each consumer checks the count and size at the end of each shard, without
a second pass. `call_variants` also checks that it wrote one call per
Example. The trio, somatic and pangenome mergers check each input before
publishing the merged count. A failed check stops the run. Do not reuse
partial results from a failed stage.

Run the following on Linux after `tests/smoke.sh` with WGS and ONT weights.
It uses copies of the smoke shards, sends all 18 WGS calls through the big
model, then cuts files inside and between records, also with their count
files removed, corrupts checksums and supplies invalid protobufs with valid
checksums. Rerun the spool test above with the updated read shim.

```sh
python native/deepvariant/tests/intermediate_read_errors.py "$new" \
  out/smoke "$weights" out/intermediate-errors
```

## Licences

The weights archive includes Google's BSD-3-Clause DeepVariant source notice.
The exact grant for the original 1.10.0 image checkpoints and redistributed
conversions is unspecified: the source notice is not a checkpoint-specific
grant. See [the resource rights inventory](../../docs/resource-mirrors.md#resource-rights-outside-the-mirror-catalog).
The binary's archive has the licences of everything built into it in
`share/licenses/wgse-deepvariant`: abseil (Apache-2.0), protobuf, re2 (BSD-3),
htslib and htscodecs (MIT/BSD), libdeflate (MIT), liblzma (0BSD), Boost (BSL-1.0),
libssw and sse2neon (MIT). The Linux packages link their dependencies from
conda-forge, whose packages carry their own licences: ONNX Runtime (MIT), and
in the CUDA build NVIDIA's CUDA runtime, cuBLAS and cuDNN (NVIDIA's
redistributable licences), which conda-forge distributes.

## ONNX shutdown regression (0.4.3)

Patch **0026** (#3166) owns the ONNX Runtime environment with each model rather
than keeping it until static destruction. Sessions and memory handles are
released before the environment. ORT 1.31.1's `OrtEnv::GetOrCreateInstance` and
`Release` share an underlying environment by reference count and reset it after
the last owner releases it. This supports overlapping models and subsequent
model creation without relying on process-exit ordering. The Metal backend does
not use this environment.

Run the installed-package shutdown regression with the indexed
reference and BAM from `tests/smoke.sh`, a separately qualified CPU executable,
and the WGS weights. It checks process exit status as well as complete VCF/gVCF
record equality, for BAM and CRAM, automatic CPU fallback, explicit CPU, automatic
CUDA and explicit CUDA. Both the all-small-model smoke and nonempty big-model
inference are required. Leave off `--cuda` for CPU-only package checks.

```sh
python native/deepvariant/tests/onnx_shutdown.py \
  /path/to/candidate/wgse-deepvariant /path/to/cpu-reference/wgse-deepvariant \
  /path/to/smoke/reference.fa /path/to/smoke/reads.bam /path/to/weights \
  out/onnx-shutdown --cuda
```

The port's optional `wgse_onnx_environment_lifetime` target (source supplied by
`WGSE_ONNX_LIFETIME_TEST`) also exercises two overlapping models, destroying one
before using the other, followed by another creation/destruction cycle. Run the
same fixture linked to the old and patched inference libraries with
`weights/wgs.dvw cuda` (and `cpu` or CUDA-hidden `auto`). Under Memcheck the old
static environment reports a freed kernel registry read in
`CUDA_Provider::Shutdown`; the scoped environment must not. Keep full reports:
WSL driver mappings may produce unrelated Memcheck reports, so a nonzero
Memcheck exit is not by itself proof of this regression or a clean result.
`python native/deepvariant/tests/check_onnx_shutdown_memcheck.py REPORT` checks
this specific freed-registry defect while rejecting incomplete or signalled
fixture runs. Keep the complete report alongside its result.

`pytest tests/test_deepvariant_patch_series.py` applies the full common and
Windows patch series to pinned upstream files offline, using `--fuzz=0` for
Windows. In particular, Windows patch 0003 must preserve both telemetry
controls when adapting the scoped environment.
