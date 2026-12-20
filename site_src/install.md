---
output: 'install.html'
title: 'Install | WGS Extract CLI'
description: 'Install WGS Extract CLI with the standalone macOS/Linux installer, native Windows installer, or developer Pixi workflow.'
eyebrow: 'Setup guide'
heading: 'Install once, then run repeatable genome workflows.'
lede: 'WGS Extract CLI v0.17.2 uses Pixi to manage Python, the app itself, and many external bioinformatics tools. macOS and Linux use the standalone terminal installer; Windows uses `install_windows.bat` from PowerShell, which installs native Windows builds of the tools through Pixi. Run v0.17.2 user-scope installs with `pixi run wgsextract` from the install folder; use `.\wgsextract.cmd` instead if the installer created that launcher. Linux x86_64 and native Linux ARM64 both use the terminal installer.'
toc: 'macOS/Linux|quickstart; Running the CLI|running; Windows|windows; Developer Pixi setup|developer; Platforms|platforms; References|references; Download checks|checksums; Configuration|config; Verify|verify'
footer_title: 'WGS Extract CLI'
footer_text: 'Install guide and environment reference.'
footer_link_text: 'Next: CLI guide'
footer_link_href: 'cli.html'
---

::: section id=quickstart
::: section-head
## MacOS/Linux Install
:::
::: split
::: steps
::: step
### Open Terminal first
Open the Terminal app on your machine. On macOS, use **Applications > Utilities > Terminal**. On Linux, open your normal terminal window.
:::

::: step
### Paste the installer command
Copy the one-line installer below, paste it into Terminal, and press Enter. The installer prints each step before it runs it.
:::

::: step
### Use the standalone folder
The installer resolves the latest published GitHub release (not the `main` branch) and installs it into `wgsextract-cli/`. The app lives in `app/`, Pixi files live in `.pixi/`, installer temp files live in `app/tmp/`, and the CLI launcher sits beside `app/` at `wgsextract`. On macOS, the installer checks for the Xcode Command Line Tools first and opens this folder in Finder when it finishes.
:::

::: step
### Install a matching reference
Identify your file's reference with `inspect build --input`, then use `ref list` and `ref get` to download that exact model.
:::

::: step
### Run a small test
Use `inspect` and region-limited commands first. Whole-genome jobs can take hours and hundreds of gigabytes of working space.
:::
:::

::: code-panel title=macos-linux.sh subtitle="recommended installer"
```
# 1. Open Terminal.
# 2. Paste this line and press Enter.
# 3. The installer creates ./wgsextract-cli.
curl -fsSL https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install.sh | sh

# Put the launcher on PATH for this shell (see "Running the CLI")
export PATH="$PWD/wgsextract-cli:$PATH"

# Identify and install a matching reference (download needs internet)
wgsextract inspect build --input /data/sample.cram
# Download the exact model your file needs (hs38 is an example)
wgsextract ref list
wgsextract ref get hs38

# Verify the environment (exits 3 if a mandatory tool is missing)
wgsextract tools check

# Uninstall the app if needed. Interactive runs ask whether to remove Pixi too.
./wgsextract-cli/uninstall.sh
```
:::
:::
:::

::: section id=windows
::: split
::: block
::: section-head
## Windows native installer
Use the Windows installer from a normal Windows PowerShell window. The tools run natively on Windows, on your Windows files, without WSL or MSYS2.
:::

::: grid two style="margin-top: 22px"
::: card
### Run the BAT installer
No Git needed: download `wgsextract-cli-source.zip` from the [latest release](https://github.com/WGSExtract/wgsextract-cli/releases/latest){.inline-link} and unzip it, then open PowerShell in that folder and run `install_windows.bat`. If Pixi is missing, the installer installs it first. For v0.17.2 user-scope installs, run the CLI with `pixi run wgsextract` from that folder. If the installer created a user-scope `wgsextract.cmd` launcher, you can run `.\wgsextract.cmd` instead. The [source installer](https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install_windows.bat){.inline-link} installs the latest published CLI release by default.
:::

::: card
### What it does
`install_windows.bat` installs Pixi if needed, then the default and GATK environments: Python, the CLI, and native Windows tools, including samtools, bcftools, BWA, bwa-mem2, minimap2, fastp, samblaster and GKL acceleration for GATK. It finishes with `wgsextract tools check`.
:::
:::
:::

::: code-panel title=install_windows.bat subtitle="recommended on Windows"
```
# Download the current install_windows.bat from main into an empty local folder
# (it downloads and verifies the latest release), or unzip wgsextract-cli-source.zip,
# or clone with Git:
#   git clone https://github.com/WGSExtract/wgsextract-cli.git
# Then open PowerShell in that folder.

# Recommended Windows install path: run the BAT installer.
.\install_windows.bat

# If Pixi was just installed, reopen PowerShell first.
# Verify from the install folder (works with the v0.17.2 installer too).
pixi run wgsextract tools check
# With the current source installer, you can also use .\wgsextract.cmd tools check.

# Uninstall the app-local environment, launcher and config defaults.
.\uninstall_windows.bat

# Also remove the Pixi the installer set up.
.\uninstall_windows.bat --remove-prerequisites
```
:::
:::

::: wrap
::: callout
{{ text: **Windows prerequisites:** None beyond PowerShell. Download and unzip the release's `wgsextract-cli-source.zip` (Git is optional), then run the BAT installer; it downloads Pixi when missing. Reopen your shell after a first Pixi installation. Older installs used MSYS2, which is no longer needed. See the [Windows guide](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/windows.md){.inline-link} for details. }}
:::
:::
:::

::: section id=running
::: wrap
::: section-head
## Running the CLI
Commands on this site are written as plain `wgsextract`. Use the form that matches how you installed it.
:::

::: table-wrap
| Install type | How to run | Notes |
| --- | --- | --- |
| Standalone installer (macOS/Linux) | `./wgsextract-cli/wgsextract`, or `wgsextract` after adding `wgsextract-cli/` to `PATH` | Relative paths resolve against your current directory. |
| Published v0.17.2 Windows installer (user scope) | `pixi run wgsextract`, from the install folder | Works whether or not a user-scope launcher is present. |
| Windows installer with a user-scope launcher | `.\wgsextract.cmd`, or `wgsextract` after adding the install folder to `PATH` | Written beside `install_windows.bat`. |
| Windows installer (`--scope machine`) | `wgsextract` | Added to every user's `PATH` automatically. |
| Source checkout | `pixi run wgsextract`, from the project folder | |
| Specialized Pixi environments | `pixi run -e pacbio wgsextract ...` (also `vep`), from the app or project folder | See [Pixi environments](cli.html#environments){.inline-link}. |
:::

To keep the standalone launcher on `PATH`, add `export PATH="/path/to/wgsextract-cli:$PATH"` to your shell profile.
:::
:::

::: section id=developer
::: split
::: block
::: section-head
## Developer Pixi setup
From a source checkout, run the developer setup script once. It requires Git (plus Xcode Command Line Tools on macOS), installs Pixi and `just` for your user when missing, installs locked default/dev environments and pre-commit hooks, and runs version, dependency and smoke checks.
:::

::: grid two style="margin-top: 22px"
::: card
### Best for contributors
Use this path when you plan to edit code, run tests, inspect package metadata, or switch branches frequently.
:::

::: card
### Same toolchain
The standalone installer still uses Pixi underneath. Developer setup adds contributor tools; optional environments remain explicit installs, not feature-time downloads.
:::
:::
:::

::: code-panel title=developer-pixi.sh subtitle="technical users"
```
# macOS/Linux
git clone https://github.com/WGSExtract/wgsextract-cli.git
cd wgsextract-cli
./scripts/dev_setup.sh

# Windows PowerShell, from the checkout:
powershell -ExecutionPolicy Bypass -File scripts\dev_setup.ps1

# Reopen the terminal if Pixi or just was newly installed.
pixi run wgsextract help
just check
```
:::

::: callout
{{ text: **Contributor tooling** (pytest, ruff, mypy) lives in the `dev` Pixi environment. Tasks such as `pixi run test`, `pixi run lint`, and `pixi run typecheck` select it automatically. Rerun setup safely, or use `just setup` once `just` is available. See [Developer setup](https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/developer_setup.md){.inline-link} for skip-test options and the contribution workflow. }}
:::
:::
:::

::: section id=platforms
::: wrap
::: section-head
## Platform notes
Use the standalone installer on macOS/Linux and `install_windows.bat` on native Windows. On Windows the tools are native Windows programs, so no WSL or MSYS2 setup is needed and they work directly on files on your Windows drives.
:::

::: grid three
::: card
### macOS
Use the standalone installer. It opens the install folder in Finder and creates the `wgsextract` CLI launcher.

{{ tag: osx-arm64 }}
{{ tag: osx-64 }}

{{ link: A 30x genome on a 16 GB Apple M1|https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/apple-silicon-16gb.md|inline-link }}
:::

::: card
### Linux
Use the standalone installer on x86_64 and on native ARM64 (v0.6.6 and later). ARM64 phase 1 covers CPU alignment, BAM/CRAM, bcftools, microarray exports, coverage, Yleaf/Haplogrep and optional VEP. Native CPU DeepVariant on ARM64 supports WGS only: build `localhost/wgsextract-deepvariant:1.10.0-arm64` locally with `packaging/deepvariant-arm64/build.sh` before calling. Other models and `--checkpoint` are refused. GATK, Ultima alignment and Parabricks remain gated on Linux ARM64.

{{ tag: linux-64 }}
{{ tag: linux-aarch64 }}

{{ link: Linux ARM64 scope and validation|https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/linux-arm64.md|inline-link }}
:::

::: card
### Windows
Use `install_windows.bat` from PowerShell. Pixi installs WGS Extract's own native Windows builds of the bioinformatics tools.

Windows x64 is the published installation path. Windows ARM64 remains an opt-in qualification preview, not part of the default lock or published app artifacts.

{{ tag: win-64 }}

{{ link: Windows guide|https://github.com/WGSExtract/wgsextract-cli/blob/main/docs/windows.md|inline-link }}
:::
:::

:::
:::

::: section id=references
::: wrap
::: section-head
## Reference library setup
Most genome operations need a reference genome and companion files. The reference library lets WGS Extract resolve those assets instead of asking you for every path on every command.
:::

::: grid two
::: card
### Bootstrap data
In the current source checkout (for the next release), `wgsextract data get bootstrap` initializes the library scaffolding and common metadata. On v0.17.2, follow the [v0.17.2 README](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/README.md#quick-start) instead. The bootstrap archive is checked against a SHA-256 pinned in the program. A finished install leaves a `.bootstrap-<version>` marker in the library. If a run is interrupted, the archive stays in the library and the next run re-extracts it. Then use the library commands to list and install supported builds such as hs38.

```
# List references, then download the exact model your file needs (hs38 is an example)
wgsextract ref list
wgsextract ref get hs38
```

Annotation data comes from `data get clinvar`, `data get gnomad`, `data get revel`, `data get phylop`, `data get gerp`, `data get spliceai`, `data get alphamissense`, `data get pharmgkb`, and `data get gene-map`. `data get phylop` and `data get gerp` download one build's per-base scores (about 10 GB each; `--build hg19` for hg19). `data get spliceai` downloads Ensembl's open hg38 scores (28.9 GB); hg19 scores need an Illumina BaseSpace login, so it explains where to put a manually downloaded file.
:::

::: card
### Index and verify
FASTA references need indexes and dictionaries before alignment and variant callers can use them efficiently.

```
wgsextract ref index --ref /path/to/hs38.fa
wgsextract ref check --ref /path/to/hs38.fa
wgsextract ref status
```

`ref check` checks gzip integrity, the FASTA index, and, for catalog genomes, the sequence-dictionary signature; it fails on a mismatch.

Since v0.6.6, the catalog also recognizes and resolves hs38d1c (GRCh38 with additional viral decoys) and hs38d1t (hs38d1s plus the synthetic bacterial decoy Un_MT169739v1_decoy, NCBI MT169739.1). Install the exact model matching the alignment header, not just another hg38 FASTA.
:::
:::

::: callout
{{ text: **Reference builds matter.** GRCh37, GRCh38, and T2T-CHM13 coordinates differ. Do not mix BAMs, VCFs, annotation files, and gene coordinates from different builds unless you intentionally lift over or re-run the analysis. }}
:::
:::
:::

::: section id=checksums
::: wrap
::: section-head
## Download verification
Reference bundles are GitHub release assets, versioned separately from app releases so routine releases do not re-upload multi-gigabyte files.
:::

When `ref get` fetches a GitHub release asset, WGS Extract asks the GitHub Releases API for that asset's `sha256:<digest>` metadata and verifies the file before extracting or processing it. No neighboring `.sha256` files are needed. The native Windows tool packages are pinned by SHA-256 in `pixi.toml`, which Pixi checks.

- If the digest lookup is unavailable (for example, the API is unreachable or rate-limited), WGS Extract logs a warning and continues. Set `GITHUB_TOKEN` to authenticate the lookup in automation.
- If GitHub metadata is fetched but has no valid SHA-256 digest, or the downloaded file does not match it, the download fails.
- Reference genomes are checked again after installation: gzip integrity, `samtools faidx`, and the sequence-dictionary signature.
:::
:::

::: section id=config
::: split
::: block
## Configuration
{{ lede: Use `wgsextract config` to view the active config path and every setting. Set input, output, reference FASTA, reference library, genome library, threads, memory, and external tool paths once instead of repeating them. Command-line options override config values for a single run. }}

::: grid two style="margin-top: 22px"
::: card
### Config locations
macOS: `~/.config/wgsextract/config.toml` if `~/.config/` exists, otherwise `~/Library/Application Support/wgsextract/`. Linux: `~/.config/wgsextract/config.toml`. Windows: `%LocalAppData%\theontho\wgsextract\config.toml`.
:::

::: card
### Genome library
Set `dataset_library` (formerly `genome_library`) to a folder with one subfolder per person or sample. Then `--genome sample-id` can resolve inputs and outputs from that folder.
:::
:::
:::

::: code-panel title=config.toml subtitle=example
```toml
input = "/data/genomes/joe/joe.cram"
outdir = "/data/genomes/joe/out"
# Reference genome FASTA (same as --ref)
ref = "/data/reference/genomes/hs38.fa.gz"
# Reference library directory
reflib = "/data/reference"
dataset_library = "/data/datasets"
# A number, or "auto"
threads = "auto"
memory = "auto"
haplogrep_path = "/usr/local/bin/haplogrep3"
haplogrep_tree = "phylotree-fu-rcrs"
```
:::
:::
:::

::: section id=verify
::: wrap
::: section-head
## Verify before running full genomes
Start with environment checks and tiny regions. It is much cheaper to catch missing references, unsorted BAMs, or command syntax errors on chrM than halfway through a full-genome job.
For CRAM examples, pass the exact reference FASTA used to create your file
as `--ref /path/to/matching.fa`.
:::

::: code-panel title=verification-recipes.sh subtitle="safe first commands"
```
wgsextract tools check
wgsextract --input /data/sample.cram inspect --detailed --ref /path/to/matching.fa
wgsextract --input /data/sample.cram call mt --ref /path/to/matching.fa
wgsextract --input /data/sample.cram call small --ref /path/to/matching.fa --region chrM
wgsextract --input /data/sample.cram microarray make --ref /path/to/matching.fa --formats 23andme_v5 --region chrM
```
:::
:::
:::
