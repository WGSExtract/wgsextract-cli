# Basic and Advanced mode

The **Basic / Advanced** switch sits at the top of the left sidebar. It controls
how much of the desktop interface is shown without changing the underlying WGS
Extract CLI engine.

## Sidebar pages

The sidebar includes both file-type groups and task pages:

- **BAM / CRAM**, **FASTQ**, **VCF / gVCF** and **RAW** each have two pages:
  - **Analyze & Report** describes and reports on a file: quality reports,
    file information, breadth of coverage, haplogroups, annotation, and
    identifying a microarray RAW file's chip. Its first button runs the CLI's
    `inspect`, which describes any of these files (`inspect --input <file>`).
  - **Extract & Transform** makes other files from it: merging, splitting,
    aligning and basecalling reads; managing, subsetting and realigning
    BAM/CRAMs; calling variants; repairing VCFs, variant tables and consensus genomes; merging RAW files or
    changing their build.
- **Generate Microarray files** makes microarray RAW files for genotype analysis sites from
  BAM/CRAM or gVCF. Choose the input type to use the file already selected on
  that file's page, or pick a different file. If you have multiple VCFs
  selected, only the first is used. **RAW: Extract & Transform** is still
  where you work with existing microarray RAW files.
- **Generate dFASTA** makes a diploid consensus FASTA (.dfna) from a
  BAM/CRAM or gVCF; choose the input type the same way. **RAW: Extract &
  Transform** turns a .dfna back into a gVCF.
- **Ancestral Roots**, an admixture calculator, estimates your shares of 7 continental and 12
  sub-continental reference components from a BAM/CRAM, VCF or microarray
  RAW file (the CLI's `ancestry admixture`). The result opens as a card. It needs
  the **Ancestral Roots Reference** from **Reference Data**, or allow its download
  on the page. **BAM / CRAM: Analyze & Report: Haplogroup Analysis** runs it
  too, before the Y and mtDNA haplogroups.
- **Explore:** **Genome viewer** and **Gene page**, then, in Advanced mode,
  **Workflows**, which also writes gene-region BEDs.

File-type pages are named for what they read. For example, variant calling
reads a BAM/CRAM, so it is on **BAM / CRAM: Extract & Transform** even though
it writes a VCF.

## Basic mode (default)

New installs start on **BAM / CRAM: Analyze & Report** in **Basic** mode. Basic
mode is designed for everyday genomics tasks with safe defaults:

- **Focused controls:** Only common inputs, formats, and actions are shown.
  Rarely needed flags, tuning options, and raw configuration editors are hidden.
- **Hidden settings cannot surprise you:** When you run an action in Basic mode,
  any non-path control or checkbox option that is hidden in Basic mode is run at
  its **default value** — even if you previously changed that option while in
  Advanced mode. Your saved Advanced value is preserved for when you switch back
  to Advanced mode, so experimenting in Advanced mode never silently alters a
  Basic run.
- **Automatic output folders:** Outputs are written to a `WGSEv6/` folder beside
  the primary input file (or beside an input already inside a `WGSEv6/` folder),
  keeping your original lab folder untouched except for standard sidecar indexes
  (`.bai`, `.crai`, `.tbi`, `.csi`). Machine-readable manifests and info caches
  go in `WGSEv6/manifests/`.
- **Expanded sections:** Everyday sections open directly unless a section is
  explicitly collapsed by default (such as **Report an Issue** on Settings).
- **Jobs:** The pane opens when your first job starts. If you collapse it, its
  bar shows how many jobs are running.

## Advanced mode

Switch to **Advanced** mode whenever you need full control over CLI options or
workspace settings:

- **Every user option exposed:** Reveals advanced-only sections, dropdowns,
  checkboxes, and fields across pages — for example, aligner index choice on
  [Reference Genomes](reference-genomes.md), VEP cache mirror/version overrides
  and custom URL downloads on [Reference Data](reference-data.md), and the
  **Output Directory** setting under **Users Workspace Settings** on
  [Settings](settings.md).
- **Output Directory override:** Only Advanced mode lets you set a custom
  **Output Directory** override in the GUI. Switching back to Basic mode hides
  and ignores that GUI override without erasing it. (Note: if you save an
  `output_directory` in `config.toml`, standalone CLI commands run from a
  terminal still read `config.toml`.)
- **Collapsible sections:** Titled sections start collapsed unless they have
  filled inputs or are configured to open by default, such as **Inputs**. The
  app remembers which sections you manually open or close. Use **Expand all**
  to open every section on the current page. Click anywhere on a section header,
  or focus it and press Enter or Space, to expand or collapse it.
- **Detailed action titles:** Some actions display a more specific technical
  title in Advanced mode when one is defined.

Basic shows only **Experimental** certification badges next to actions.
Advanced shows every badge. In either mode, expand **Command certification
evidence** below the actions to open evidence with the keyboard, including
evidence for disabled actions.

## Switching modes

You can switch between **Basic** and **Advanced** at any time from the top of
the sidebar:

- Your selected mode is saved automatically in the app's settings and restored
  on next launch.
- Input file paths and library folder paths are shared between modes.
- Moving a library folder from the **My Genomes**, **Reference Data**, or
  **Reference Genomes** pages works in **both** Basic and Advanced mode.
