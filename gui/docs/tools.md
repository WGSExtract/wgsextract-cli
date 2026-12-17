# Tools

The **Tools** page (near the bottom of the sidebar) shows every bioinformatics
tool that WGS Extract uses — both the **mandatory core tools** installed during
initial Setup and the **optional tools** for specialized workflows (such as
variant callers, annotation engines, phasing/imputation, and long-read analysis).

## How tools are managed

WGS Extract bundles and runs its tools through isolated, version-locked
**Pixi** environments managed by the CLI:

- Opening the **Tools** page runs `wgsextract tools list` locally to inspect
  installed versions and platform availability. It does **not** download or
  install anything automatically.
- Because probing every installed tool version takes a moment (especially on
  first launch or on Windows), the table may show a loading indicator briefly.
- Hover over any row to view a provenance tooltip with the tool's purpose,
  upstream homepage, authoring organization, and software license.

## Columns

- **Name:** Tool name (such as `samtools`, `bcftools`, `bwa-mem2`, `minimap2`, `gatk`, `vep-rs`, `clair3`, `modkit`).
- **Details:** Installed version, status, or platform/availability notes.
- **Environment:** Which Pixi environment provides the tool (or whether it is provided externally / by the OS).

## Sorting and filtering the table

Click a column heading to sort the table by it: the first click sorts
ascending (▲) and each further click reverses the order (▼). Sizes sort by
their actual size, and empty cells stay at the bottom. Type in **Filter by
keyword** to show only matching rows. **Default Sort**, beside the filter,
clears the column sort and restores the original order.

## Row actions

The action button on each row reflects what WGS Extract can do on your computer:

| Action | Meaning |
| --- | --- |
| **Install** | Runs `wgsextract tools install <tool>` to install an optional tool: its Pixi environment, or its pinned official release (PLINK 2 on Windows). Streams progress to the terminal pane. |
| **Install** (licence) | For a tool with a restrictive licence (Dorado: the Oxford Nanopore Technologies PLC. Public License Version 2.0, research use only), first shows the licence and its terms. **Accept and install** runs `wgsextract tools install <tool> --accept-license`. |
| **Uninstall** | Asks for confirmation and runs `wgsextract tools remove <tool>` to remove an optional environment and free disk space. |
| **Install it yourself** (disabled) | This tool is managed outside Pixi (for example, Docker-based DeepVariant or a separately installed runtime). Hover over the button to read the CLI's install instructions. |
| **Not available** (disabled) | This tool is not supported on your current operating system or CPU architecture (for example, certain Linux-only callers on Windows or x86-64-only models on Apple Silicon). Hover over the button for details. |

## Core tools and Setup

Mandatory tools (`WGSExtract-cli`, `samtools`, `bcftools`, `tabix`, `bgzip`, `bwa`, `minimap2`,
etc.) are installed together when you run **Setup** on the [Settings](settings.md)
page. `WGSExtract-cli` is listed first so you can inspect its installed version
and path, and is normally updated via **Setup** on [Settings](settings.md). If a
core tool is missing or broken (for example, after moving accounts on Windows),
rerun **Setup** from [Settings](settings.md).

If you run a command that requires an optional tool you have not installed yet,
the command reports the missing tool rather than silently downloading it during
an analysis run. Install it here (or via `wgsextract tools install <tool>`) and
rerun the action.

In the New UI, **Setup** and **Tools on this computer** offer the same
optional installs and removals. Review what will be downloaded and where
it comes from before confirming. Removal lists every tool in the selected
environment. With a CLI that reports missing dependencies during preflight,
choose **Set up ‹tool›**, then **Back to your task** to recheck without
re-entering your inputs.
