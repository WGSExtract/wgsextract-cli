# WGS Extract CLI (`wgsextract-cli`)

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/downloads/)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

An independent command-line recreation of
[WGS Extract](https://github.com/WGSExtract/WGSExtract-Dev/).
Inspect BAM/CRAM files, simulate consumer microarray files, extract Y/mtDNA,
call and annotate variants, and manage reference genomes from the terminal.
It wraps samtools, bcftools, bwa/minimap2, GATK, Haplogrep, VEP and other tools,
with native Yleaf-derived Y-DNA analysis.
[Pixi](https://pixi.sh) provides Python and bioinformatics tools on macOS,
Linux and Windows.

> [!WARNING]
> **Under active development.** WGS Extract CLI and the desktop app aren't
> ready for general release yet. You're welcome to try them, but expect
> instability, bugs and breaking changes between updates.

- [Documentation site](https://wgsextract.github.io/wgsextract-cli/)
- [All topic guides](docs/README.md)
- [Desktop app](gui/README.md), which bundles this CLI; installers ship with
  each [release](https://github.com/WGSExtract/wgsextract-cli/releases).
  See the [app site](https://wgsextract.github.io/wgsextract-cli/app/).

## Privacy

Default commands stay offline: no telemetry, background update checks or
silent reference downloads. Missing public data requires an explicit
`--download`; sample-derived information must never be sent without a
separate, documented opt-in.
See [network permissions and destinations](docs/privacy.md).

## Install

On macOS or Linux, open Terminal and run:

```bash
curl -fsSL https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install.sh | sh
```

The script comes from `main` but installs the latest published release into
`./wgsextract-cli/`, not the development branch. On macOS it checks for Xcode
Command Line Tools. Linux x86_64 and native ARM64 use the same installer;
see [Linux ARM64 support and limitations](docs/linux-arm64.md).

On Windows, download the current `install_windows.bat` from
[`main`](https://raw.githubusercontent.com/WGSExtract/wgsextract-cli/main/install_windows.bat)
into an empty local folder (it downloads and verifies the latest published
release automatically) — or clone or unzip the release — then run in PowerShell:

```powershell
.\install_windows.bat
```

This installs Pixi when missing and installs native Windows tools. The current
source installer also writes a user-scope `wgsextract.cmd` launcher in that
folder; this launcher is an unreleased installer feature, absent from the
published v0.17.2 installer. With that release's installer, run
`pixi run wgsextract` from the install folder instead. Use `--scope machine`
from an administrator PowerShell to install `wgsextract` onto every user's
`PATH`. No WSL or MSYS2 is needed. See the [Windows guide](docs/windows.md).

[Installer options and uninstall details](docs/installation.md) cover pinned
versions, custom directories, verification and preserved data.
The [site install guide](https://wgsextract.github.io/wgsextract-cli/install.html)
also walks through platform setup and the reference library.

### Running the CLI

| Install type | Command |
| :--- | :--- |
| macOS/Linux installer | `./wgsextract-cli/wgsextract`, or add `wgsextract-cli/` to `PATH` |
| Current source Windows installer (user scope; unreleased) | `.\wgsextract.cmd`, or add the install folder to `PATH` |
| Published v0.17.2 Windows installer (user scope) | `pixi run wgsextract`, from the install folder |
| Windows installer (`--scope machine`) | `wgsextract` (already on `PATH`) |
| Source checkout | `pixi run wgsextract`, from the repository directory |

Examples below write plain `wgsextract`; substitute your launcher.
Optional tools must be [installed explicitly](docs/developer_setup.md#pixi-environments)
before use. Feature commands check dependencies; they never install them.

### Uninstall

```bash
./wgsextract-cli/uninstall.sh --yes
```

This removes the installation, launcher, Pixi environments and cache under it.
If `app/reference/`, `app/genomes/` or `app/jartools/` contain files, move them
outside the install directory first — `uninstall.sh` refuses to delete them.
Configuration and user-level Pixi are kept unless you request `--remove-config`
or `--remove-pixi`.
For Windows and custom locations, see the [uninstall guide](docs/installation.md#uninstall).

## Quick start

Use your own BAM/CRAM in place of `sample.cram`. For a CRAM, you need the
exact reference FASTA used to create it. Start by identifying that reference;
references from the same major build are not interchangeable. The `hs38`
below is only an example: replace it with the matching genome ID.

```bash
# 1. Identify the reference used for your file (writes no files)
wgsextract inspect build --input sample.cram

# 2. Find and download that exact reference (requires internet)
wgsextract ref list
wgsextract ref get hs38

# 3. Inspect the alignment using the installed matching reference
wgsextract inspect --input sample.cram --detailed --ref hs38
```

Use the genome ID from `ref list` that matches step 1's `inspect build` output.

By default, `ref get` uses `reference/` for library data and the sibling
`genomes/` folder for FASTAs, under the app data folder (the standalone
installer's `app/` folder, or the source checkout root). Persistent settings
can override these locations; see [reference configuration](docs/data/configuration-guide.md).

On v0.17.2, `--ref` needs the matching FASTA path or the reference library
folder, not a genome ID. Unless `config.toml` sets `reference_library`, pass
one of those explicitly for CRAM commands:

```bash
wgsextract inspect --input sample.cram --detailed --ref /path/to/matching.fa
```

For a BAM, basic inspection can run without a reference:

```bash
wgsextract inspect --input sample.bam
```

Before exporting microarray files or calling variants, check installed tools
and ask what public data the next command needs. `tools needs` does not run
that command; run the download lines it prints, then continue:

```bash
# Validate tools (exit 3 if a mandatory tool is missing)
wgsextract tools check
wgsextract tools needs -- microarray make --input sample.cram --ref /path/to/matching.fa --formats 23andme_v5

# Simulate a 23andMe v5 raw-data file
wgsextract microarray make --input sample.cram --ref /path/to/matching.fa --formats 23andme_v5

# Extract mitochondrial variants and predict the maternal haplogroup
wgsextract call mt --input sample.cram --ref /path/to/matching.fa
wgsextract lineage mt --input sample.cram --ref /path/to/matching.fa --download
```

Replace `/path/to/matching.fa` above with the installed matching FASTA.
The optional `wgsextract data get bootstrap` command in the source checkout
installs common reference-library data, not every reference genome or
haplogroup tree. It is new in the next release; for v0.17.2 setup, see the
[v0.17.2 README](https://github.com/WGSExtract/wgsextract-cli/blob/v0.17.2/README.md#quick-start).
`--download` above explicitly allows the first-use public haplogroup tree
download. Omit it for offline use once cached; no sample data is uploaded.

Try a small region (`--region chrM`, where supported) before a whole genome:
large jobs can take hours and hundreds of gigabytes of working space.
See [resource estimates](docs/resource_estimates.md) before starting.

Find the next command with `wgsextract help --all` or the
[command reference](https://wgsextract.github.io/wgsextract-cli/commands.html).
For scripts and agents, use `wgsextract help --all --json` for the compact
index, then `wgsextract help <command> --json` for required arguments,
options, examples and typed input schemas. Key flags in the index are hints,
not complete invocations.

Commands exit non-zero on failure. Writers record inputs, outputs, warnings
and provenance in a [result manifest](docs/result-manifest.md); `--json`
prints structured results while logs stay on stderr.
See [running commands](docs/usage.md) for option placement, progress and logging.

## Where to go next

| Task | Guide |
| :--- | :--- |
| Choose a workflow or find a command | [Command reference](https://wgsextract.github.io/wgsextract-cli/commands.html), [workflow recipes](https://wgsextract.github.io/wgsextract-cli/workflows.html) |
| Export consumer chips or AADR panels | [Microarray rules and formats](docs/microarray.md), [AADR](docs/aadr.md) |
| Extract Y/mtDNA or find haplogroups | [Lineage and yBrowse](docs/lineage.md) |
| Call variants, annotate or type pharmacogenes | [Variant workflows](docs/variants.md), [confidence and accuracy](docs/variant-confidence.md) |
| Work with Nanopore or PacBio | [Long-read support](docs/ont.md) |
| Choose hardware and plan disk/RAM | [Hardware and acceleration](docs/hardware.md), [resource estimates](docs/resource_estimates.md) |
| Configure paths, resources or keep-awake | [Configuration](https://wgsextract.github.io/wgsextract-cli/configuration.html) |
| Organise samples or download example genomes | [Dataset library and sample workspace](docs/sample-workspace.md#dataset-library) |
| Install and verify reference genomes | [Reference genomes](docs/reference-genomes.md) |
| Resume an interrupted workflow | [Step journals](docs/step-resume.md) |
| Combine pipeline outputs or MultiQC reports | [Professional pipeline interoperability](docs/interop.md) |
| Read a local personal report | [Personal report](docs/personal-report.md), [genotype QC](docs/genotype-qc.md) |
| Integrate from Python, HTTP or MCP | [Typed Python API](https://wgsextract.github.io/wgsextract-cli/api.html), [local server](docs/server.md) |
| Browse every guide | [Documentation index](docs/README.md) |

## Reporting a problem

Run `wgsextract report-issue --last-failed` to prepare a locally redacted
report, or `wgsextract report-issue --print` to inspect the last run without
opening a browser. Nothing is uploaded automatically: review before submitting.
See [report contents, privacy and options](docs/usage.md#reporting-a-problem),
or [open an issue](https://github.com/WGSExtract/wgsextract-cli/issues/new/choose).

## Development

Start with [developer setup](docs/developer_setup.md) for the setup scripts,
Pixi environments, tests and contribution workflow.
The desktop app has its [user documentation](gui/docs/README.md) and [developer setup guide](gui/devdocs/developer_setup.md).
See [releasing](docs/releasing.md) for coordinated CLI/app releases.

## Data licences

Downloaded reference data is separate from the program and retains its own
licences. See the [data-module licence table](docs/lineage.md#data-licences)
and [reference sources and terms](docs/reference-genomes.md#sources-and-terms).

Y-DNA prediction credits Yleaf's authors at Erasmus MC: Arwin Ralf, Diego
Montiel Gonzalez, Kaiyin Zhong, Manfred Kayser and Bram van Wersch.
Please cite Ralf et al., *Molecular Biology and Evolution* 35(5):1291–1294
(2018), [doi:10.1093/molbev/msy032](https://doi.org/10.1093/molbev/msy032).
Modified Yleaf-derived files remain GPL-3.0-or-later; see [NOTICE](NOTICE)
and the [upstream sync procedure](src/wgsextract_cli/ydna/yleaf_native/README.md).

## License

Distributed under [GPL-3.0](LICENSE). Downloaded data modules have their own
licences; they do not change the program's licence.
