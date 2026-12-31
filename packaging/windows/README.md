# Native Windows tools

Bioconda builds its tools for Linux and macOS only. On Windows, Pixi installs
WGS Extract's own builds of them instead, made from these recipes:

| Package | Executables |
| --- | --- |
| htslib | bgzip, tabix, htsfile |
| samtools | samtools |
| bcftools | bcftools (no plugins) |
| bwa | bwa |
| bwa-mem2 | bwa-mem2 (picks the build for the CPU: SSE4.1 to AVX-512) |
| minimap2 | minimap2 |
| fastp | fastp |
| samblaster | samblaster |
| gkl (GATK environment only) | JNI DLLs and a resource-only sidecar jar |

These default packages use native Windows executables built with MSYS2's UCRT64 GCC and linked
statically, so it needs only Windows' own DLLs: no MSYS2, Cygwin or WSL on the
user's PC, and no Linux VM between the tools and the files. Each is a conda
package (`Library\bin\*.exe`) that `pixi.toml` pins by URL and SHA-256.

## Windows filename qualification

The default native-tool build step is `install_path_aware_exe` in
`recipes/env.sh`, backed by `native_paths.py`. The two MSVC-ABI aligner recipes
call the same Python step after installation. Python is a build-only dependency;
it is not added to these native packages' runtime dependencies.

The step merges UTF-8 `activeCodePage` and `longPathAware` into every embedded
manifest language, preserving existing execution-level and Segment Heap settings.
It checks that all code/data sections, their addresses and flags, and any overlay
are byte-identical before/after embedding. Only resource data and the necessary PE
size/checksum/resource-directory/section-table fields may change. Signed binaries
are not accepted for post-build resource editing.

| Package / executables | Previous path manifest | Build coverage |
| --- | --- | --- |
| htslib: bgzip, tabix, htsfile | Neither setting | Compression, indexing, format detection |
| samtools: samtools, samtools-mimalloc | Neither setting | BAM conversion, sorting, indexing; CRAM round trips and reference index lookup |
| bcftools | Neither setting; plugins are not built | VCF sorting, temporary files, indexing, decoded records |
| bwa | Neither setting | Index names/bytes and alignment records |
| bwa-mem2: dispatcher, SSE4.1, SSE4.2, AVX, AVX2, AVX512BW | Neither setting | Every binary's resources/code/data; runnable variants and dispatcher do real index/alignment checks |
| minimap2 | Neither setting | Index construction and alignment records |
| fastp | Neither setting | FASTQ input/output and report files |
| samblaster | Neither setting | SAM input/output records |
| wgse-bwa | Segment Heap only | Preserve heap setting; index/alignment path gate in its CI recipe |
| wgse-minimap2 | Neither setting | Index construction and alignment records |

Run the qualification on Windows 10 version 1903 or later (required for
`activeCodePage`), with Windows long paths (`LongPathsEnabled=1`) enabled by
an administrator. The manifest alone cannot enable long paths.

Each runnable tool is compared with its original ASCII-path control on generated
small inputs under ASCII, accented, non-Latin, over-300-character and
over-1100-character directories; BWA and BWA-MEM2 also get one over 4,200.
Index sidecars must appear beside their reference, not in the working directory;
BWA-family index bytes and SAM records must match the control exactly. The
dispatcher is also exercised from a long Unicode installation directory. The
package gate passes its native executable explicitly to Windows CreateProcess:
argv-only launch has a separate MAX_PATH module-name limit (#3004).

An unavailable CPU ISA is reported explicitly, for example
`not run: CPU/OS lacks AVX512BW`; its mandatory binary comparison still runs.
The x64 BWA-MEM2 recipe compiles a build-only helper with the dispatcher's
`__builtin_cpu_supports("avx512bw")` predicate, including OS-state support.
Qualification requires that helper for the BW variant; missing, failing or
invalid helper results fail the build rather than skipping runtime checks.
The helper is not shipped, and the runtime dispatcher is unchanged. At least
one current, hash-matched CPU variant and the dispatcher must actually pass their
runtime checks. Results are written under the build's `out/native-paths/`.

The path sweep also found application-level buffers that a manifest cannot fix.
The Windows BWA/BWA-MEM2 recipes use length-sized index filename storage; the
BWA patch is shared by the `wgse-bwa` recipe. Upstream's POSIX BWA-MEM2 dispatcher
is not built on Windows; the native Windows dispatcher grows its own path buffer.
BWA's shared-memory command is disabled by the Windows recipe. Other inspected
`strcpy`/`sprintf` sites in BWA and minimap2 use length-sized allocations; sequence
annotation/name buffers are not filesystem paths and were not changed.

For BWA and BWA-MEM2 the gate also builds an index under an explicit `-p` prefix,
requires every index file beside its reference and none in the working directory,
and checks that `mem` reads the `.alt` file. For the two BWA packages it runs
`aln`, `samse` and `sampe` (with and without `-P`), which build their own index
paths.

The same script checks `wgse-bwa` on Linux and macOS, without a manifest: folders
up to the system's path limit (4,095 bytes on Linux, 1,023 on macOS) must give the
control's indexes and records, and longer paths must be refused with an error, not
a crash. The Windows ARM64 BWA recipes run it as the x64 ones do.

The Windows HTSlib 1.25 recipes also replace fixed-size CRAM reference
path buffers. The samtools gate checks default and explicit FASTA indexes,
verifies the complete reference path in the CRAM header, and decodes without an
explicit reference argument.

**Known limits:** The samtools/BCF reheader and collate helpers retain bounded Windows temporary
path probes; those unqualified subcommands are not covered by the BAM/VCF gate.
The recorded source sweep is not a proof that every subcommand accepts every
Windows path. NTFS, live cloud placeholders and suspend/resume require separate
qualification.

Optional pipelines are separate. Released fastvep and vep-rs/cache-builder passed
accented, non-Latin and over-300-character database-build/annotation checks with
identical records despite lacking these manifest settings. The
[GLIMPSE2 recipe](../glimpse2/README.md) applies the shared manifests and checks
chunk records on ASCII, accented, non-Latin and long paths. The current released
GLIMPSE2 package is unchanged. GKL is JNI DLL/JAR code inside Java's process,
not an executable to which this manifest applies.
Python, Java, curl, Node, Go and other upstream-distributed tools are not rebuilt
by this step.

The locked `windows-tools-17` packages include the path manifests, the BWA and
BWA-MEM2 index filename changes, and the CRAM reference path patches.
Native qualification builds made with a private toolchain must record `pacman -Q`
and compare it with the release's `msys2-packages-used.txt`; they are not release
artifacts merely because their small-data checks pass.

## Porting

Unix tools assume what Windows doesn't give them. The recipes deal with:

- **32-bit `long`.** Windows is LLP64: `long` is 32 bits, so file offsets
  (`ftell`, `fseek`), counters and bit masks that use it overflow. A human BWA
  index (`.bwt`, 3 GB) made `bwa mem` fail at once with `[ftell] Invalid
  argument`, bwa-mem2's 32-bit popcount and mask bits kept it seeding forever,
  and fastp's read and base counts overflow on a 30x genome. Patches widen them.
- **Large transfers.** A single C++ stream write of the 6.4 GB human
  bwa-mem2 `.0123` index was truncated by exactly 4 GiB on Windows (#264).
  The recipe now chunks both C stdio and C++ stream transfers at 1 GiB,
  checks stream failures, and uses explicit 64-bit worker/length types.
  Its build tests real sparse-file offsets above 4 GiB, partial reads,
  chunk boundaries, and every tiny index file against Linux SHA-256 goldens.
- **Binary I/O.** Windows' C runtime rewrites `\n` as `\r\n` in text mode, and
  UCRT's `binmode.o` is empty. `compat/wgse_compat.c` makes all I/O binary
  before `main()`, so output matches Linux byte for byte.
- **Missing POSIX functions.** `compat/` supplies the drand48 family (POSIX's
  exact generator, so BWA's random choices match Linux), `getrusage`, `times`,
  anonymous and read-only file-backed `mmap`, `pread`/`pwrite` and `getline`. The header is
  force-included (`-include wgse_compat.h`) and the object linked into each tool.
  `pread`/`pwrite` reopen the disk file with the requested access and use an
  independent handle, so sequential I/O on the descriptor keeps its position.
  This requires compatible file sharing; an exclusive open returns `EACCES`
  rather than moving the descriptor's cursor. `pwrite` honors the supplied
  offset on CRT append descriptors with write access, but rejects native
  append-only handles.
  Windows ARM64 uses the same object with its MSVC-ABI adapters in
  `compat/msvc-arm64/`. The x64 clang-cl aligners use the adapters in
  `native/windows/`; those supply a different `getopt` and `gettimeofday`
  implementation from the ARM64 recipes.
- **No `fork`/`exec`.** bwa and bwa-mem2 lose their `< command` input pipes and
  `bwa shm`; bwa-mem2's launcher starts its CPU-specific build as a child
  process and waits for it, since Windows' `execv` returns immediately.

Each tool's output was compared with the Linux Bioconda build on the same
input, using real reads against the full hs38DH reference: bwa, minimap2,
samblaster, fastp, and the `reads align`, `call small`, `reads convert --to fastq` and `microarray`
workflows give identical results. bwa-mem2 alignment equivalence was verified
with the chr20 reference. Its `windows-tools-8` package (`2.3-wgse_2`) also
passed the separate native Windows/Linux full-human index gate: all five
files' sizes and SHA-256 hashes match for the 3,217,346,917-base GRCh38
reference, including the 6,434,693,834-byte `.0123` file. See
[#264](https://github.com/WGSExtract/wgsextract-cli/issues/264) for the reference
and complete hash manifest. Tiny tests alone do not establish full-human parity.
Complete verified Linux-built indexes remain usable.

The native BWA build also batches independent suffix-array lookups to overlap
memory reads through the large human index. It retains the original seed
selection and chaining order, reusing one scratch vector per worker. Its native
test compares every position with the scalar lookup across sampling intervals,
input orders and batch boundaries. The full-reference alignment benchmarks use
the same thread and sort-memory settings and verify identical decoded output.

The BWA recipe also reuses `native/bwa`'s exact seed-extension kernel. It runs
eight 16-bit cells at once using SSE2, retaining upstream's implementation for
unsupported scoring ranges. Windows PE/COFF does not use the Linux ELF build's
AVX2 IFUNC resolver; the existing x86-64-v2 requirement is unchanged. The recipe
compares every output field with upstream across 200,000 randomized extensions.

samblaster has a stream-owned 64-KiB reader that locates newlines in bulk,
instead of calling the UCRT reader for every byte. It preserves record order,
long records and final unterminated lines. File and pipe tests compare it with
the original reader, including an exact buffer-ending newline. The general
POSIX `getline` shim is unchanged.

The HTS builds (htslib, samtools and bcftools) reduce CRAM decoding overhead by
copying stop-terminated byte arrays in bounded chunks and packing common BAM
bases with SSSE3. Unusual bases retain the scalar conversion. A thread-safe
cache reuses malloc-compatible CRAM buffers instead of repeatedly returning
their pages to Windows. It retains at most 16 MiB across 16 buffers, accepts
buffers from 64 KiB to 8 MiB, and limits excess capacity to 12.5% when reusing
one. Each build runs codec and sequence equivalence tests plus concurrent
compressed-block, allocation-boundary and error-recovery checks.

bcftools also copies a single input's pileup in bulk when there is exactly one
output sample. Multiple inputs or samples keep the original grouping path.
Its build compares both paths with the upstream implementation across growth
boundaries, empty/repeated calls, and read-group sample selection.

HTS tools also use link-time optimization and inline memory operations. These
flags retain the existing x86-64-v2 CPU requirement and floating-point rules;
other tool recipes keep their own compiler settings.

bcftools additionally links mimalloc 3.6.1 statically. Link-time wrappers cover
both direct and dllimport allocation calls, including `_msize` capacity queries
used by the CRAM buffer cache. UCRT-owned pointers, such as those returned from
inside `_strdup`, retain their original free/realloc/size-query path. No UCRT
DLL is patched and no allocator DLL is installed or injected. The build tests
concurrent ownership transfers, real CRAM codecs and single/multisample and
empty-input variant calls against an otherwise identical UCRT build.
samtools additionally ships `samtools-mimalloc.exe`, using the same guarded
static bridge. Its system `samtools.exe` remains unchanged. The build compares
exact decoded CRAM 3.1 records and verifies allocator activation in only the
candidate. `reads convert --to cram --cram-version 3.1` with a local reference selects the
matching validated variant under `mimalloc = "auto"`; `--mimalloc off` uses the
system build. The CLI never installs or downloads a variant at runtime.
Missing, broken or version-mismatched variants retain the system allocator.
The manifest records `samtools_allocator`. Other samtools workloads and the
compatibility-default CRAM 3.0 are unchanged; only standalone CRAM 3.1 encoding
passed the [Windows measurement gate](https://github.com/WGSExtract/wgsextract-cli/issues/1123)
and whole-genome confirmation. Apple Silicon bcftools injection is unchanged.

**Release status:** All default and shared Windows x86-64 tool pins, the GKL
pin for GATK, and the bcftools and htslib pins for PharmCAT use
[`windows-tools-17`](https://github.com/WGSExtract/wgsextract-cli/releases/tag/windows-tools-17).
See [the Windows performance track](https://github.com/WGSExtract/wgsextract-cli/issues/673)
for the matched-machine benchmarks and record hashes.

## Building

### Experimental wgse-bwa-mem3

Use `rattler-build build --experimental --recipe-dir packaging/windows/recipes/bwa-mem3 --target-platform win-64 --output-dir out/conda`
with the MSYS2 UCRT64 packages above. For native ARM64, use
`packaging/windows-arm64/recipes/bwa-mem3` and `--target-platform win-arm64`
with the [ARM64 toolchain](../windows-arm64/README.md). Both recipes need
Git for the compact source patches. The ARM64 build uses clang-cl, either
with Visual Studio or with Ninja and lld-link; both need the ARM64 C++ tools
from Visual Studio.

The package installs `wgse-bwa-mem3` and `wgse-bwa-mem3-compact`. Each x64
launcher checks for AVX2 before loading its adjacent `.engine.dll`. The
recipe disassembles both launchers to check that their startup code runs
without AVX. The stock mapper dispatches AVX2 or AVX-512BW kernels on x64
and NEON kernels on ARM64.
The Windows builds accept files and standard input, not POSIX pipes,
network URLs or the `shm` command. The recipe runs both mappers under a
900 MiB process limit. It checks that the index files on Unicode paths longer
than 4,200 characters sit beside the reference and match the short-path
index byte for byte. It also checks reference-start coordinates and index
replacement on the long path, parallel loading on a short path, and 256
ordered SAM records, including rescued mates. The expected record digests
come from macOS ARM64 bwa-mem3; the two compatibility digests also match
BWA 0.7.19-r1273 and BWA-MEM2 2.3 on the same inputs. To repeat the
comparison, run
`python packaging/windows/tests/mem3_records.py /path/to/wgse-bwa-mem3 out/mem3-records`
with the macOS CPU build of `wgse-bwa-mem3` 0.4.2. Compact supports only
`--compat=bwa-mem`.

To build and test only these candidates on hosted runners, dispatch the
workflows against the branch under test:

```sh
gh workflow run windows_tools.yml --ref <branch> -f bwa_mem3_only=true
gh workflow run windows_arm64.yml --ref <branch> -f bwa_mem3_only=true
```

Download `candidate-windows-bwa-mem3` (x64) or
`windows-arm64-qualification-bwa-mem3` (ARM64) for the package and its
`SHA256SUMS` file. From the folder containing that file, run
`shasum -a 256 -c SHA256SUMS` on macOS or `sha256sum -c SHA256SUMS` on Linux.
The x64 artifact also includes the MSYS2 package versions used by the build.
These are build artifacts, not releases or default Pixi pins. The checksums
identify the packages from one run; they do not assert that builds on updated
runner images are byte-identical.

### wgse-bwa (Windows x86-64)

`wgse-bwa` is built from a separate recipe. The default win-64 Pixi environment
pins `wgse-bwa` from `windows-tools-17`. The Windows build enables Segment Heap.
It uses the MSVC ABI: clang-cl compiles BWA's GNU-style C
extensions, nvcc uses Visual Studio 2022 `cl.exe` for its host code, and
lld-link links the executable. It does not use MSYS2. CUDA 13.5 and the
static CUDA runtime are build-time conda-forge packages, installed in the
isolated build environment rather than system-wide on the runner. The
Windows build includes native SM 120 code for desktop Blackwell, retains
Turing through Hopper machine code, and ships compute 90 PTX for other
newer GPUs. The Linux recipe continues to use CUDA 12.9 and its existing targets.

Install Git for Windows (for Bash during tests) and Visual Studio 2022
Build Tools with the x64 C++ tools and Windows SDK, then build from the root:

```powershell
pixi exec --spec rattler-build==0.77.0 rattler-build build --experimental --no-build-id `
    --recipe packaging/windows/recipes/wgse-bwa --channel conda-forge `
    --output-dir out/conda --target-platform win-64
```

The build tests CPU alignment with CUDA disabled, then packages the release
executable and checks its capabilities. The package installs and runs on the
CPU without an NVIDIA driver. Only the optional CUDA backend requires a
supported NVIDIA GPU and driver; no CUDA Toolkit installation is needed.
[Windows alignment](../../docs/windows.md#wgse-bwa-and-optional-nvidia-cuda)
documents automatic CUDA selection, how to force CPU, and how to override
the packaged build.

### wgse-minimap2 (Windows x86-64)

The `wgse-minimap2` recipe uses the same clang-cl, VS 2022 and
CUDA 13.5 toolchain as `wgse-bwa`. The GPU is not needed to build, install or
use its CPU backend. Build it by replacing `wgse-bwa` with `wgse-minimap2`
in the `rattler-build` command above. The default win-64 Pixi environment
pins `wgse-minimap2` from `windows-tools-17`.
See [Windows alignment](../../docs/windows.md#wgse-minimap2-for-long-reads).

### GATK kernels

GKL is a separate Windows-only dependency of the `gatk` feature. Its
`Library/share/gkl/gkl-native-wgse.jar` adds statically linked GKL 0.8.11 utils
and serial/OpenMP AVX PairHMM plus AVX2 Smith-Waterman DLLs to the unchanged
GATK 4.6.2.0 jar. OpenMP workers enable FTZ/DAZ and restore their prior MXCSR.
The CLI rejects an older sidecar missing the new kernels and gives explicit
installer/Pixi repair instructions. The CLI invokes
the environment's Java 17 with an explicit classpath and the upstream
launcher's JVM options; `java -jar` would ignore the sidecar.
Native compression is still deferred. The caller warns about Java compression
and potential numerical variation. The dedicated hosted Windows CI gate requires
actual utils/AVX OpenMP PairHMM/AVX2 SW loading, a correct tiny-region genotype,
and the matched-ISA JNI parity probe, never Java kernel fallback.
Linux/macOS GATK invocation is unchanged.

The recipe gate above builds and tests a new package. The separate
[GATK native Windows smoke](../../.github/workflows/gatk_windows.yml) job runs
on pull requests and main pushes using the **locked, released package**. It
requires native kernels and complete tiny-VCF body parity against the stock
Linux AVX2 oracle in `tests/fixtures/gatk-linux-avx2/` (source/version/ISA/hash
provenance included), plus the native JNI parity probe. Its input is generated
locally: a 3-kb reference and 380 reads, with no genome downloads or native
compilation. Logs, decoded records and numeric/unit diagnostics are uploaded
even on failure. Neither gate waives the matched-ISA full-chr20 release check.

GKL pins belong in `[feature.gatk.target.win-64.dependencies]`, not the default
Windows-tools block. The GKL source license is MIT with BSD-3-Clause exceptions. Static GCC runtimes
use GPL-3.0-or-later with the GCC runtime exception; the sidecar and conda
package preserve their notices. MSYS2's GCC16 makes `libgomp` a separate
optional build package, explicitly listed in the build toolchain.

To investigate a hosted GKL build failure without rebuilding the other tools,
dispatch the GKL workflow with the Windows Tools build profile:

```sh
gh workflow run gkl_windows.yml --ref <branch> -f windows_tools_profile=true
```

This uses the Windows Tools MSYS2 packages, compiler cache and rattler-build
flags for the GKL recipe alone. The JNI and HaplotypeCaller checks still run.
Leave the profile off for the standard release preflight.

### Tool release

The [Windows Tools](../../.github/workflows/windows_tools.yml) workflow
qualifies `bwa-mem3` separately on pull requests and manual runs without
a release tag. Its candidate artifact stays out of releases and `pin.py`
skips it. To release the default set, run the workflow with a new
`release_tag` (`windows-tools-<n>`), then pin it:

```sh
python packaging/windows/pin.py windows-tools-<n>
pixi lock
```

**Partial default-tool releases:** never use `pin.py`, which replaces that entire pin block
with the release's assets and would remove the other tools. Update only the
selected URL/SHA-256 entries by hand, then run `pixi lock`, preserving all
other pins. `windows-tools-5` contains only htslib, samtools and bcftools;
the other five tools remain pinned to their prior releases.

To build the MSYS2 recipes on a Windows PC, install [MSYS2](https://www.msys2.org) and the
packages in [msys2-packages.txt](msys2-packages.txt) (from an MSYS2 shell:
`grep -v '^#' msys2-packages.txt | xargs pacman -S --needed`), then from the
repository root:

```powershell
$env:MSYS2_ROOT = "C:\msys64"   # where MSYS2 is
$env:PATH = "$env:MSYS2_ROOT\ucrt64\bin;$env:MSYS2_ROOT\usr\bin;$env:PATH"
$recipes = Get-ChildItem packaging/windows/recipes -Directory |
    Where-Object { $_.Name -notin 'wgse-bwa', 'wgse-minimap2', 'wgse-deepvariant', 'bwa-mem3' } |
    ForEach-Object { '--recipe'; $_.FullName }
pixi exec --spec rattler-build==0.77.0 rattler-build build --experimental `
    @recipes --output-dir out/conda --target-platform win-64
```

Shared upstream archive URLs, SHA-256 checksums and versions live in
[`upstream.yaml`](upstream.yaml). The pinned rattler-build uses `--experimental`
to load that file relative to each recipe. The `hts_125` group serves the
Windows HTS recipes and GLIMPSE2.
The unused 1.24 patches stay until the 1.25 packages are published and pinned.

An MSYS2 recipe is `recipe.yaml` (source, patches, tests)
plus `build.sh`, which sources [recipes/env.sh](recipes/env.sh) for the shared
flags. `wgse-bwa` and `wgse-minimap2` instead use `build.cmd`. To change a patch, unpack the source
into a git repository, apply the patch, edit, and regenerate it with `git diff`
(some upstream files are CRLF; `.gitattributes` keeps patches byte-exact).
