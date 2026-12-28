# Windows

WGS Extract CLI runs natively on Windows the same way it runs on macOS and
Linux: Pixi installs Python, the CLI and the external tools into the project's
environment, and the CLI runs every tool from there. There is no WSL, MSYS2 or
other Unix layer to set up, and tools read and write your Windows files
directly.

## Installing

Run `install_windows.bat` from PowerShell or a command prompt, in the folder
you downloaded the CLI to (or alone, in an empty folder: it then downloads the
latest release there first). It installs Pixi for your user if it is missing,
installs the Pixi environment and checks the tools with `wgsextract tools check`.

The installer retries if Pixi rejects a downloaded Conda package because of a
ZIP or digest error. Each attempt uses the same lockfile and pinned digests.
New installations use Pixi 0.84.1 and start a fresh setup cache, which later
upgrades can reuse. If setup finds an older supported Pixi version, it keeps
downloads separate by lockfile so it can't mistake an older package with the
same filename for the newly pinned package.

The standalone download verifies the source ZIP before extracting it. If the
installer is killed or Windows restarts during source publication, rerun it in
the same folder with the same archive or release selection. Leave
`.wgse-bootstrap` in place so the installer can resume
without downloading the ZIP again. If a destination has been replaced or
already holds an unrelated file, the installer stops and names the conflict
instead of overwriting it.

For standalone source publication, use a local NTFS or ReFS folder outside
OneDrive or other synced or redirected locations. In other locations, verify
and extract the source ZIP yourself before running the installer from the
extracted directory.

If Pixi was installed for the first time, close and reopen PowerShell or the
command prompt before running `pixi`, so the new window picks up the updated
user PATH.

```bat
.\install_windows.bat
pixi run wgsextract --help
```

Run `pixi run wgsextract` from the install folder with the published v0.16.1
installer. The current source installer adds a user-scope `wgsextract.cmd`
launcher beside `install_windows.bat`; this installer feature is unreleased and
is not present in the v0.16.1 installer. With the current source installer,
you can run `.\wgsextract.cmd` from PowerShell or add that folder to your user
`PATH` and run `wgsextract` from any directory.

To use that installer without Git, download `install_windows.bat` alone from
[`main`](https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install_windows.bat)
into an empty local folder and run it directly. It still installs the latest
published CLI release by default. Downloading the installer from a release ZIP
instead gives you that release's installer behavior.

The folder can be on another drive (`D:\WGSE`) or in a path with spaces,
parentheses or `&` in it. Pixi goes in `%USERPROFILE%\.pixi`, or under
`PIXI_HOME` if you have set Pixi's own `PIXI_HOME`; the installers and the CLI
look for it there even when it is not on PATH.

`uninstall_windows.bat` removes this project's Pixi environments from the
location recorded at install time, removes its installer-created cache,
and clears old runtime settings from `config.toml`. It keeps a pre-existing
cache and other projects' environments, including in custom locations set by
`PIXI_CACHE_DIR` or `PIXI_PROJECT_ENVIRONMENT_DIR`. `--remove-prerequisites`
can also remove Pixi installed by this script. If Pixi shares its `bin`
directory with other tools, the uninstaller keeps the directory and its
`PATH` entry. It also removes this install's
[shared cached data](installation.md), but not the source folder.
Installers before this one set up MSYS2 (by default at `C:\msys64`) for their
tools. Nothing uses it now; `uninstall_windows.bat --remove-msys2` removes it if
you have no other use for it.

### Installing for every user of the computer

From PowerShell opened with **Run as administrator**, in the downloaded and
unpacked CLI folder (a release ZIP or a clone):

```bat
.\install_windows.bat --scope machine
```

This installs the CLI like other Windows programs, for every user:

| What | Where | Who can change it |
| --- | --- | --- |
| The CLI, with `bin\wgsextract.cmd` on every user's PATH | `%ProgramFiles%\WGSExtract\CLI` | administrators |
| WGS Extract's own Pixi | `%ProgramFiles%\WGSExtract\pixi\bin\pixi.exe` | administrators |
| Its Pixi environments, their download cache, and `jartools\` | `%ProgramData%\WGSExtract\pixi`, `%ProgramData%\WGSExtract\jartools` | administrators |
| The computer's default settings | `%ProgramData%\WGSExtract\config.toml` | administrators |
| The shared reference library | `%ProgramData%\WGSExtract\reference`, `%ProgramData%\WGSExtract\genomes` | every user |
| Each user's own settings and My Genomes | `%USERPROFILE%\wgs-extract` | that user |
| Each user's run records, job history and working copies | `%LOCALAPPDATA%\WGSExtract\wgsextract-cli\state` | that user |

Open a new terminal afterwards and run `wgsextract --help` from any folder.
A user's own `config.toml` overrides any of the computer's default settings.
The installer leaves your own Pixi (`%USERPROFILE%\.pixi`, `PIXI_HOME`) and
PATH alone, and the CLI never changes its Pixi environments while it runs:
update them by running the installer again as an administrator. Add
`--enable-long-paths` to also turn on Windows long paths (`LongPathsEnabled`)
for programs that support them; the install itself keeps its paths short.

The tools from `windows-tools-17` open files and folders with accented and
non-Latin names on Windows 10 version 1903 or later, without changing any
setting. Paths of 260 characters or more also need an administrator to enable
Windows long paths (`LongPathsEnabled`). Keep installation and CRAM reference
paths short.

Older Windows Tools packages can fail on these names. The CLI warns before
running a tool that cannot open a path. What the command reports about that
file may be wrong or missing, even if the command finishes. Copy or rename the
input to a short path with plain English letters. For a new output, choose a
short name and folder instead.

If Windows would substitute a different existing file, the CLI stops the tool
to avoid reading or overwriting the wrong file. Two names for the same file
are allowed. Check the index too: a hard link to a BAM does not link its index.
Use full paths for outputs. The CLI checks a relative name only if it names an
existing file in the tool's working folder, not a new relative output.

To remove it, run `uninstall_windows.bat --scope machine` from an
administrator's PowerShell (from `%ProgramFiles%\WGSExtract\CLI`,
`--scope machine` is chosen for you). It stops programs running from the
install, then removes the program folder, WGS Extract's Pixi, its environments
and cache, `jartools\` and the PATH entry. It keeps the computer's
`config.toml` unless you add `--remove-config`, and the shared reference
library unless you add `--remove-shared-data`. Each user's own settings, My
Genomes, run records and cached data (`.cache\wgsextract` in the user's folder)
stay, and so does the long paths setting, which other programs may rely on. `--dry-run` lists what it would remove and keep.

Without `--scope machine` (or with `--scope user`) the installer works as
described above, for your user only, and needs no administrator.

### When Windows blocks an installed tool

Smart App Control or App Control for Business (WDAC) can block an executable
even though Pixi installed it. The full `wgsextract tools check` starts each tool
to check that it runs; `tools check --tool NAME` only locates it. If Windows
blocks the `wgsextract.exe` launcher itself, run the check through Python
with `pixi run python -m wgsextract_cli tools check`.

Use a signed build that your policy allows or ask your administrator for an
approved build. Paired alignment uses `samtools markdup` when Windows blocks
the optional `samblaster`. If Windows blocks BWA-MEM2's CPU-specific executable,
you can explicitly select `--aligner bwa` if BWA is allowed. BWA can produce
different alignment records from BWA-MEM2.

## Work folders and Microsoft Defender

On Windows 11, if your security policy allows it, prefer a trusted **Dev
Drive** with Defender performance mode for WGS Extract's working files. Point
`--tmp-dir` and `--outdir` at dedicated folders on that drive. Create the
temp folder before running the command. Keep real-time protection on. Check
**Windows Security → Virus & threat protection → Manage settings → See
volumes** to confirm that performance mode is on for the drive. An ordinary
ReFS volume is not necessarily a Dev Drive.

Microsoft's [Dev Drive setup guide](https://learn.microsoft.com/en-us/windows/dev-drive/)
says that Dev Drive “builds on ReFS technology to employ targeted file system
optimizations”. The [Defender performance mode guide](https://learn.microsoft.com/en-us/defender-endpoint/microsoft-defender-endpoint-antivirus-performance-mode)
explains that it works by “deferring security scans until after the open file
operation has completed”. Files are still scanned, but malware may be
detected later than with synchronous scanning. Performance mode does not
change Defender scanning on your NTFS system drive.

If you cannot use a Dev Drive, leave NTFS scanning on by default. An
administrator can make a [folder exclusion](https://learn.microsoft.com/en-us/defender-endpoint/microsoft-defender-antivirus-exclusions-configure)
if measurement shows a worthwhile benefit and policy permits it. **A folder
exclusion skips Defender Antivirus scans**, so malware there may go
undetected. If you use this option, limit it to one dedicated scratch folder,
use only trusted inputs there, and remove the exclusion as soon as the job
finishes. Never exclude a whole drive, Downloads, a shared folder or the
tool installation. WGS Extract never changes Defender settings.

### One Windows benchmark

In November 2026 we ran WGS Extract 0.8.9 on native Windows 11
(build 26300.9974, Ryzen 9 9900X3D, 62 GiB RAM) with a 12-core,
24 GiB job limit. We tested three setups:

- **A:** NTFS, standard real-time scanning.
- **B:** The same NTFS folder, with a temporary folder exclusion.
- **C:** A trusted ReFS Dev Drive in a VHDX on the same SSD, with Defender
  performance mode.

We ran A/B/C and then C/B/A. Each run copied 9.65 GB from common sources
on C: and D: to the test volume, a separate timing. With inputs, work
files and outputs on that volume, we aligned 5 million HG002 pairs
against hs38 using the default CPU BWA, called SNPs in the first 5 Mb of
chr20 from a separate small BAM, and annotated the chr20 GIAB truth VCF
against offline ClinVar.
Every run started with fresh copies and outputs. We repeated the ClinVar
timings with an empty normalization cache on the test volume for every
run. We did not flush the Windows file cache.

Values are medians (min–max) over two repeats. Peak working set is the
sampled total for the command's process tree.

| Workload | Setup | Wall time (s) | MsMpEng CPU (s) | Peak working set (GiB) |
| --- | --- | ---: | ---: | ---: |
| Copy inputs | A | 2.95 (2.92–2.98) | 1.99 (1.48–2.50) | 0.027 (0.027–0.027) |
| Copy inputs | B | 2.83 (2.57–3.10) | 3.05 (0.09–6.00) | 0.027 (0.027–0.027) |
| Copy inputs | C | 3.54 (2.96–4.12) | 2.46 (1.44–3.48) | 0.027 (0.027–0.027) |
| Align | A | 262.25 (256.50–267.99) | 244.33 (178.50–310.16) | 10.045 (10.041–10.049) |
| Align | B | 255.23 (252.23–258.23) | 258.35 (244.67–272.03) | 10.043 (10.038–10.049) |
| Align | C | 261.00 (259.20–262.81) | 252.49 (143.30–361.69) | 10.052 (10.045–10.058) |
| SNP calling | A | 1.73 (1.66–1.79) | 1.50 (0.38–2.63) | 0.157 (0.157–0.157) |
| SNP calling | B | 1.76 (1.65–1.88) | 1.52 (1.13–1.91) | 0.158 (0.157–0.158) |
| SNP calling | C | 1.79 (1.77–1.80) | 1.86 (0.80–2.92) | 0.158 (0.158–0.159) |
| ClinVar | A | 152.74 (150.84–154.64) | 98.99 (92.03–105.95) | 0.726 (0.726–0.726) |
| ClinVar | B | 149.58 (144.00–155.16) | 99.39 (60.14–138.64) | 0.726 (0.726–0.727) |
| ClinVar | C | 169.10 (167.68–170.53) | 229.80 (160.75–298.84) | 0.726 (0.726–0.726) |

`MsMpEng` CPU time is for the whole host, not just this job, and
asynchronous scans can continue after a timed command finishes. Before
each timed command, the shared host's total CPU use ranged from 4.5%
to 43.1%. With the NTFS exclusion, median alignment and ClinVar times
were about 3% and 2% lower, respectively, but both sets of ranges
overlap; SNP calling was about the same. The Dev Drive was about 11%
slower for ClinVar in this test. That comparison also changes the
filesystem and adds a virtual disk layer, so it cannot isolate Defender
overhead. These short runs are not a reason to turn off scanning or a
prediction for whole-genome jobs.

## Qualifying a whole genome on your own PC

The [30x qualification script](../scripts/qualify_30x.ps1) runs public GIAB
HG002 data through chr22 extraction, BWA realignment and SNP/indel calling,
then repeats processing on the whole genome. Before calling variants it declares
HG002's known Male sex with `library facts set --input <aligned.bam> --sex Male` in
both phases and uses GRCh38 ploidy; the chr22 slice cannot infer sex from
coverage. Use native x64 Windows and
PowerShell 7.2 or newer (`pwsh`). Install the CLI as above first; the script
checks dependencies and does not install or upgrade software.

Allow **400 GiB of free space on a local SSD** and **48 GiB RAM minimum
(64 GiB recommended, with 40 GiB available)**. This conservative disk budget
allows for a 100+ GB input, reference/indexes, both sets of outputs and temporary
files. Existing files from the same run count toward the budget on resume.
In the earlier qualification, chr22 extraction took 46 seconds and used
4.2 GiB of system memory. That measures extraction only, not chr22 processing.
The older full-genome baseline took about **14.4 hours on 16 vCPUs** and peaked
at 35.8 GiB; allow longer for downloads, indexing or a slower PC.

From your installed CLI folder, use a dedicated workspace on your chosen drive:

```powershell
pwsh -NoProfile -File .\scripts\qualify_30x.ps1 -Root D:\wgse-30x -DryRun
pwsh -NoProfile -File .\scripts\qualify_30x.ps1 -Root D:\wgse-30x -Download
```

`-Download` permits only the documented public inputs: HG002 BAM/BAI from
Google's `brain-genomics-public` bucket, the reference bootstrap archive from
GitHub releases, and `hs38` from the CLI reference catalog's public mirrors.
The script prints these sources before work starts. Without `-Download`,
missing preparation steps stop with instructions to opt in. Processing runs
locally; the script does not upload data or send results anywhere.

`-Root` defaults to `$HOME\wgse-30x`; `-Threads` defaults to your logical CPU
count. Use `-InstallDir` if you run outside your installed CLI folder.
Select `-Phase prepare`, `-Phase slice` or `-Phase full` to run in stages;
the default `all` runs them in order and requires a passing slice before full
processing. Preparation downloads the whole BAM before making the slice.
Close other workloads, keep the PC awake, and leave the PowerShell window open.
After interruption, repeat the same command: completed steps remain skipped
and curl resumes partial downloads. The CLI's realignment checkpoints resume
an interrupted realignment.

To select a version, install the desired release with `install_windows.bat`
in that release's folder first. `-Version 0.9.0` checks the installed version;
`-Commit <40-character SHA>` checks an existing Git checkout (and requires Git).
Neither option downloads source or changes your installation. Keep the same
script, installation, root and thread count when resuming; choose a fresh
root to compare versions. Do not edit the workspace's generated `config.toml`
or delete completed outputs.

Attach `evidence\summary.md` and `evidence.zip` from the workspace to
[#1024 (Windows 30x qualification)](https://github.com/WGSExtract/wgsextract-cli/issues/1024).
The summary includes wall times, sampled process-tree and whole-system memory
peaks, alignment/VCF record counts, CPU/RAM and disk details. The zip contains
logs, installation manifests and summaries, including failed steps. Each retry
keeps its own logs and measurements under `evidence\attempts`; summary wall
times sum all attempts and peaks take the maximum, so checkpoint reuse does
not hide earlier work. Time between retries is excluded. It excludes
BAM/VCF/FASTQ files. Review it for local paths and machine details before posting.
Failures print the evidence location and return a nonzero exit code.

## Where the tools come from

Bioconda publishes no Windows packages, so WGS Extract builds its own:
samtools, bcftools and htslib's bgzip, tabix and htsfile, BWA, bwa-mem2,
minimap2, fastp and samblaster are compiled from their upstream releases with
MinGW-w64 (UCRT), linked statically so each `.exe` needs only Windows' own DLLs,
and packaged as conda packages that `pixi.toml` pins by URL and SHA-256. The
recipes, patches and build instructions are in
[packaging/windows/README.md](../packaging/windows/README.md).

Java tools (GATK, FastQC, Haplogrep 3, haplocheck) come from conda-forge,
Bioconda's platform-independent packages and PyPI as on the other platforms.
Y-DNA analysis is native Yleaf-derived Python code; its checksum-pinned tables
download on demand into the configured reference library, not the app bundle.
The GATK environment also includes the native Windows GKL sidecar described
below.
haplocheck 1.3.3 can't load its HTML report template on Windows, so
`lineage mt --contamination` writes only its text reports there
and warns `haplocheck_no_html`.
`tools check` lists what isn't available on Windows (for example Ensembl VEP,
Delly and FreeBayes).

Variant effect prediction runs on Windows with vep-rs, the default VEP
engine everywhere: install its environment
(`pixi install --locked -e vep-rs`), build its cache with
`wgsextract data get vep`, and annotate with `wgsextract annotate vep`. Ensembl
VEP (`--engine ensembl`) isn't available on Windows. See
[VEP engines](vep-engines.md).

Local paths passed to Java tools use native Windows separators, including
references, inputs, outputs, interval files and temporary directories. You can
still enter paths such as `R:/data/sample.bam`; the CLI converts them before
launching Java so GATK does not mistake `R:` for a URI provider. Explicit URIs
are preserved.

Commands needing pyBigWig (bigWig-backed `annotate phylop`, `annotate gerp` and their
reference downloads), Ensembl VEP (`--engine ensembl`; the default vep-rs works), Delly,
FreeBayes, Cyrius, SMNCopyNumberCaller, ExpansionHunter, VerifyBamID2
(`qc contamination`), somalier (`ancestry relate`) or PacBio tools are not supported
on Windows. They fail
before processing inputs or creating output folders, naming the unavailable
tool. `health hla` (T1K) runs natively on Windows x64 via the optional `t1k`
environment (`pixi install -e t1k`). PhyloP TSV/VCF resources remain supported. Parabricks `--gpu` modes
require Linux with an NVIDIA GPU. DeepVariant needs the optional package
described next.

### DeepVariant on Windows x64

`call small --caller deepvariant` can run DeepVariant 1.10.0 natively on the
CPU of a Windows x64 computer, without Docker, WSL or TensorFlow. It uses the
optional `wgse-deepvariant` package, which WGS Extract never installs by
itself. **The Windows package has not been released yet.** Until it is, build
it from the [recipe](../packaging/windows/recipes/wgse-deepvariant/recipe.yaml)
([instructions](../native/deepvariant/README.md#windows-x64-cpu)).

It calls Illumina-style short-read whole genomes (the WGS model) on the CPU
only. ONT, PacBio, exome and Ultima reads, your own checkpoints and `--gpu`
are refused; use DeepVariant on Linux, for example under WSL2, for those.
Reads detected as ONT or PacBio are refused even without an option.
Windows ARM64 isn't supported.

1. Install the package in a folder of its own. Save this as `pixi.toml` there,
   beside the package, and run `pixi install`:

   ```toml
   [workspace]
   name = "wgse-deepvariant"
   channels = ["conda-forge"]
   platforms = ["win-64"]

   [dependencies]
   wgse-deepvariant = { path = "./wgse-deepvariant-0.4.1-win64_cpu_wgse_0.conda" }
   ```

   Then add that folder's `.pixi\envs\default\Library\bin` to your `PATH`.
2. Download Google's WGS model (90 MB) from Google. In PowerShell:

   ```powershell
   mkdir google-model; cd google-model
   $google = "https://storage.googleapis.com/deepvariant/models/DeepVariant/1.10.0"
   curl.exe -fO "$google/savedmodels/deepvariant.wgs.savedmodel/variables/variables.index"
   curl.exe -fO "$google/savedmodels/deepvariant.wgs.savedmodel/variables/variables.data-00000-of-00001"
   curl.exe -fO "$google/smallmodels/deepvariant.wgs.smallmodel/model.keras"
   cd ..
   ```

3. Convert it on your computer. This takes seconds and works offline:

   ```powershell
   wgsextract tools model deepvariant --source google-model --output deepvariant-weights
   ```

   The command checks the SHA-256 of all three downloads before converting
   them and of every converted file afterwards. WGS Extract doesn't pass on
   converted weights for Windows.
4. Set `deepvariant_weights` in `config.toml` to the new folder, in single
   quotes so that backslashes are kept:

   ```toml
   deepvariant_weights = 'D:\genomes\deepvariant-weights'
   ```

Keep the reads, the reference and the output folder in paths with plain Latin
letters for now. Spaces work, but the currently released Windows samtools
can't open paths with other characters.

`wgsextract tools ready -- call small --caller deepvariant --input sample.bam`
checks the package and the weights. Without the package, or with
`deepvariant_native = "off"`, DeepVariant is refused before any work starts.

### Experimental Clair3 inference on Windows x64

`call clair3-onnx` runs the Clair3 neural network on precomputed tensors with
ONNX Runtime CPU. It does not take a BAM or produce a VCF. Clair3's CFFI
pileup and full-alignment tensor generation, phasing, and the complete caller
still need Linux or WSL.

Install the optional runtime yourself with `pixi install --locked -e onnx`.
Then use graphs exported locally on Linux x64 from the pinned Clair3
checkpoints. See [Clair3 split inference](ont.md#clair3-split-inference) for
the export command and tensor formats. Neither command installs software,
downloads checkpoints, or uploads sample data.

## PharmCAT on native Windows

`health pgx` runs natively. The `pharmcat` Pixi environment supplies Python,
conda-forge's Java 17 and the same Windows Tools bcftools/htslib builds as the
default environment; PharmCAT itself is its pipeline release, extracted as on
the other platforms (see `health pgx`). The CLI runs the pipeline's Python
script and PharmCAT's `java -jar` through that environment, with no shell
wrappers, so paths with spaces work. Install the runtime and check it with:

```bat
pixi install --locked -e pharmcat
pixi run wgsextract tools check --tool pharmcat_python
```

`health cyp2d6` and `health hla` don't run on Windows, so without
`--outside-call` files made elsewhere the run logs "CYP2D6 not called" and the
report has no CYP2D6 or HLA-A/HLA-B calls. The
[PharmCAT parity CI](../.github/workflows/pharmcat_e2e.yml) checks that a GIAB
HG002 VCF gives the same `phenotype.json` on Windows and Linux, except for its
timestamp.

## GATK on native Windows

Standard-read HaplotypeCaller uses native **OpenMP AVX PairHMM and AVX2
Smith-Waterman** on AVX2-capable x64 Windows CPUs. The URL/SHA-pinned GKL 0.8.11
sidecar supplies four static DLLs alongside unmodified GATK 4.6.2.0 and Java 17.
No WSL, MSYS2 installation, extra OpenMP runtime or manual Java classpath is
needed.

`install_windows.bat` prepares both the default and GATK environments.
For a manual setup, install the locked GATK environment explicitly before
calling; the CLI checks presence and does not install it for you:

```bat
pixi install --locked -e gatk
pixi run wgsextract call small --caller gatk --input "C:\genomes\sample.bam" --ref "C:\refs\reference.fa" --region chr20 --threads 4 --memory 512M --outdir "C:\results\gatk"
```

The log should include:

```text
Intel GKL Utils loaded
Using the OpenMP multi-threaded AVX-accelerated native PairHMM implementation
Using AVX accelerated SmithWaterman implementation
```

If the sidecar or pinned GATK jar is missing or obsolete, **re-run
`install_windows.bat` or `pixi install --locked -e gatk`**. A missing native-load
message, Java Smith-Waterman, or `LOGLESS_CACHING` fallback means the accelerated
path is not in use. Check CPU support and the preceding GKL load diagnostics;
fallback results can differ numerically from Linux.

The [matched-ISA public HG00096 chr20 validation](https://github.com/WGSExtract/wgsextract-cli/pull/228)
produced **127,210 records byte-identical across all eight calls**, including
every numeric, depth, genotype and FILTER field. With one warmup and three
measured repetitions on matched 4-vCPU/16-GiB AMD EPYC 7763 VMs, medians were
1420.883 s on Windows and 1450.530 s on Linux (**0.97956×**).
This is a specific standard-read/AVX2 result, not a guarantee for every dataset
or CPU: AVX-512 is not enabled in the Windows sidecar, VCF headers and compressed
bytes are not parity targets, and the CLI retains its numerical/performance
warning. Compression and Ultima's flow-likelihood engine still use Java.

The [GATK native Windows smoke CI](../.github/workflows/gatk_windows.yml)
consumes the installed, locked sidecar without rebuilding it or downloading
genome data. It checks native loading, all fields of a tiny synthetic call
against the stock Linux AVX2 golden, and native PairHMM/Smith-Waterman unit
parity. Java fallback or changed VCF fields fail the gate; this does not replace
the full-chr20 release gate.

The CLI launches Java with the sidecar/GATK classpath. Launcher `--java-options`
remain JVM options, including scatter workers' heap and CPU limits; Linux/macOS
launching and default caller arguments are unchanged.

## Cancelling commands

Windows cleanup terminates the registered launcher and its descendants together,
including Java workers. It does not use Ctrl+Break, which Java can ignore.
Native GATK single-shard subprocess and stderr waits check back with Python every
half second, so foreground keyboard Ctrl+C does not wait for Java to finish before
the CLI's signal handler can terminate the process tree. The half-second interval
is not a guarantee on total cleanup time; Windows must also stop the descendants.

## Short read alignment

The default `--aligner auto` uses native bwa-mem2 when the reference already
has its index and the index fits in memory. Otherwise it uses BWA. To prepare
the bwa-mem2 index for your reference, run:

```bat
pixi run wgsextract ref index --aligner bwa-mem2 --ref C:\path\to\reference.fa
```

The pinned bwa-mem2 `2.3-wgse_4` package from `windows-tools-17` supports
native full-human index construction. It includes the fixes for large-transfer
and 64-bit-offset corruption tracked in [#264](https://github.com/WGSExtract/wgsextract-cli/issues/264),
first verified with `windows-tools-8`.
With the earlier `2.3-wgse_2` build, all five index files for the
3,217,346,917-base GRCh38 reference were verified byte-identical to a
Linux-built index. Building it needs roughly 80 GB of RAM;
the CLI checks its build-memory estimate before starting. Existing indexes and
the verified published hs38DH index download remain supported.
`ref index`, alignment and realignment prepare missing FASTA length metadata
automatically with samtools. Direct build
preflight refuses missing or incomplete length metadata rather than assuming
the build needs no memory; complete BWA `.ann` metadata can also supply the length.

The human bwa-mem2 index occupies about 17 GB of RAM, with additional memory
needed for reads, sorting and Windows. The CLI checks the reference's memory
estimate before choosing it. `--aligner bwa` selects the lower-memory option;
`--aligner bwa-mem2` selects bwa-mem2 explicitly.

### Experimental bwa-mem3

The `wgse-bwa-mem3` Windows package is an unpublished candidate. It runs
on the CPU: ARM64 uses NEON, and x64 needs AVX2 and uses AVX-512BW when
available. On older x64 computers, leave `--aligner auto` selected to
keep using bwa-mem2 or bwa.

With the candidate on `PATH`, `reads align` and `reads realign` can use
`wgse-bwa-mem3.exe` with an existing BWA-MEM2 index. The compact mapper
supports only BWA-compatible records when the standard mapper needs too
much memory. Use `--native-aligners off` to disable these builds.
Whole-genome qualification is still in progress.

### wgse-bwa and optional NVIDIA CUDA

The default Pixi environment on Windows x86-64 includes `wgse-bwa` from
[`windows-tools-17`](https://github.com/WGSExtract/wgsextract-cli/releases/tag/windows-tools-17).
When BWA is selected, `reads align` and `reads realign` use the validated `wgse-bwa.exe`
from the environment. No manual PATH or configuration changes are needed.
Run `pixi run wgsextract tools check --tool wgse-bwa` to see the installed path.
To use a different build, set an explicit path in `config.toml`:

```toml
wgse_bwa_path = 'C:\tools\wgse-bwa.exe'
```

An explicit path takes precedence over `PATH`. If it is unusable, the CLI
warns and continues with stock BWA. Stock BWA is also used when no native
build is found or with `--native-aligners off`.

On Windows x86-64, `reads align` and `reads realign` use CUDA automatically when
`wgse-bwa` reports CUDA available and the alignment fits.
CUDA needs a supported NVIDIA GPU and driver, not Docker, WSL or a CUDA
Toolkit installation. It is distinct from the Linux-only `--gpu` Parabricks
option. Windows can run out of commit (memory backed by RAM and the page
file) while RAM is still free. BWA preflight reports commit separately
from RAM. It counts the CUDA buffers and index, duplicate marking, sorting
and any overlapping read extraction. If a launcher limits memory, preflight
also checks each process's limit and the space left after other processes
in the same Windows job have taken their share. Preflight can reduce
sort memory to fit both budgets. An unknown job limit does not disable
CUDA: preflight still checks system commit and any memory allowance
reported by the launcher. It uses the CPU if the plan does not fit or
Windows cannot report system commit. Low commit alone does not make CPU
realignment extract FASTQ files.

Pass `--no-prefer-native-gpu` to force CPU, or set `prefer_native_gpu = false`
in `config.toml` for future runs. `--prefer-native-gpu` overrides that setting
for one run, but never bypasses either Windows memory check.

With `windows-tools-12` and Segment Heap enabled, `wgsextract reads align` on
5 million HG002 read pairs took 100 s with automatic CUDA versus 189 s with
forced CPU (Ryzen 9 9900X3D, RTX 5080, 16 threads). Both runs produced
identical decoded BAM records: 99.73% mapped and 97.85% properly paired.

On the same host, `wgsextract reads realign` on a local HG002 BAM subset
(19.47 million input records, below full-genome 30× coverage) took 154 s
with automatic CUDA and 344 s with forced CPU. Both runs used
`windows-tools-12`, 16 threads, and fresh output directories. Both produced
identical decoded BAM records: 99.81% mapped and 99.12% properly paired.

### wgse-minimap2 for long reads

The default Pixi environment on Windows x86-64 includes `wgse-minimap2` from
[`windows-tools-17`](https://github.com/WGSExtract/wgsextract-cli/releases/tag/windows-tools-17).
With `native_aligners = "auto"`, `reads align` and `reads realign` use it instead of
stock minimap2 for long reads. No manual PATH or configuration changes are
needed. Run `pixi run wgsextract tools check --tool wgse-minimap2` to see the
installed path.

The `map-ont`, `map-hifi` and `map-pb` presets can run their gap fills on
CUDA. Check the driver, device and device-memory preflight with
`wgse-minimap2 capabilities --json`. The CLI also checks available RAM and
Windows commit; it uses the native CPU backend if CUDA is unavailable, the
memory checks fail, or you pass `--no-prefer-native-gpu` (or set
`prefer_native_gpu = false`). A failed or timed-out GPU batch is recomputed
on the CPU. `--native-aligners off` uses stock minimap2. Short reads stay on
the CPU. The CPU backend does not need the NVIDIA driver or CUDA Toolkit.

On a Windows host with a Ryzen 9 9900X3D and RTX 5080, eight-thread `reads realign` to hs38
produced the same 118,687 decoded records with upstream minimap2 2.31 and
automatic CUDA; both retained all 86,935 primary read payloads including
MM/ML. The test read 23 windows of 1.5 Mb from the public HG002 ONT CRAM
(chr1–22 and X, BED start 20,000,000) and wrote indexed CRAMs with
`--chunk-size 512M --memory 256M`. Outputs and temporary files were on a
trusted ReFS Dev Drive with the Defender filter attached.

| Backend | Wall | Peak working set (process tree) | Peak VRAM above idle | Peak run-directory disk |
| --- | ---: | ---: | ---: | ---: |
| Upstream CPU | 612 s | 11.8 GiB | 0 MiB | 9.63 GiB |
| Automatic CUDA | 539 s | 12.9 GiB | 925 MiB | 9.77 GiB |

The slice CUDA run was 12% shorter; its index build was also faster (29 s
vs 47 s), and both runs spent time encoding and merging CRAM. A
[same-input check](https://github.com/WGSExtract/wgsextract-cli/issues/1121#issuecomment-7106665157)
also matched all 118,687 decoded SAM records between Windows CUDA and Linux
CUDA under WSL2.

On the same host, the full HG002 ONT CRAM took **17.66 h upstream CPU**
(minimap2 2.31-r1302) and **15.25 h on CUDA** (`wgse-minimap2` 0.4.1).
Both outputs passed `samtools quickcheck`, matched the input count of
7,931,564 primary records, and produced the same sorted digest of
11,847,832 decoded alignment records. The compressed CRAM files were not
byte-identical.

These are single runs. Full-run storage was local NTFS, not the slice's ReFS
Dev Drive. Neither benchmark isolates filesystem, pipe or Defender overhead.
WDDM VRAM is measured device-wide above idle. See
[whole-genome ONT requirements](resource_estimates.md#whole-genome-ont-requirements)
for the measured memory and disk peaks.

## Upgrading from a WSL or MSYS2 setup

Older Windows installs used a `tool_runtime` setting (`windows`, `pacman`,
`wsl`, `cygwin` or `msys2`) and `pacman_ucrt64_bin`. The CLI now ignores these
settings, and drops them from `config.toml` the next time it saves it. Rerun
`install_windows.bat` to get the native tools.

## Release test on Windows 11 (v0.8.5)

v0.8.5 was tested end to end on a fresh Azure Windows 11 Pro 25H2 VM
(build 26200, Standard_D16ads_v5: 16 vCPUs, 64 GiB RAM, local NVMe `D:`) in
[#554](https://github.com/WGSExtract/wgsextract-cli/issues/554), as a standard
user with no tools preinstalled.

- **CLI install.** The release's source zip and `install_windows.bat` took 123 s
  and exited 0.
- **CLI smoke test.** 49 steps covering every command family on the small
  `hg19-mini` HG00096 data: `info`, `extract`, `microarray`, `lineage`, `bam`,
  `qc`, `reads align`, `reads realign`, `call small`/`indel`/`gatk`/`annotate`/`filter`/`table`,
  `report` and `report-issue`. All behaved as expected, including the documented
  refusals of DeepVariant, FreeBayes and VEP on native Windows. Only
  `lineage y` and `lineage y-str` failed, as they do on Linux: the
  mini reference's chrY is a 500 kb slice renumbered from position 1, so the
  hg19 positions these tools look up don't line up with it.
- **Server mode.** `wgsextract serve` answered `/v1/health`, refused requests
  without the token (401) and paths outside `--allow` (403), and ran an `info`
  job to completion.
- **Desktop app.** The Install Lab installed the v0.8.5 app, ran first-run setup
  by itself (87 s) and passed all 15 planned actions on the mini genome: mtDNA
  haplogroup H16a1 as published, 88.3% recall of the published SNPs in its 1 Mb
  chr20 slice, 93.6% GATK precision in the first 200 kb of that slice and 99.81%
  of reads mapped by `reads align`. The *Report a problem* preview was redacted.
  Uninstalling asked whether to delete the workspace: answering Yes removed it,
  answering No kept it, and both removed the runtime and app data. The installer
  is unsigned, as documented. Each run passed 24 of 26 checks. In both runs one
  failure was pixi, already installed by the CLI test. The other was the
  uninstall check's list of files left behind: in the Yes run, Store-app folders
  that come with the Azure image; in the No run, the workspace it kept on
  purpose, plus App Installer and Credential Manager files that Windows wrote
  (the app has no code that uses Credential Manager).
- **Auto-update.** The v0.6.6 app found v0.8.5 through the bridge release in
  `gui-for-cli-outdated`, verified its signature, installed it and relaunched as
  0.8.5 within about 30 s. A silent uninstall (`/S`) kept the workspace.
- **30x genome.** HG002 NovaSeq PCR-free 30x GRCh38 BAM (GIAB), realigned to
  `hs38` with the default settings (16 threads):

  | step | time |
  | --- | --- |
  | download the 30x BAM (curl) | 5 min |
  | `ref get hs38` | 44 s |
  | `reads realign` (builds the BWA index first: none ships for hs38) | 8 h 31 min |
  | `info` on the realigned BAM | 2 s |
  | `call small` | 2 h 48 min |
  | `call small --variants indel` | 3 h 3 min |

  `reads realign` used `bwa`, because there is no bwa-mem2 index for hs38. Unpacking
  the reads took 23 min and building the BWA index 58 min; aligning and sorting
  took the remaining 7 h 10 min. 99.70% of the reads mapped and 97.76% were
  properly paired.

  Memory peaked at 35.8 GiB in use (the preflight estimate was 40.0 GiB), with
  `samtools` the largest process at 23.2 GiB. `reads realign` used at most 157 GiB of
  disk on top of its 40.7 GiB input BAM; its preflight, which leaves out
  existing inputs, had estimated 210 GiB. The realigned BAM is 37.2 GiB.
  The calling steps used under 6 GiB of memory.

  `call small` called 4.41 million SNPs (3.91 million with QUAL ≥ 30 and depth ≥ 10,
  Ti/Tv 1.99) and `call small --variants indel` 0.92 million indels (0.84 million with
  QUAL ≥ 30 and depth ≥ 10).

  v0.8.5 called `call small` and `call small --variants indel` in a single bcftools stream on one
  core. After v0.8.5,
  [#560](https://github.com/WGSExtract/wgsextract-cli/pull/560) made them call
  contigs in parallel by default when `--threads` is above 1. The "Expected
  Wait" warning said 21 minutes for each
  ([#583](https://github.com/WGSExtract/wgsextract-cli/issues/583), fixed on
  `main` by [#586](https://github.com/WGSExtract/wgsextract-cli/pull/586)).

Bugs found, fixed on `main` after v0.8.5:

- [#558](https://github.com/WGSExtract/wgsextract-cli/pull/558): a
  `config.toml` saved with a UTF-8 byte-order mark (as Windows PowerShell 5's
  `Set-Content -Encoding utf8` writes it) was rejected as invalid TOML.
- [#568](https://github.com/WGSExtract/wgsextract-cli/pull/568): `serve` printed
  `ConnectionResetError` tracebacks when a client dropped a keep-alive
  connection.
- [#571](https://github.com/WGSExtract/wgsextract-cli/pull/571): the
  `report-issue` preview redacted generic file names such as `result` and tool
  names such as `gatk` as if they were sample names.
- [#572](https://github.com/WGSExtract/wgsextract-cli/pull/572): the Install Lab
  did not find the uninstaller's workspace question on Windows 11 25H2, which
  shows it as a child window of the wizard.
- [#586](https://github.com/WGSExtract/wgsextract-cli/pull/586): the `call small`
  and `call small --variants indel` "Expected Wait" was divided by the thread count even when
  calling ran in one stream.

## 30x genome with windows-tools-9 (v0.8.8)

The same HG002 30x BAM was rerun with v0.8.8 and the pinned `windows-tools-9`
packages (bwa with the SSE2 extension kernel, samblaster with a buffered SAM
reader, bcftools with static mimalloc) in
[#1024](https://github.com/WGSExtract/wgsextract-cli/issues/1024). The host
was a Windows 11 Pro desktop (Intel Core i9-9900, 8 cores / 16 threads,
96 GiB RAM, NVMe `C:`), with default settings and `--threads 16`:

| step | v0.8.8, windows-tools-9 | v0.8.5 ([#554](https://github.com/WGSExtract/wgsextract-cli/issues/554)) |
| --- | --- | --- |
| build the BWA index for hs38 | 40 min | 58 min |
| `reads realign`: unpack the reads | 22 min | 23 min |
| `reads realign`: align, mark duplicates and sort | 7 h 13 min | 7 h 10 min |
| `info` on the realigned BAM | 2 s | 2 s |
| `call small` | 25 min | 2 h 48 min |
| `call small --variants indel` | 26 min | 3 h 3 min |

The index was built by a chr22 sizing run just before, so the full `reads realign`
took 7 h 36 min without it. Alignment took about as long as v0.8.5 did on
#554's Azure D16ads_v5. The CPUs differ, so this is not a controlled
comparison of the bwa kernel. The calling steps were about 7× faster because they now call
contigs in parallel ([#560](https://github.com/WGSExtract/wgsextract-cli/pull/560));
the "Expected Wait" of 21 minutes for each was close.

Memory peaked at 28.8 GiB above the desktop's idle use (44.7 GiB in use in
total; the preflight estimate was 40.0 GiB), with `samtools` the largest
process at 24.4 GiB. `reads realign` used at most 144 GiB of disk beyond its input,
and the calling steps used under 4 GiB of memory.

The results agree with v0.8.5 to the precision it published: 99.70% of reads
mapped and 97.76% properly paired; a 37.2 GiB BAM; 4,406,363 SNPs (3,907,801
with QUAL ≥ 30 and depth ≥ 10, Ti/Tv 1.99); and 916,621 indels (842,400 with
QUAL ≥ 30 and depth ≥ 10). v0.8.5 published only rounded counts, so this run
does not show record-for-record identity.

## Windows ARM64

Native Windows ARM64 (`win-arm64`) is being qualified separately in
[`packaging/windows-arm64`](../packaging/windows-arm64/README.md). It is not yet
enabled in the locked installer. The installer refuses ARM64 before downloads
or environment creation, including when invoked from an x64 terminal under
Prism. Do not substitute x64 emulation, ARM64EC, WSL or x86 containers.
GATK/GKL and DeepVariant are unavailable on this architecture in phase 1;
they fail before caller execution instead of silently choosing Java kernels.
