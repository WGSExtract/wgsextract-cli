# Native Linux ARM64 (phase 1)

Use a native 64-bit ARM Linux host, such as Ubuntu 24.04 on Cobalt 100 or
Ampere, and the [documented installer](../README.md#install). Pixi selects the
locked `linux-aarch64` packages automatically; no x86 emulator or container
is needed. Dependencies are installed during setup, never by running a feature.
For a source checkout:

```sh
pixi install --locked
pixi run wgsextract tools check
pixi run wgsextract --help
```

For unreleased code, choose the branch explicitly with the existing
`WGSEXTRACT_REF` installer option. The default installer installs the latest
published release, which may predate ARM64 support.
The installer validates the downloaded workspace's ARM64 platform before
installing Pixi or changing an existing app; unsupported refs fail cleanly.
Inline and multi-line platform arrays are accepted. Refusal preserves existing
installations and removes an empty destination created for a fresh attempt.

## Supported phase-1 commands

The default environment includes wgse-bwa, stock BWA, bwa-mem2, minimap2, samtools,
HTSlib, bcftools, fastp, samblaster, Haplogrep 3 and haplocheck, alongside native Yleaf-derived
Y-DNA analysis (reference tables download on demand). This covers `reads align`,
`reads realign`, BAM/CRAM sorting/indexing/conversion, bcftools calling, microarray
export, `info`/coverage and Y/mtDNA lineage commands. BWA uses NEON KSW;
bwa-mem2's native ARM build uses sse2neon (an intrinsics translation library,
not an x86 emulator); minimap2 uses its NEON backend. When auto selects BWA,
it prefers usable bwa-mem3 if installed and its index and working pipeline fit
available memory, then wgse-bwa, then stock bwa. Install Bioconda's optional
bwa-mem3 with `pixi install --locked -e bwa-mem3`; there is no published Linux ARM64
`wgse-bwa-mem3` conda package yet. bwa-mem3 writes bwa's exact records and was about
five times as fast in the measured ARM64 comparison. **With a complete, fitting
bwa-mem2 index, auto still chooses bwa-mem2's records.** Bioconda's bwa-mem3
cannot safely produce those records because it lacks the reference-start fix,
so bwa-mem2 runs even when bwa-mem3 is installed and fits. Auto does not switch
to bwa's records just to use bwa-mem3
([bwa-mem3 on Linux](hardware.md#bwa-mem3-on-linux)).

VEP is available separately: run `pixi install --locked -e vep` before
annotation, just as on Linux x86_64. The CLI only validates that the environment
already exists. Reference data/cache requirements are unchanged.

Choose `--aligner bwa` or `--aligner bwa-mem2` explicitly for reproducible
comparisons. Both retain the existing fixed batch-size policy, `-K 100000000`;
no ARM-specific scientific defaults are introduced. MEM2's full-human index
construction can require about 90 GB; reuse the verified public index where
available or use a sufficiently large native machine. Alignment needs much
less RAM, and the usual preflight still applies.

The upstream MEM2 v2.3 source archive still reports `2.2.1` from its executable.
Use the locked package version and upstream source checksum as well as
`--version` when matching a scientific golden; the reported version alone is
not evidence that two builds use the same source.

### Optional tools checked on small inputs

Install these environments explicitly before running a command:

| Tool | Install | Commands |
| --- | --- | --- |
| PharmCAT 3.4.0 | `pixi install --locked -e pharmcat` | `health pgx`; the PharmCAT pipeline is a separate download |
| Cyrius 1.1.1 | `pixi install --locked -e cyrius` | `health cyp2d6`; existing noncommercial-use restrictions apply |
| Sniffles 2.8.1 | `pixi install --locked -e pacbio` | `call sv --caller sniffles`; PacBio calling falls back to Sniffles when pbsv is absent |

Direct native tool runs matched the same versions on Linux x64 on small
synthetic inputs: multi-gene non-reference PharmCAT diplotypes, Cyrius star
alleles and a gene deletion, and one insertion, one inversion and one
heterozygous deletion in Sniffles. Only run timestamps differed. This is small-input
qualification, not full-WGS or clinical validation. pbmm2 and pbsv remain
Linux x64-only; the ARM `pacbio` environment provides Sniffles, not those tools.

## Deliberately unavailable

GATK commands fail fast on Linux ARM64, including `--gpu`: the pinned GKL
PairHMM and Smith-Waterman kernels require x86 AVX. No slow pure-Java fallback
is silently enabled. DeepVariant 1.10.0 has an
[experimental native CPU build](deepvariant-arm64.md#native-build-without-docker):
install the checksum-verified 0.4.3 package from `linux-deepvariant-6` or build
it from source. It is used when it and its weights are installed. The
[Docker alternative](deepvariant-arm64.md#docker-image) still needs a self-built
image; no ARM64 image is published. That image must already exist and pass
native engine/image checks.
Only DeepVariant's default WGS model is enabled: other models, `--wes`,
`--pacbio`, `--checkpoint` and `--gpu` remain unavailable.
The phase-2 explanation is shown for gated commands, version probes, selected
`tools check --tool` requests and missing optional tools in `tools check`.
Unavailable tools are marked missing, without an unusable installation hint.
Use bcftools for phase-1 variant calling.

Ultima alignment/realignment is outside phase 1 because flow-based duplicate
marking uses GATK. Explicit `--platform ultima` and automatically detected
Ultima read groups fail before alignment/reference/output preparation, even
when GATK is installed. GATK-free Ultima data transformations are unaffected.

GPU alignment/realignment also fails before preparing inputs or inspecting
Docker: the Parabricks image is not qualified natively on ARM64. Use the
native CPU aligners; x86 containers are not an ARM64 fallback.

SMNCopyNumberCaller, T1K and ExpansionHunter are not qualified as part of phase 1. Their existing platform restrictions are not a
promise of ARM64 support. Native GKL and DeepVariant are separate #236 phase-2
work; a Java JIT or an ARM TensorFlow package alone does not satisfy that gate.

CI runs the generated small-genome end-to-end suite on GitHub's native
`ubuntu-24.04-arm` runner. Full 30x exactness and performance acceptance require
native, appropriately sized machines and matched pinned inputs, references,
versions, fixed batch size, CPU/memory limits and local storage. Compare decoded
records, not compressed CRAM bytes or command-line provenance headers.

## Qualification status

Fresh Ubuntu 24.04 ARM installation, native unit tests and generated-genome
tests pass. Full public HG00096 MEM2 output (779,820,884 decoded records) and
bcftools calling (4,408,885 records, including all genotypes) exactly match the
same-source x64 control. Full BWA 30x output also exactly matches the x64
#189 golden: 779,820,884 ordered records and 370,846,991,252 decoded bytes,
including matching portable headers, flagstat and idxstats. Native small-genome
and complete-pair public pilots pass. Stock ARM MEM2 index
construction is 39.1% slower in the measured comparison. This one-time
reference-preparation cost is not an acceptance blocker. A bounded native
50 Mb indexing experiment found only a 1.1% median improvement from
Neoverse-N2 compiler flags, smaller than run variation; all five index
members remained byte-identical. Native profiling identified suffix-array
sorting/FM-index construction rather than NEON alignment or compression as
the hot path. No CPU-specific rebuild or unqualified sorting replacement is
enabled by default.

BWA took 20,980.295 seconds on ARM versus the historical x64 control's
26,380.628 seconds (20.47% faster). Both use 16 vCPU, 128 GiB and local NVMe;
ARM has 16 physical cores, x64 eight cores with SMT. This is explicitly a
historical full x64 comparison, not a fresh same-branch full benchmark.
Full MEM2 is 19.84% slower (within 20%); clean full bcftools calling is
30.61% faster. Regional pricing and core topology affect performance/USD.

See [PR #273](https://github.com/WGSExtract/wgsextract-cli/pull/273) and
[issue #236](https://github.com/WGSExtract/wgsextract-cli/issues/236) for measured
hardware, controls and qualification limits. Support here does not imply
that an untested ARM tool or x86-emulated executable is qualified.

The [native DeepVariant follow-up](deepvariant-arm64.md) separately qualifies
the original 1.10.0 WGS path: complete chr20 genotypes match, and all 7,709,239
whole-genome sites and PASS genotypes match. One filtered hom-reference no-call
and rare confidence/model-routing boundaries are disclosed with actual
probability evidence. Whole-genome wall time is 7.72% slower than the matched
16-vCPU x64 guest; this does not qualify other models or close the BWA gate.
