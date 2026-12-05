# Changelog

All notable changes to this project are tracked here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Unreleased changes are tracked in [fragments](changelog/unreleased/README.md).

## [0.14.0] - 2026-12-05

### Added
- BAM/CRAM: Analyze & Report has a **Header** button again, as in v4: it shows the selected file's full header in a card, with long `@PG` lines wrapped.
- A new **yFull** task makes the Y chromosome and mtDNA BAM on T2T CHM13 that yFull asks for, from any BAM or CRAM.
- BAM / CRAM: Analyze & Report's Breadth of Coverage has a **Detailed WES Coverage** button: the depth over each exome region, as in WGS Extract v4.
- Subset BAM/CRAM has a **WES Regions** checkbox: BAM Subset then keeps the reads in the exome regions, or a fraction of them.
- **Tasks: Ancestral Roots**, an admixture calculator, runs `qc ancestry` on a
  BAM/CRAM, VCF or microarray RAW file in Basic and Advanced mode: your
  shares of 7 continental and 12 sub-continental HGDP + 1000 Genomes
  reference components, shown as a result card with a bar for each. Its
  build, VCF sample and bootstrap overrides are Advanced.
- **Reference Data** lists the **Ancestral Roots Reference** with Install and
  Delete.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.14.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.14.0)).
- My Genomes lists each entry's file types under its sample ID, with Select
  before the name. Entry files and proposed entries have a checkbox on each
  row and buttons below the list: Remove, Mark Generated, Mark Lab and Close
  for files; Add Selected and Remove from Proposed for proposals ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- My Genomes shows builds as 37, 38, T1, T2 or T3 with the full name on
  hover, and file kinds as BAM, CRAM, SAM or Report. Entry Files is now
  Library Entry Content, starting with the entry's details (Update saves
  them) and Add a File. Add Results is now Add Library Entry ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The My Genomes Files tooltip explains that the keyword filter matches part
  of a name, a file extension, or a tag such as "missing" ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The DNA-test files page is now Generate Microarray files
  ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The Jobs list has a checkbox on each job, one in its header to check them
  all, and a Delete button below that takes the checked jobs off the list
  (their output files are kept). The Actions column shows only while a job
  can be stopped ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- **Diploid Consensus FASTA (.dfna)** has its own task, **Tasks: Generate
  dFASTA**, in Basic and Advanced mode, with a BAM/CRAM or gVCF as its input.
  It is no longer on **BAM / CRAM: Extract & Transform** or **VCF / gVCF:
  Extract & Transform**; **RAW: Extract & Transform** still turns a .dfna back
  into a gVCF.
- Subset BAM/CRAM's **Unmapped** button sits beside MT only and Y only, in Basic mode too, and always writes FASTQ files with the unmapped BAM.
- **BAM / CRAM: Analyze & Report: Haplogroup Analysis** starts with
  Ancestral Roots. In Advanced mode each button follows its own settings:
  Ancestral Roots, then Yleaf, then Haplogrep, with the shared download,
  tree-link and minimum-depth settings at the top.

### Removed
- **VCF/gVCF: Extract & Transform** no longer shows a **View reads** button
  beside its VCF input; the viewer on **VCF/gVCF: Analyze & Report** replaces
  it.
- Subset BAM/CRAM's **Autosomes and X** button, offered by mistake. `wgsextract extract region --target autox` still works.

### Fixed
- Open App Data Folder, and other buttons that open a folder or file, now show
  the window on native Windows installs ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- Storage sizes no longer count the reference genomes folder in the reference
  library's size ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- Clicks and keyboard presses on buttons and toggles are no longer lost when the desktop app redraws while loading data.

## [0.13.0] - 2026-12-04

### Added
- **RAW: Extract & Transform** now includes **Diploid Consensus FASTA (.dfna)** to convert
  a gVCF into a coordinate-preserving `.dfna.gz` consensus sequence or
  reconstruct a standard gVCF from a `.dfna` file
  ([#1850, diploid consensus FASTA (.dfna)](https://github.com/WGSExtract/wgsextract-cli/pull/1850)).
- RAW: Extract & Transform has a Change RAW File Build section (Advanced mode) that converts a
  microarray RAW file to Build 36, 37, 38 or T2T CHM13 v2.0. Builds the file
  is already on, or that no installed liftOver chain reaches, are greyed out
  with the reason on hover.
- **BAM / CRAM: Extract & Transform > Variant Calling** shows a matrix of variant types
  (SNP, InDel, SV, CNV) against callers, with a run button per caller. Callers
  that are not installed or cannot run on this platform are greyed out, with a
  tooltip saying why. Clair3 (long reads), Delly, Sniffles and pbsv have their
  own rows
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- **VCF / gVCF: Extract & Transform > VCF Management** has a **Merge VCFs** button
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- The microarray generator has **Select all**, **Deselect all** and
  **Recommended** buttons and footnotes marking targets that are not Build 37
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- Added Advanced-only `Select All` and `Deselect All` buttons next to `Merged`
  in the Variant Calling caller matrix
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Added `WGSExtract-cli` as the first mandatory entry on the Tools page and
  noted that mandatory and pre-installed tool updates are handled in
  `Settings: Setup`
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Added a sortable **Size** column on the Tools page showing offline download
  sizes for Pixi and managed tools
  ([#2046, Tools size column, storage summaries, and Tools page refinements](https://github.com/WGSExtract/wgsextract-cli/pull/2046)).
- Added disk-usage summaries at the top of **Reference Data**, **Reference
  Genomes**, **Tools**, and **Settings** (`Total`, `GUI App Data`, `Pixi & CLI`,
  and `Users Workspace`), plus inline folder size badges next to the current
  workspace and movable folder settings
  ([#2046, Tools size column, storage summaries, and Tools page refinements](https://github.com/WGSExtract/wgsextract-cli/pull/2046)).
- **My Genomes** is now the first page in the sidebar and lists your library:
  one row per person tested, with sample ID, sex, build, file count, size and
  which kinds of results they have (FASTQ, BAM/CRAM, VCF, RAW, FASTA), then
  **Microarray Singlets**
  ([#2047, My Genomes library page](https://github.com/WGSExtract/wgsextract-cli/pull/2047)).
- **Select** on an entry shows its name above **Basic / Advanced** and fills
  the BAM/CRAM, VCF, FASTQ and RAW file fields of every page with its default
  files. **×** clears the selection.
- The selected entry's files are listed with lab originals first. You can
  make a file the default, remove it from the entry, add a file, and set the
  entry's name, sex and first test date.
- **Add Results** scans a folder and proposes entries and singlets; add them
  one at a time or all at once. Lab folders are never written to.
- Bundle authors can list a page first with `"sidebarPlacement": "top"`,
  have an action set fields instead of running a command (`setFields`, with
  an optional `openPage`), keep such a value in a `hidden` control, and show
  a field's value above **Basic / Advanced** with a manifest `selection`.
- **My Genomes** shows each entry's depth, and each file's depth and reads,
  as measured by **Info**. Outputs made from an entry's files are saved in
  the entry's folder and listed with it
  ([#2071, My Genomes outputs and measurements](https://github.com/WGSExtract/wgsextract-cli/pull/2071)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.13.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.13.0)).
- Variant Calling has a single **Skip the GPU memory check** option. The
  microarray generator names **Nucleus Genomics** and shows **Allow missing**
  above its buttons. The RAW: Extract & Transform merge and diploid FASTA sections are
  collapsible, and **Report a problem** says a free GitHub login is needed
  ([#1868, variant-calling matrix and vcf merge](https://github.com/WGSExtract/wgsextract-cli/pull/1868)).
- The sidebar groups pages by kind of file, as the CLI groups its commands:
  **FASTQ**, **BAM / CRAM**, **VCF / gVCF** and **RAW** each have an
  **Analyze & Report** page and an **Extract & Transform** page, then
  **Explore**. The pages and their buttons are otherwise unchanged (formerly
  **Analyze: <type>** and **Extract: <type>**)
  ([#1937, file-type sidebar and info for any sample file](https://github.com/WGSExtract/wgsextract-cli/pull/1937)).
- Each Analyze & Report page starts with the CLI's `info`: **FASTQ: Analyze &
  Report** has a new **FASTQ Info** button (layout, lanes, runs, read counts,
  read length, base quality and platform), and VCF **Basic Info** and RAW
  **Identify Chip** and **Detailed Info** now run `info`, which hands the file
  to `vcf info` or `info chip`.
- **Nanopore Basecalling** moved from **RAW: Extract & Transform** to **FASTQ:
  Extract & Transform**: it turns POD5 signal into reads, not microarray RAW
  data.
- **Gene Region BED** is now the **Create Gene Region BED** section of
  **Workflows** instead of a page of its own.
- **Diploid Consensus FASTA (.dfna)** is on each page by what it starts from:
  **BAM / CRAM: Extract & Transform** has a new **BAM/CRAM -> Diploid FASTA**
  button that calls the gVCF and converts it in one run, **VCF / gVCF: Extract
  & Transform** converts a gVCF, and **RAW: Extract & Transform** keeps
  turning a .dfna back into a gVCF, in its **dFASTA to gVCF** section.
- In Advanced mode every collapsible section starts collapsed; **Generate
  Microarray** and **Change RAW File Build** no longer start open.
- Marked all three Diploid Consensus FASTA sections as Advanced-only and
  removed redundant per-page Reference Data Library pickers from BAM and VCF
  Inputs sections
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Renamed `wgse-deepvariant` to `deepvariant-WGSE` and `run_deepvariant` to
  `deepvariant` on the Tools page, treated host-installed non-removable tools
  such as native `java` and `multiqc` as pre-installed, and sorted optional
  tools strictly alphabetically without splitting by status
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Renamed caller-specific Variant Calling option labels across all locales and
  reordered `Clair3: model (optional)` and `DeepVariant: model` below
  `CNV baseline ploidy`
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Moved the Realign / Unalign action buttons onto a single row with the disk
  space estimate directly above them and grouped Advanced options into an
  `Additional Refinements` subsection below
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Basic mode now shows only Experimental labels. It names haplogroup and DNA-testing file actions by what they do, while Advanced mode retains the tool names and all certification labels.
- The main action in each section stands out from its alternatives. Time estimates use hours and minutes rather than a clock-like display.
- WGS Extract opens to BAM / CRAM on a fresh launch. First-run network consent
  uses a shorter summary over the dimmed app, with the same network defaults.
- Basic opens Jobs when the first job starts and shows the running count when
  collapsed. Advanced remembers expanded sections, opens sections with filled
  inputs by default, and adds **Expand all**.
- Settings uses plain app terminology. The shipped app hides **Load Bundle…**,
  which remains available for development and other bundles. Realign labels
  distinguish the option groups, and Subset shows formats before its buttons.
- **DNA-test files** now has its own sidebar page. Make microarray files for DNA-testing sites from a BAM, CRAM or VCF without scrolling through Extract & Transform. The available formats and export settings are unchanged.
- Updated the Tools page description and filter/sort tooltip across all four
  locales, added localized `Pre-Installed` tool group pills, and kept disabled
  row-action notes (`Install it yourself` / `Not available`) in hover tooltips
  instead of duplicating text below Actions buttons
  ([#2046, Tools size column, storage summaries, and Tools page refinements](https://github.com/WGSExtract/wgsextract-cli/pull/2046)).

### Fixed
- The desktop updater now enforces the saved network consent and Network mode
  before checking for or downloading updates, even if the request bypasses the
  web interface.
- Moving a workspace or library folder to another drive now keeps the original
  folder on the old drive. The app shows where to look for files that arrived
  or changed during the copy before you delete the original to free space.
- Development startup commands now detect missing or incompatible npm dependencies
  before building and show how to restore the locked dependencies. The check runs
  offline and never installs packages automatically.
- Disabled `GATK` and `DeepVariant` action buttons when not installed and
  disabled Variant Calling buttons when none of their row checkboxes are
  selected
  ([#1969, simplify diploid FASTA encoding and refine GUI tools, variant calling, and realign layouts](https://github.com/WGSExtract/wgsextract-cli/pull/1969)).
- Closing a job’s log tab no longer stops the job. Reopen its log from Jobs, or
  use **Stop job…** and confirm to stop it. If the server can’t confirm a
  submission, Jobs shows **Status unknown** instead of reporting a failure.
  New jobs may queue when several are already running so **Stop job…** stays
  available.
- Jobs now counts warnings on completed runs and links to their result cards.
- Reloading the app keeps the last 50 action summaries for each bundle. Run
  history does not save terminal output or let you resume a job.
- Screen readers announce the vendor and version of microarray formats, the file
  type of sidebar destinations, and the current page.
- Advanced section headers open and close with a click anywhere on the row or
  with Enter or Space. Selected sidebar labels meet AA text contrast in both
  themes. Tab skips certification badges and disabled actions. Disabled reasons
  appear below their buttons, and the page's **Command certification evidence**
  section gives keyboard users access to the evidence links.
- Pages that need the WGS Extract runtime show one setup card instead of repeated
  script errors. Run Setup opens the setup review without starting a download,
  and unrelated data errors still appear where they occurred.

### Security
- Keep extracted executable bundles in a private per-user cache and reject
  oversized archives or archives with too many entries.
- Preserve straight and typographic apostrophes as literal text in Windows
  administrator commands.

## [0.12.0] - 2026-12-01

### Added
- Tables on **Reference Data**, **Reference Genomes** and **Tools** sort by
  any column: click a heading for ascending, again for descending. **Default
  Sort**, beside the filter, restores the original order.
- Setup's first step checks for an app update. The desktop app's startup
  check fills it in, and **Rerun Setup** checks again, so one click shows
  whether the app itself needs an update.
- The Y-only and Y and MT extraction buttons can include the GRCh38
  Y-associated scaffold for YFull BAM uploads. Check **Include Y-associated
  contigs** to opt in
  ([#1721, Y-associated contig support](https://github.com/WGSExtract/wgsextract-cli/issues/1721)).
- Troubleshooting links in error notices, warnings and result cards open in the system browser when clicked. The desktop user guide explains how to choose an analysis and find help ([#1726, diagnostic links and guides](https://github.com/WGSExtract/wgsextract-cli/issues/1726)).
- Settings warns when a temporary, reference or output folder appears to sync
  to the cloud. You can still save the setting.
- **VCF Management** starts with **Index**, which becomes **Unindex** once the
  VCF has an index, then **BGZF**, which recompresses a vendor's gzip VCF
  so tools accept it (greyed out once a VCF is BGZF; **Index** waits for it),
  then **To VCF**, enabled when a gVCF is selected: it
  writes the gVCF's variant calls as a regular VCF. **Basic Info** says
  whether a file is a gVCF or a VCF.
- **Extract: FASTQ** has a new **FASTQ Management** section: **Merge FASTQs**
  finds a sample's other FASTQs from **FASTQ R1** and merges them as checked
  (**Merge lanes**, on by default, **Interleave pairs**, **Merge runs**), and
  **Split FASTQ** splits one by **Split pairs**, **Split lanes** or **Split runs**.
- Added a **Detailed Info** action under **Analyze: RAW** that runs
  `info chip --detailed`, displays a styled Result Card with per-chromosome
  calls, zygosity, reference/half-variant/variant rates, ploidy, and allele
  breakdown, and writes `<stem>_raw_info.html`
  ([#1822, microarray RAW Detailed Info](https://github.com/WGSExtract/wgsextract-cli/pull/1822)).
- **Compare Two Microarray RAW Files** action and Result Card under **Analyze:
  RAW**, running `wgsextract microarray compare` with XY PAR reconciliation,
  chromosome concordance breakdown, genotype distribution, and inline
  mismatches when fewer than 100
  ([#1840, pairwise microarray RAW file compare](https://github.com/WGSExtract/wgsextract-cli/pull/1840)).
- **Extract: RAW** now includes **Merge Microarray RAW Files** to combine 2 to
  10 microarray RAW files into a single superkit in selected vendor formats
  (23andMe, AncestryDNA, FamilyTreeDNA, or MyHeritage), with conflict policy
  options and an inline summary result card
  ([#1849, Extract: RAW microarray merge](https://github.com/WGSExtract/wgsextract-cli/pull/1849)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.12.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.12.0)).
- The sidebar is reorganized by what a page does with each kind of file.
  **Analyze** has **FASTQ**, **BAM/CRAM**, **VCF** and a new **RAW** page;
  **Extract** has **FASTQ**, **BAM/CRAM**, **VCF** and **RAW**; **Explore**
  has **Genome viewer**, **Gene page**, a new **Gene Region BED** page and
  **Workflows**. The **Microarray**, **Ancestry** and **Annotate** pages are
  split among them: haplogroups, genotyping and Y-STRs go to Analyze:
  BAM/CRAM, microarray generation to Extract: BAM/CRAM, chip identification
  (now in Basic) to Analyze: RAW, and trio and VEP analysis to Analyze: VCF.
  Each page's heading names its group, such as **Analyze: BAM/CRAM**.
- Coverage buttons have their own **Breadth of Coverage** section, and **Info
  Commands** is now **Information**, where **Identify Reference** also lives.
  **Repair FTDNA VCF** (now in Basic) and **Variant Table** form a new **VCF
  Management** section, and **Phase VCF** has its own BAM/CRAM input.
- **Standard UI Options** can be collapsed and starts collapsed. **Users
  Workspace Settings** is now available in Basic mode too, collapsed by default.
- The app version under its name turns red when it is out of date. A
  development run shows the latest release's version followed by **Dev**, and
  always counts as out of date. A release found with **File > Check for
  Updates** also turns it red, even when you choose **Not Now**. **Rerun
  Setup** leaves an update that is downloading, installing or already
  downloaded as it is.
- **Network mode** moved to the bottom of **Setup**, with its explanation in
  a tooltip. **Off** is now the single switch for all network activity,
  including the update checks at startup and during setup, and the top-left
  badge reads **NETWORK OFF** while it is on. Below it, **Allow check for
  updates** (on by default, turned off by **Not now**) stops only the update
  checks, so **Low** can run without them.
- The first-launch dialog explains that **Not now** leaves WGS Extract unable
  to run commands until setup runs, and that only Network mode Off blocks all
  network activity.
- The users workspace location now heads **Users Workspace Settings** as
  **Current {{usersWorkspace}}** and **Change {{usersWorkspace}}**.
- **Output Directory** shows `{{inputs}}/WGSEv6` while it is empty, as a
  reminder of the default.
- **To Unaligned BAM** and **To FASTQ** (formerly **Unalign to FASTQ**) are
  available in Basic mode under **Realign/Unalign BAM/CRAM**. **More BAM Tools**
  is now **Merge BAM/CRAMs**.
- An unaligned BAM (uBAM) is recognised when it is loaded: **Sort** and
  **Index** stay disabled for it in both modes, with a tooltip saying why, and
  never turn into **Unsort** or **Unindex**; **To Unaligned BAM** is hidden.
  The **Basic Info** and **Detailed Info** cards label it an unaligned BAM.
- **Unsort** writes a copy sorted by read name, each read beside its mate,
  instead of only marking the header unsorted.
- **Variant Table** and its options move from **VCF Management** to a section
  of their own, last on **Extract: VCF**.

### Removed
- The **Privacy mode** checkbox and the **Network & Privacy** section.
  **Check for updates at launch** became **Allow check for updates** and keeps
  its saved choice; Privacy mode on reads as unchecked.
- The **Reference Genome**, **Input VCF**, **Mother VCF**, **Father VCF** and
  **Haplogrep JAR Path** settings. Choose inputs on each command's page;
  Haplogrep is part of the installed CLI.

### Fixed
- Actions keep showing progress and can still be cancelled when the local
  job server's event streams are busy
  ([#1711, local server hardening](https://github.com/WGSExtract/wgsextract-cli/issues/1711)).
- Closing the desktop app, including with Cmd+Q on macOS, stops its background
  server without freezing the window.
- On macOS, **File > Uninstall** sits above the separator and leaves app data
  untouched if the app cannot be moved to the Trash.
- Restore readable action icons and keep command output resizable with the sidebar
  collapsed. Both splitters support the keyboard and stop dragging when interrupted.
- Remove stale tooltips on redraw, prevent duplicate event handlers, and let users
  retry a failed update check without accidentally starting the installer twice.
- Refresh stale action checks and setup results, open the first selected file in
  the read viewer, and report when a remote file changes during use.
- Confirm setup downloads without blocking the interface and check the correct
  app-data folder on case-sensitive systems.
- Screen readers now announce the names of icon-only actions. The Setup and
  action confirmation dialogs keep keyboard focus inside, close with Escape,
  and return focus to the initiating control or Setup banner.
- The desktop updater, dialogs, native menus, and associated accessibility
  labels now follow the selected interface language.
- Update downloads with no reported size no longer announce a misleading 0%.

### Security
- Desktop updates are cached privately and checked again before installation.
  The desktop window also blocks navigation away from its local app server.

## [0.9.0] - 2026-11-28

### Added
- Open an hg19 or hg38 Gene page result in gene.iobio after reviewing its
  licence and confirming each launch. The hand-off sends the gene symbol and
  reference build, not sample files or IDs ([#1113, gene.iobio integration](https://github.com/WGSExtract/wgsextract-cli/issues/1113)).
- **Privacy mode** under Settings → Network & Privacy pauses the app's
  automatic network activity. While it is on, a red **PRIVACY** badge shows
  under the app's name; its tooltip says where to turn it off
  ([#1548](https://github.com/WGSExtract/wgsextract-cli/pull/1548)).
- Gene page now checks required reference files (CRAM reference genome and RefSeq Gene Maps, excluding missing VCF annotations) before running and offers **Cancel**, **Continue**, or **Install and Continue**, with a dedicated sidebar icon ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- Commands with fresh permanent outputs on disk now reuse them directly: result cards open immediately with a **Force Run Again** button, HTML reports open directly, and output-only commands prompt **Cancel** vs. **Force Run Again** (passing `--force` or `--restart` where supported) ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- Separated desktop end-user documentation (`gui/docs/`) from developer documentation (`gui/devdocs/`), added user guides for Basic/Advanced mode, Reference Data, Reference Genomes, Tools, Settings, and Desktop Privacy, and documented the CLI-vs-GUI privacy and network boundary ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- Inline errors, result notices, result summaries, and terminal output now turn `https://wgse.bio/...` URLs and repository doc references into clickable browser links ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- On first launch, WGS Extract asks before going online. Choose **OK** to
  continue setup and enable update checks at launch, or **Not now** to stay
  offline and open **Settings → Network & Privacy**
  ([#1591, network principles](https://github.com/WGSExtract/wgsextract-cli/issues/1591)).
- Network & Privacy settings show whether the OS reports a metered or
  constrained connection. Automatic mode uses Low on those connections and
  asks before setup downloads. You can also choose Full, Low, or Off.
- Basic and Advanced tools show the CLI’s certification level. Hover over or
  focus a badge to see what the level means, or select it to see the command’s
  evidence.
- Tools, Reference Data and Reference Genomes each have a keyword filter on
  their title line. Typed words match a row's name, tags, status or shown
  columns, such as a build on Reference Genomes ([#1628, library sort and filter](https://github.com/WGSExtract/wgsextract-cli/pull/1628)).
- The Tools page shows the computer the CLI runs on: operating system and
  version, architecture, CPU cores and threads, memory, and free disk space
  where WGS Extract keeps its files ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).

- The Tools page has a "Hide mandatory and pre-installed" checkbox beside its
  filter, checked by default. A mandatory or pre-installed tool that is
  missing stays in the list ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).
- The Tools page installs Dorado. Its Install button first shows Dorado's
  licence, the Oxford Nanopore Technologies PLC. Public License Version 2.0
  (research use only), and installs only when you choose **Accept and
  install**. PLINK 2 now has an Install button too
  ([#1658](https://github.com/WGSExtract/wgsextract-cli/pull/1658)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.9.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.9.0)).
- The gene.iobio consent dialog now lists the local files used for the current gene result and which indexes to select on the website. The browser link still sends only the gene and reference build ([#1113, gene.iobio integration](https://github.com/WGSExtract/wgsextract-cli/issues/1113)).
- After Setup, the desktop app launches the installed CLI without starting Pixi
  for every call. Older runtimes and explicit Pixi overrides retain the offline
  Pixi launcher ([#1506, CLI startup](https://github.com/WGSExtract/wgsextract-cli/issues/1506)).
- The desktop app starts its installed CLI without loading the subprocess
  fallback unless the cached activation fails.
- When **Check for updates at launch** is enabled and Privacy mode is off,
  the desktop app offers newer releases in the sidebar. A failed startup
  check shows nothing. **File → Check for Updates…** still checks on request.
- Running the app from a source checkout (`make run`, `make tauri`,
  `npm run dev`) keeps its own data folder, `WGSExtract-gui-dev`, so it no
  longer replaces the installed app's copy of the bundle or its CLI runtime.
  It also keeps its own users workspace, `~/wgs-extract-dev`.
- Removed the inline **View reads** button below BAM/CRAM selectors and removed the redundant **Reference Genome** dropdown from the Microarray page (automatically detected from the BAM/CRAM) ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- Removed the angled "AI written" corner banner from both documentation sites ([#1550, GUI UX, user docs, and rendered HTML docs](https://github.com/WGSExtract/wgsextract-cli/pull/1550)).
- In Basic mode, the BAM page's Sort and Index buttons stay visible but are
  disabled, with a tooltip saying why, when the file is already coordinate
  sorted or indexed. Sorted is now read from the file's header (`SO:coordinate`)
  rather than guessed from its name, and the status refreshes after a command
  finishes or the mode changes.
- Outputs go to a `WGSEv6/` folder beside the input, with manifests in
  `WGSEv6/manifests/`; existing `wgse/` folders keep being used.
- Desktop pages and tools use genomics icons for file formats and analysis
  tasks. Standard controls and Emoji mode keep their existing icons.
- The Tools page labels optional tools that ship with WGS Extract, such as
  fastp, FastQC, samblaster and minimap2, "pre-installed" instead of
  "optional", since they can't be removed on their own ([#1621, VariantQC and Tools labels](https://github.com/WGSExtract/wgsextract-cli/pull/1621)).
- The Tools page no longer shows a certification badge beside each tool's
  Install, Uninstall or check button. The badge was the rating of the
  dependency manager, not the tool, so Java 17 and DISCVRSeq appeared
  Experimental ([#1621, VariantQC and Tools labels](https://github.com/WGSExtract/wgsextract-cli/pull/1621)).
- The Tools page lists installed tools first (mandatory, then pre-installed,
  then the rest), then missing tools, then tools not available on this
  platform. Reference Data lists installed resources before missing ones.
  Each group is alphabetical ([#1628, library sort and filter](https://github.com/WGSExtract/wgsextract-cli/pull/1628)).
- In Basic mode the Tools page leaves out tools that only Advanced features
  use ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).
- Tools, Reference Data and Reference Genomes come back at once when you
  return to them: their lists are kept until an install, download, uninstall
  or other change that affects them, or until the app restarts ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).
- A "not available" tool's row says why it can't be had on this computer.
  A tool's tooltip no longer repeats the row's note ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).

### Fixed
- Reference Data shows the installed bootstrap version, current download size,
  and an update badge for older installations. The reference path shows the
  actual folder, and the Gene page sidebar label stays on one line beside its icon.
- Switching between Basic and Advanced always redraws the page, even when
  saving the choice fails ([#1657, Tools page follow-ups](https://github.com/WGSExtract/wgsextract-cli/pull/1657)).
- Setup can initialize the reference library with the older v0.8.10 CLI,
  which predates the new network-mode options. Local commands still run in
  Low Data and Off modes; the bundled CLI uses its own download consent
  ([#1674, bundled CLI setup](https://github.com/WGSExtract/wgsextract-cli/issues/1674)).
- After a desktop app upgrade, Setup now offers to install the CLI version
  required by the app. On Windows, a failed CLI upgrade restores the previous
  installation. Your workspace and settings stay in place.

## [0.8.10] - 2026-11-24

### Added
- The Microarray page keeps **CombinedKit v3** alongside **CombinedKit v5** (expanding v3), places `23andMe v1/v2` before `v3` and `FTDNA v1 (Affy)` before `v2` on their main rows, puts FTDNA's GRCh38 Y formats (`v2y`, `v3y`, `v4y`) on a dedicated **FTDNA (Y only, Build 38)** row, exposes the consumer vendor formats from [#1107 (Microarray: letter-named vendor variants and CombinedKit v5)](https://github.com/WGSExtract/wgsextract-cli/pull/1107) (AncestryDNA `v2ab`, `v2cd`, `v2e`; FamilyTreeDNA `v4`; MyHeritage `v3`; `tellmeGen`, `Genera`, `MTHFR Genetics`, `meuDNA` `v1`/`v2`, `SelfDecode`, and `Nucleus`), and removes the dropped minor date/size variants and standalone `ancestry_v2`.
- A result's findings (Personal Report) and mtDNA haplogroup variants are listed under it, each with **Show in viewer** at its own position on the sample's BAM, CRAM or VCF. The viewer opens a row's contig in the matched reference's spelling (`chr1` or `1`, `chrM` or `MT`), opens ClinVar and ACMG findings only on a reference of their evidence's build, and opens Haplogrep's rCRS positions only on a mitochondrion whose sequence is the rCRS (not hg19's Yoruba or T2T's CHM13 chrM). A row without a single position, or whose sample file is missing, unindexed or outside My Genomes, shows a disabled link with the reason; `POST /api/viewer/check` checks the file without granting any bytes ([#1161, viewer links from result tables](https://github.com/WGSExtract/wgsextract-cli/issues/1161)).
- A **Gene page** in the WGSExtract sidebar: enter a gene symbol to see its RefSeq transcripts and exons, your variants in it (consequence, ClinVar, gnomAD, research-only ACMG; filters for rare and damaging, ClinVar P/LP and ACMG P/LP; **Export TSV**) and read depth over each exon against a callable threshold, all from `wgsextract info gene` on this computer. Missing data names the command that provides it; **Open in genome viewer** shows the gene with the new **RefSeq transcripts** track ([gene-page.md](https://github.com/WGSExtract/wgsextract-cli/blob/v0.8.10/gui/docs/gene-page.md), [#1166, offline gene page](https://github.com/WGSExtract/wgsextract-cli/issues/1166)).
- VCF Info, VariantQC, Granite-QC, and multi-VCF picker actions, provenance tooltips on Reference Data/Genomes/Tools tables, and genome viewer rsID and annotation tracks ([#1463, VCF Info/QC/Viewer tools](https://github.com/WGSExtract/wgsextract-cli/pull/1463)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.8.10` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.10)).

### Fixed
- The genome viewer's file endpoints answer a `HEAD` without a `Range` with `200` and the file's full size for files over 32 MiB too, instead of `416`; whole-file `GET`s keep their 32 MiB limit ([#1227](https://github.com/WGSExtract/wgsextract-cli/issues/1227)).
- Two settings saves at once, from two windows or from the app and the CLI, no longer lose one of the changes: each save takes a lock the CLI shares and merges into the file as it is ([#1230, lost concurrent settings saves](https://github.com/WGSExtract/wgsextract-cli/issues/1230)).
- A run, setup or workspace move whose window disconnected before its progress stream began no longer starts, instead of running (and holding the workspace) with nobody listening; a progress write waiting on a stalled window always settles when the stream is cancelled ([#1234, backpressured progress on disconnect](https://github.com/WGSExtract/wgsextract-cli/issues/1234)).
- Moving the users workspace or a library folder keeps the symbolic links in it working, on the same disk or to another one. A link to a file inside the moved folder now points at that file's new place (a relative link stays relative), instead of at the old folder; a link to something outside the folder still points there, and is moved as a link, never copied in. Windows folder links fall back to junctions when symbolic links aren't allowed ([#1239, links broken by a move](https://github.com/WGSExtract/wgsextract-cli/issues/1239)).
- Moving the users workspace or a folder named in Settings now asks you to
  retry if a command or save is still running, instead of risking lost changes
  or output in the old folder. A refused move does not interrupt the steps
  of an already-running CLI workflow.
  ([#1322, workspace move coordination](https://github.com/WGSExtract/wgsextract-cli/issues/1322))
- Settings refuses a move if the user's workspace, the library folder being moved, or the chosen destination is itself a symbolic link or Windows junction. The error names the link and its target; nothing is moved or changed. To relocate a linked folder, move its target manually and update the setting. For a linked destination, select the actual folder instead of its link. Links inside the folder being moved are unaffected ([#1340, moving a linked folder](https://github.com/WGSExtract/wgsextract-cli/issues/1340)).
- The next job starts a fresh local job server after all running processes are stopped
  ([#1459, job server restart](https://github.com/WGSExtract/wgsextract-cli/issues/1459)).

## [0.8.9] - 2026-11-21

### Added
- A built-in genome viewer: **Genome viewer** in the sidebar, or **View reads** beside a BAM/CRAM/VCF input, shows reads and variants with the matching installed reference, offline. BAM, CRAM and indexed VCF/gVCF results get **Show in viewer**; a single-region **Extract custom** result opens at its extracted locus. It adds local BED, bedGraph and bigWig tracks, installed RefSeq gene spans with gene-symbol search and installed cytobands, and **Connect and view remote file** views files on a WGS Extract server after consent to each transfer ([genome-viewer.md](genome-viewer.md)).
- A **Tools** page, below Reference Genomes, lists every mandatory and optional tool from the dependency check (`wgsextract deps list`): whether it is installed, its version and the Pixi environment it comes from. Optional tools packaged in Pixi environments of their own get **Install** (`wgsextract deps install`) and **Uninstall** (`wgsextract deps uninstall`, after a confirmation naming every tool that environment provides); a tool this computer can't have shows **Not available**, and one the user installs (plink2, Dorado) **Install it yourself**, each with the reason as its tooltip.
- An action that needs a missing optional tool (FastQC with MultiQC merging, `vcf gatk`, `score pgs --plink2-check` and the like) opens the missing-prerequisites dialog as a missing genome does, with **Install and Continue** when the app can install the tool.
- A data source may declare `timeoutSeconds` (15 by default).
- Analysis actions show their result when the run ends, even while the terminal is collapsed. An action with `resultCard: true` gets a result card: the self-contained page `wgsextract --card` writes, with the printed result, warnings, outputs, tool versions and input file. It pops up over the app, naming the `.card.html` it is shown from, and **View Card** shows it again. An action with `openOutput` opens a report its tool wrote in the system's default app. The manifest's `resultDocument.cardArguments` asks commands for the card, and jobs get `?card=1`. WGSExtract shows cards for its info, coverage, identification, haplogroup, Y-STR, typing, VCF QC, trio, full-analysis and manifest-verification actions. It opens the FastQC (MultiQC when made), FastP, MultiQC, Personal Report and PharmCAT reports.

### Changed
- Bug-report actions stay off until setup succeeds; setup checks an already installed Pixi and stops, naming its path and version, when it is too old.
- Bump the bundled WGSExtract CLI installer target to `v0.8.9` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.9)).
- Actions take an `advancedTitle`, shown instead of `title` in Advanced mode. WGSExtract's Variant Calling **Default** button is now **BCFTools** in Basic and **BCFTools, Delly** in Advanced, naming the callers each mode can run (Advanced adds SVs and CNVs, called with Delly).

## [0.8.8] - 2026-11-18

### Added
- In Advanced mode each titled section starts collapsed to its header row, with a down arrow on the right to open it and an up arrow to close it again. Sections marked `"collapsible": false` stay open; WGSExtract uses this for its Inputs sections. `"collapsible": "open"` sections start open instead; WGSExtract uses this for Generate Microarray Target Formats.
- Checkbox groups take `"layout": "inline"`: the options side by side, and consecutive inline groups share one row.
- WGSExtract can write a gVCF: the Extract page's Variant Calling section has a **gVCF** checkbox for the Default, GATK and DeepVariant callers.
- WGSExtract's Consensus Genome section describes what it writes and what input works best.
- A data source can name a `transform`, an export of an ES module in the bundle that maps the JSON its command prints to the payload the app shows ([devdocs/data-sources.md](../devdocs/data-sources.md)). WGSExtract's reference genome dropdowns and Reference Genomes table now read `wgsextract --json ref library --list` through one, and its `list-reference-genomes` scripts, which read the CLI's catalog file from inside its install, are gone. The table and dropdowns show the same genomes, states and sizes as before.
- Data sources take `optionalArguments`, as action commands do: a group is left out when a placeholder in it is empty.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.8.8` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.8)).
- Workspace migration refuses symlink/junction aliases of the same physical folder before removing old state. Legacy My Genomes settings now move their actual library contents, and bundle test runs expand direct users-workspace placeholders against their separate users root.
- Folder-move dialogs now take keyboard focus, contain Tab navigation, cancel with Escape and return focus to the initiating control without restoring a cancelled edit.
- Reference-library setup explicitly selects the configured Reference Data library rather than inheriting the last selected reference FASTA.
- Packaged desktop resources include the production TOML parser. Bound library folder changes show their move confirmation in a dialog available on every page, including Basic mode.
- WGSExtract's Variant Calling section replaces the SNP Call, InDel Call, SV Call and CNV Call buttons with **SNP**, **InDel**, **SV** and **CNV** checkboxes and one **Default** button, which runs `wgsextract vcf call` for the checked types, each into its own VCF. **gVCF** writes SNPs and InDels as one gVCF instead, and **Merged** combines everything into one `variants.vcf.gz` (or `variants.g.vcf.gz`) in place of the separate files; both sit on the checkbox row, in Basic too. The buttons (FreeBayes, GATK and DeepVariant beside Default) follow the checkboxes, and the rest of the section's settings sit below them under **Additional options**, in Advanced.
- WGSExtract's Ancestry Inputs holds only the BAM/CRAM. A new **Haplogroup Analysis** section, shown in Basic too, has the Run Yleaf and Run Mito Haplogrep buttons at its foot, below their options (Advanced only). Y-STR Repeat Counts and its options move to their own Advanced-only section.
- WGSExtract's Run Haplogrep button is now Run Mito Haplogrep.
- WGSExtract's Extract sections are renamed Subset BAM/CRAM, Realign BAM/CRAM, Phase VCF and Create Gene Region BED.
- Settings' Setup section can collapse to its header, in Basic and Advanced; it starts collapsed once setup has run and open before then, while it runs or after a failure.
- WGSExtract's Library Paths sections (My Genomes, Reference Data, Reference Genomes) show in Basic too and stay open, like the Inputs sections.
- WGSExtract calls the dataset library the My Genomes library, and new workspaces keep it in `mygenomes`.
- WGSExtract's FASTQ page moves the MultiQC checkbox and the FastQC and fastp buttons from Inputs into a new **Analysis** section, and Aggregate FastQC reports becomes a section of its own.
- WGSExtract's Microarray page moves its quality and output options (Minimum genotype quality through QC minimum depth) from Inputs to an Advanced-only **Additional Refinements** block after the Generate button. Its sections are renamed Analyze a Microarray RAW Data File (now above the formats) and Generate Microarray Target Formats.
- WGSExtract's Genotyping from BAM/CRAM section says what it holds and that microarray genotyping has its own page.
- WGSExtract's VCF page shows the VCF input in its Inputs section, since every section's commands use it.
- The workspace splits in two. `{{bundleWorkspace}}` (the app's copy of the bundle, its saved state and run logs) goes back to the app's data folder, where the user never moves it. The new `{{usersWorkspace}}` (manifest `defaultUsersWorkspace`, WGSExtract's `~/wgs-extract`) holds the settings file and the folders the user manages: the My Genomes library and, with the app-installed CLI, the Reference Data and Reference Genomes libraries and the temporary folder. The Settings page's **Bundle Workspace Location** is now **Users Workspace Location**, and moves the users workspace; changing one of those folders under **Users Workspace Settings** (formerly **Edit Settings File**) asks whether to move what is in it too (setting `moveContents`). The workspace kept in `~/wgs-extract` by 0.8.5 to 0.8.7 becomes the users workspace on the first start, keeping its files; the bundle's copy and state move to the app's data folder. Uninstalling removes the bundle workspace and asks before deleting the users workspace. Scripts get `WGSEXTRACT_GUI_USERS_WORKSPACE`, and `bundle-test-cli` takes `--users-workspace`. Saving settings now keeps keys the editor doesn't show, which the CLI may have saved.
- WGSExtract leaves the Output Directory unset by default: commands use the CLI's default `wgse` folder beside their input files from the lab. Only Advanced mode can set a GUI override. A config setting can be `advancedOnly`: hidden and omitted from GUI command overrides in Basic, without erasing its saved value or changing CLI defaults. Saving visible settings preserves omitted advanced settings.
- Setting-folder moves refuse sources containing either workspace, the bundle source or any settings editor's config file, including through symlinks. Moving the whole users workspace remains available through Users Workspace Location.
- WGSExtract's Dataset Library is now the My Genomes library: the `mygenomes_library` setting (the CLI still reads `dataset_library`) and a `mygenomes` folder. An existing `datasets` folder stays where it is, preserving saved input paths.
- The Settings page shows Setup, **Standard UI Options** (formerly Standard Options), then Dependency Checks, Report a Problem, Users Workspace Location and Users Workspace Settings, the last four closed until opened. A page section can say `"collapsed": true` to start closed in Basic too; it uses the shared section toggle.
- The rest of the GUI for CLI name goes: the app and its docs call themselves WGS Extract GUI, and internal names (window events, temporary folders, browser storage keys, the npm and Python package names) use `wgsextract-gui`. The workspace marker reads `WGS Extract GUI workspace`; workspaces marked by earlier releases are still recognised and get the new marker on the next start. The window layout (sidebar and terminal sizes) is remembered under new keys, so it resets once. Developer tools keep Node in `~/.local/share/wgsextract-gui-dev` and their caches in `wgsextract-gui-dev`, so `make setup` downloads Node again once.
- The command output pane is now the Jobs pane. Its first tab, **Jobs** (formerly Main), lists every job run this session, newest first: its tab, outcome (running, succeeded, finished with warnings, failed or cancelled), start time and main input file. Clicking a job opens its tab at the right end of the row, reopening it if it was closed. As job tabs pile up, the newest stay next to the copy and hide buttons and the oldest drop off the left, so those buttons are never pushed out of view. While the Jobs list itself shows, the row holds only the Jobs tab, since the list's rows repeat the job tabs. Hiding the pane keeps its row of job tabs, and the arrow at its end turns up to show it again; the floating terminal button is gone. Basic mode starts with the pane collapsed; Advanced reopens it as it was last left.
- An action can name its main input with `primaryInput` (a placeholder), shown in the Jobs list's File column; without it the list shows the first file path control the command uses. WGSExtract sets it where that would be an output or a folder (MultiQC, Generate Batch, reference downloads).
- WGSExtract's Datasets page is now **My Genomes**.
- WGSExtract's Reference Genomes delete button runs `wgsextract ref library --delete`, and its `delete-reference-genome` scripts are gone. It asks first and refreshes the table as before; it now also removes the bwa-mem2 index, dense suffix-array files and run manifests, and refuses while another run is building the genome's bwa index.
- WGSExtract's My Genomes test genome buttons run `wgsextract ref test-genome --install` and `--delete`, and the `test-genome-library` scripts are gone. Installing still downloads the SHA-256-pinned zip into the dataset library's `.downloads` folder (now resuming an interrupted download) and unpacks it with its `genome-config.toml`; deleting still removes both, and now unlinks a linked dataset folder instead of refusing.
- WGSExtract's last wrapper scripts are gone: Unalign to FASTQ runs `wgsextract bam unalign` (which now names the FASTQs `<input>_R1.fastq.gz` and `_R2` itself), FastQC runs `wgsextract qc fastqc --r2 … --multiqc`, the BAM page's Detailed Coverage button reads `wgsextract --json info calculate-coverage --status` through `transforms/coverage-status.mjs`, and the library, microarray, VCF and My Genomes sections read `wgsextract ref status --values` directly. FastQC runs now also save a result document.

## [0.8.7] - 2026-11-11

### Added
- Bundles can declare a `prerequisites` check that runs before an action. When the action needs data that isn't installed, it doesn't start; a dialog names what is missing and offers **Install and Continue**, **Continue** (after installing it yourself; the app checks again) or **Cancel** ([devdocs/prerequisites.md](../devdocs/prerequisites.md)). WGSExtract checks with `wgsextract ref needs`, so running Info, variant calling, extraction and the rest on a CRAM whose reference genome (for example hs37d5) isn't installed offers to install it first, as the old WGS Extract did. The VCF annotation commands do the same for their annotation data.
- Options can give `groupTooltip` and `categoryTooltip`, shown beside their group's heading or row title and their category's heading. WGSExtract's Microarray formats use them for Consumer Tests, Reich Lab and AADR; the AADR file-format note moves from the section description to Reich Lab.
- A settings file (`configFile`) can list `previousPaths`. On load the app moves the file from the first that exists to its declared path, removes the old folder if that leaves it empty, and treats a saved choice of an old path as the declared one.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.8.7` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.7)).
- The app keeps its own data in `WGSExtract-gui` in the platform's app data folder (`%LOCALAPPDATA%\WGSExtract-gui`, `~/Library/Application Support/WGSExtract-gui`, `~/.local/share/WGSExtract-gui`), and setup installs the WGS Extract CLI there (`runtime/wgsextract-cli`) instead of in the workspace, so the workspace holds only the user's files and moving it no longer reinstalls the CLI. Bundles reach the folder as `{{appData}}` and their scripts as `WGSEXTRACT_GUI_APP_DATA`. The desktop app's identifier is `dev.wgsextract-gui` (its webview data and logs). Environment variables are renamed from `GUI_FOR_CLI_*` to `WGSEXTRACT_GUI_*` (`GUI_FOR_CLI_APP_SUPPORT_NAME` is now `WGSEXTRACT_GUI_APP_DATA_NAME`), and the uninstall CLI's `--app-support-name` is now `--app-data-name`, optional. Installs up to 0.8.6 migrate on the first start: the app's settings come over from `dev.guiforcli.web.embed.wgsextract`, setup is offered again since its CLI is gone, and once it has installed the CLI in the new place it removes the old one from the workspace (on Windows, with its Pixi environment). The Windows installer removes a 0.8.6 app installed in another folder than the new one.
- WGSExtract's `config.toml` moves from `<workspace>/settings/` to the workspace folder itself (`~/wgs-extract/config.toml` by default), and the `settings` folder goes. Existing installs' files move on the next start. A relative path in it, such as a custom Y tree's `tree = "mytree.json"`, now means a file in the workspace folder.

### Fixed
- Linux AppImage: setup, actions and uninstall no longer run with the AppImage's library and tool paths (`LD_LIBRARY_PATH`, `PATH`, `PYTHONHOME` and the like). The system's programs loaded the image's older libraries instead of their own, so setup failed on newer systems such as Ubuntu 26.04 (`libcrypto.so.3: version 'OPENSSL_3.3.0' not found`).
- Windows: saving settings no longer fails with `EPERM` when another program has the file open for a moment, such as the CLI reading its `config.toml` or a virus scanner. The save retries for up to about two seconds.

## [0.8.6] - 2026-11-09

### Added
- A Basic / Advanced mode switch in the sidebar, saved with the app's state. Pages, sections, controls, options, actions, columns and library rows can be marked `advancedOnly`; Basic runs commands with hidden settings at their defaults. Sections can be `subsection`s, dropdowns take `emptyText`, and checkbox groups can lay options out in vendor rows (`layout: "rows"`).
- WGSExtract: Advanced mode covers the CLI's remaining user options, with a new Workflows page. Detailed Coverage shows the depth bins; Extract has MT-only, Y-only, Y and MT, and Autosomes and X buttons; Library Install buttons turn into Delete.

### Changed
- WGSExtract's Library page splits into Reference Data and Reference Genomes, and a new Datasets page (just above Reference Data) holds User Datasets: the Dataset Library folder (`dataset_library`, formerly `genome_library`; new installs use `<workspace>/datasets`), the Test Dataset and Example Datasets. A new Reference Genomes Library setting (`reference_genome_library`, new installs `<workspace>/genomes`) holds only the reference genomes; existing installs keep their folders. The Manage Reference Genomes table shows sizes for FTP-hosted genomes too. Downloading Example Datasets over 25 GB (every example, about 441 GB, or a large tag) asks first. Manage Reference Data's buttons show in Basic; Annotate moves above Workflows.
- WGSExtract pages reorganised around Inputs sections; Align, Realign and Variant Calling move to Extract and VCF annotation to the VCF page.
- Languages trimmed to English, French, German and Brazilian Portuguese (`pt-BR`); other Portuguese locales fall back to it.
- Bump the bundled WGSExtract CLI installer target to `v0.8.6` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.6)).

## [0.8.5] - 2026-11-07

### Added
- Bundles can declare a local `jobServer`, and actions can carry a `serverOperation`. Those actions then run as jobs on the server, with live progress and clean cancellation, and run their command when the server isn't available ([devdocs/job-server.md](../devdocs/job-server.md)). The WGSExtract bundle runs its coverage actions on `wgsextract serve` once its bundled CLI supports `serve --ready-json`; until then they run their commands.
- Bundles can declare which commands print a JSON result document (`resultDocument`). The app then lists the files a run wrote with **Open** and **Show in Folder**, shows its warnings and key metrics, shows a refused option next to the action, and offers **Open Setup** when a tool is missing ([devdocs/result-documents.md](../devdocs/result-documents.md)). Bundle test plans can check the document with `expectedResult`. The WGSExtract bundle reads its `wgsextract` actions' documents through `--result-file`, and its wrapper scripts exit 2 when they refuse an input ([#529](https://github.com/WGSExtract/wgsextract-cli/issues/529)).
- WGSExtract controls for CLI `v0.6.6`: DeepVariant model selection including `ONT_R104`, SV long-read modes and tandem-repeat BED, Clair3 and methylation pileup (hidden on Windows), Y-STR panels, variant tables, and a redacted bug-report preview. New options start unset, so automatic Nanopore detection and `config.toml` defaults keep applying.
- WGSExtract's Settings page has **Open Bug Report on GitHub** next to **Preview Bug Report**. After a confirmation, it runs `report-issue --open` on the same run, with your description, and your browser opens GitHub's pre-filled new-issue form. The redacted report reaches GitHub in the link, but no issue is created until you submit it there ([#528](https://github.com/WGSExtract/wgsextract-cli/issues/528)).
- Page sections accept `visibleWhen`, and conditions can read the built-in `hostPlatform` placeholder (`windows`, `macos`, `linux`, or `posix`).
- Commands and conditions can name the last action run in the app, and the last failed one, with `{{lastResultDocumentPath}}` and `{{lastFailedResultDocumentPath}}` ([devdocs/result-documents.md](../devdocs/result-documents.md#the-last-run)). WGSExtract's **Preview Bug Report** uses them, so it describes the action you ran rather than a background library check.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.8.5` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.8.5)).
- The WGS Extract workspace now defaults to a visible `wgs-extract` folder in your home folder, not the app's data folder, and holds temporary files and run logs too. The Settings page can move it, with its contents, to another disk; setup then reinstalls the CLI runtime there. Paths inside it are shown as `{{bundleWorkspace}}/...`. Existing workspaces are not moved over: run setup again. Run logs keep the newest 100 runs. If a folder or file of yours is already called `wgs-extract`, the workspace goes in `wgs-extract-2` instead.
- Uninstalling asks before deleting the workspace, wherever it is. That includes one left in the app's data folder, which deleting the app's data now keeps; a silent uninstall keeps them all.
- Bundle WGSExtract CLI `v0.6.6`: Oxford Nanopore reads are detected automatically, keep their methylation tags through alignment, and get Nanopore-tuned calling (DeepVariant ONT model, Sniffles structural variants, optional Clair3), plus CpG methylation pileups. Also adds native Linux ARM64, Y-STR genealogy panels, queryable variant tables (TSV/SQLite/Parquet), depth-aware confidence labels, `report-issue` for redacted bug reports, and easier help; DeepVariant now accepts CRAM 3.1 input and bounds its whole-genome memory use, and whole-genome realignment streams without FASTQ intermediates ([CLI release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.6.6)).
- Bundle WGSExtract CLI `v0.6.5`: fresh Windows installs work again and invalid configuration values produce clear warnings. Includes the v0.6.4 opt-in MultiQC, expanded microarray/AADR exports and targeted Y analysis, streamed eligible small paired realignment, and safer downloads, outputs and Windows cancellation ([v0.6.5 release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.6.5), [v0.6.4 features](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.6.4)).
- Bundle WGSExtract CLI `v0.6.3`: alignment output no longer depends on thread count, BWA-MEM2 sorts in less memory, alignment checks memory before starting and falls back to BWA when MEM2 won't fit, long jobs show memory and disk estimates up front, and SNP/indel calling can optionally run per chromosome in parallel. Native Windows is now validated on full genomes ([CLI release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.6.3)).

### Fixed
- WGSExtract **Run Yleaf** works again: it no longer sends `--yleaf-path`, which the CLI dropped when Yleaf became built in, and the dead Yleaf path settings are gone. Run Yleaf gains Y tree, ancient DNA and genotyped-positions-only options. CI now parses every bundle command with this repository's CLI, so a dropped or renamed flag fails CI ([#538](https://github.com/WGSExtract/wgsextract-cli/issues/538)).
- The Web UI server rejects an invalid `--port` (not a decimal integer from 0 to 65535) with a clear error before it starts, instead of failing later inside Node.

## [0.6.2] - 2026-10-27

### Changed
- Bundle WGSExtract CLI `v0.6.2`: Windows setup now runs natively without WSL or MSYS2, with faster Windows tools. This release also adds microarray templates and Ultima support, and fixes microarray output ([CLI release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.6.2)).
- GUI for CLI is now one TypeScript app packaged with Tauri for Windows, macOS, and Linux. macOS releases ship the Tauri app (signed, notarized, and self-updating through `latest.json`) instead of the SwiftUI app and Sparkle; the macOS app is no longer named `WebUI`.
- Every bundle load validates the manifest and pages against the `docs/schema` rules (required fields, unique ids, paths that stay inside the bundle, text icons, action commands), as the Swift CLI's `bundle validate` did. `npm --prefix app run bundle:validate -- <bundle>...` checks bundles without the app, and `make lint` runs it over the examples.
- Bundles load from `.zip`, `.tar`, `.tar.gz`/`.tgz`, and gzipped `manifest.json` archives on every OS, extracted in pure Node. **Load Bundle...** (Ctrl/Cmd+O) now opens a file dialog for a bundle's `manifest.json` or a bundle archive.
- macOS releases ship separate Apple Silicon and Intel builds. Their DMGs are notarized and stapled, so Gatekeeper accepts the downloaded DMG as well as the app inside it.
- The macOS app has **File > Uninstall** again, as the SwiftUI app did: it runs the bundle's uninstall steps, removes the app's data and WebKit storage, and moves the app to the Trash. `GUI_FOR_CLI_AUTO_RUN_UNINSTALL=1` runs it unattended on macOS as on Linux.
- `make` targets (and `powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>` on Windows) run through a small task runner, `tools/tasks.py`: `run`, `dev`, `tauri`, `build`, `build-tauri`, `lint`, `test`, `ci`, `package`.
- Bump the bundled WGSExtract CLI installer target to `v0.6.0`: male genomes get chrY calls and haploid chrX (they were called as female), `vcf trio` from VCFs finds de novos again, AncestryDNA kits fill in chrX/chrY/MT, DeepVariant runs on CPU from Google's Docker image, alignment uses bwa-mem2 when the reference has its index, and about 60 other fixes from three test passes.
- Bump the bundled WGSExtract CLI installer target to `v0.5.0`: alignment is ALT-aware on hs38DH and always marks duplicates, `info` shows whether an alignment was made that way (WGS Extract v4's weren't) and callers warn about it, microarray kits agree with real chips more closely (99.1% to 99.8% on AncestryDNA), `vcf trio` genotypes a trio jointly from their BAM/CRAMs, and `--gpu` aligns and calls on an NVIDIA GPU with Parabricks.
- Bump the bundled WGSExtract CLI installer target to `v0.4.3`: actions that pick a reference themselves use the one shipped beside a BAM over a library genome of another build (with hs38 installed, the mtDNA haplogroup action reported no haplogroup for the hg19 test genome), SpliceAI scores from Ensembl, and 23andMe v1/v2 microarray templates.
- Bump the bundled WGSExtract CLI installer target to `v0.4.2`: large reference downloads over 8 connections that resume, `ref status` listing all installed data, a usable PharmGKB annotation, `vcf pharmcat`, and a faster `vep --preset fast`.
- Bump the bundled WGSExtract CLI installer target to `v0.4.1`, whose Windows installer no longer needs Git (setup on a PC without Git failed installing Yleaf), runs GATK and HaploGrep on Windows, and removes MSYS2 on uninstall.
- Bump the bundled WGSExtract CLI installer target to `v0.4.0`, which adds the `--config` option the bundle now uses to keep its settings in the workspace, and fixes haplogroups for installs under paths with spaces.

### Removed
- The SwiftUI macOS app, Swift CLI, iOS and AppKit apps, Electron, NodeGUI, the TypeScript TUI, the macOS WebView shell, the Rust/Go/C/C++/.NET/Dart/Kotlin/Python/Mojo experimental renderers, and the benchmark, screenshot, and macOS updater-e2e tooling. They are preserved on the `old-experimental` branch.

## [0.3.8] - 2026-06-09

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.3.8` so new GUI builds pick up the microarray output fixes.

## [0.1.14] - 2026-06-08

### Added
- Local CI runner (`tools/ci/ci_local.py`) that mirrors the GitHub Actions pipeline; expose as `make ci` (full) and `make ci-fast` (skip iOS).
- Linux Swift Package CI job (Ubuntu, Swift 6.2 container) that runs `swift build` + `swift test` against `GUIForCLICore`.
- App-layer iOS guard: action buttons are disabled with an explanatory tooltip on iOS, where command execution is unsupported.
- Smarter pre-push hook: branches matching `release/*` run the full CI pipeline (incl. iOS build); other branches still use `--fast`.
- `LocaleMatchingTests` for `BundleSourceLoader.matchLocalizationCode` covering exact, region-stripped, Chinese script, and ordering paths.
- Windows admin setup mode for packaged WGSExtract installers.
- macOS and Windows worktree setup targets for installer lifecycle validation.
- SmartScreen install guidance on the WGSExtract download page.

### Changed
- Refactor blitz: split the four largest files into focused topic groups via Swift extensions.
  - `BundleSourceLoader` → entry + `+Manifest` + `+Localization`
  - `TerminalLogStore` → state/public API + `+Setup` + `+ProcessRunner`
  - `BundleManifestValidator` → entry + `+Pages` + `+Controls` + `+Helpers`; the monolithic `validate(_:)` body is now per-page/section/control helpers
  - `ControlRenderer` → view dispatch + `+Subviews` + `+DataSource`
- Round 2 splits: `DataSourceRunner` → entry + `+Process` (macOS); `ConfigFileBootstrapper` → entry + `+Toml` + `+Script`; `BundleSessionLoader` → entry + `+Workspace` + `+InitialState`.
- Moved reusable renderer/session helpers (`CommandRenderContext`, rendered commands, data sources, config IO, and bundle session loading) from `platform/apple/shared/app` into `GUIForCLICore`.
- CI workflow now runs the same Python script CI uses, so local `make ci` and remote CI cannot drift.
- Bumped `actions/checkout` to `@v6` (Node 24 runtime).

### Fixed
- `LocaleLinterRunner` strict mode regex no longer matches `, 0 errors`/`, 0 warnings`.
- `DataSourceRunner.signature` array literal split so Swift 6.2 type-checker doesn't time out on iOS Simulator builds.
- Cloudflare-blocked `install.tuist.io` script in CI replaced with `brew install tuist`.
- macOS CI runner now explicitly selects the newest installed Xcode so Swift 6.2 toolchain is active.
- WGSExtract macOS setup preflight behavior before bundled CLI install.
- WGSExtract installer lifecycle coverage for setup timing, app data creation, uninstall hooks, and cleanup.
