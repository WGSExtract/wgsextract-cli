# Changelog

All notable changes to this project are tracked here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

Unreleased changes are tracked in [fragments](changelog/unreleased/README.md).

## [0.18.2] - 2026-12-27

0.18.2 is the first published 0.18 release. It includes all changes documented
in [0.18.0](../../docs/release-notes/v0.18.0.md) and
[0.18.1](../../docs/release-notes/v0.18.1.md), neither of which was published,
plus the Shared DNA, ReFS, localization, and uninstall fixes below. Compared
with 0.17.2, the app brings Classic and Next UI parity across References,
Tools, Library, and Ancestral Roots, adds Shared DNA segment results, IGV
ideogram, live track controls, and cFASTA tracks, an overlay Report Issue
panel, a shared sequencing details panel, and TheYtree lineage links.

When upgrading from 0.17.2, finish any in-progress chunked alignments with
0.17.2 before updating. Saved jobs and results migrate automatically; scripts
using the CLI or APIs need the `data` group and `cFASTA` renames listed in the
0.18.0 notes.

### Added
- **New UI:** Shared DNA results show the total in cM with the method used to
  estimate it, a chart of all 22 autosomes and a table of the shared segments.
  Start a comparison from *Compare with a relative's file* on a person's page,
  from a pair in a relatedness result, from two people selected in the Library,
  or from *Shared DNA segments* in Tasks. The relative's file doesn't have to be
  in the Library
  ([#2163, Shared DNA page](https://github.com/WGSExtract/wgsextract-cli/issues/2163)).
- The Relatedness tool can also list the DNA segments each pair of VCF samples
  shares, at a SNP panel you choose
  ([#2164, segments for every pair](https://github.com/WGSExtract/wgsextract-cli/issues/2164)).
- **Y haplogroup** now accepts microarray files, and can cross-check Yleaf's
  result with Clade Finder-style scoring
  ([#2165, Clade Finder engine](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.18.2` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.18.2)).
- Shared segment comparison now accepts microarray files as well as VCFs
  ([#2161, shared segments](https://github.com/WGSExtract/wgsextract-cli/issues/2161)).

### Fixed
- In German, French and Brazilian Portuguese, about 100 messages that still
  appeared in English are now translated. They include job steps and history,
  batch results, conversion status, microarray upload instructions, file picker
  errors and time and space estimates.
- A job removed while the New UI is reconnecting no longer stays in the job
  list, and reconnecting reads the list once instead of several times.
- Stop a tool form from resetting, and dropping your choices, when the Library
  finishes loading. A form for a linked file now appears once the Library has
  loaded.
- Show one current-source marker in the file picker. If a filter hides the selected file, keep the marker on the person.
- Give files the full width of the person page when there are no task suggestions, without removing the link to more
  tasks.
- On ReFS drives, the Library no longer treats a lab file as generated, and so
  deletable, because it shares an older Windows file index with a generated
  file. Deleting a generated file no longer removes a BAM, CRAM or variant index
  that such a file still needs. For the same reason, app setup no longer skips
  updated app files, and the Library no longer rescans everything at each start
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On Windows, uninstall now keeps folders replaced by links during cleanup.
  It reports locked links and cloud placeholders so you can check what remains.
- On Windows, uninstalling after using the app no longer reports that some
  files were kept because of the empty lock files saved with result cards
  ([#3104, uninstall leftovers](https://github.com/WGSExtract/wgsextract-cli/issues/3104)).

**Full changelog:** <https://github.com/WGSExtract/wgsextract-cli/compare/v0.17.2...v0.18.2>

## [0.18.1] - 2026-12-26

0.18.1 is the first published 0.18 release. It includes all changes documented
in [0.18.0](../../docs/release-notes/v0.18.0.md), which was not published,
plus RefSeq/GenBank chromosome-name recognition and the Windows uninstall
fixes below. Compared with 0.17.2, the app brings Classic and Next UI parity
across References, Tools, Library, and Ancestral Roots, adds IGV ideogram,
live track controls, and cFASTA tracks, an overlay Report Issue panel, a
shared sequencing details panel, and TheYtree lineage links.

When upgrading from 0.17.2, finish any in-progress chunked alignments with
0.17.2 before updating. Saved jobs and results migrate automatically; scripts
using the CLI or APIs need the `data` group and `cFASTA` renames listed in the
0.18.0 notes.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.18.1` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.18.1)).

### Fixed
- On Windows, uninstalling after Setup could leave installed tools behind because
  the app was still using them. Uninstall now stops the tools first and removes
  the files Setup created. After an upgrade from an older version, it leaves
  shared Pixi folders and their PATH entries alone.
- Windows Setup now stops rather than installing tools in a shared folder
  when it cannot create a private one.

**Full changelog:** <https://github.com/WGSExtract/wgsextract-cli/compare/v0.17.2...v0.18.1>

## [0.18.0] - 2026-12-26

### Added
- Translated segment comparison operation and field labels in English, German,
  French and Brazilian Portuguese, including the second single-sample VCF input.
- The mtDNA haplogroup tool has a "Closest published mitogenomes" option, with
  labels in English, German, French and Brazilian Portuguese.
- Added `hFASTA` (`.hfna` / `.hfna.gz` / `.hfna.bgz`) recognition across the
  Go daemon library scanner and New UI, including tinted `hFASTA` file pills,
  storage breakdown categorization, File Detail inspection card with unread
  (N) base counts, and Person/Library file summaries
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
- New UI Learn lessons include an interactive read-support illustration. Adjust
  reference and alternate read counts to compare illustrative genotypes, with
  keyboard controls and text descriptions.
- Compare whole-genome, exome and low-pass sequencing in an interactive
  depth-versus-breadth illustration, with text descriptions of target depth
  and genome-wide breadth.
- Added a 2-row reference-aligned cFASTA track (`.cfa`, `.cfa.gz`, `.bfa`, `.bfa.gz`)
  with purple insertion markers and click popups to the built-in IGV Genome Viewer,
  plus active My Genomes library entry preselection in Classic UI
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Added **Allowed Folders** management to Classic UI Settings, direct folder selection
  with automatic root allowance, and an **Allow access only** option in both UIs
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Added **Repair Delly VCF** and optional merged VCF filename to Classic UI
  **VCF Management**, and added gVCF support to the **yFull** pane
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Open attached report screenshots full size from their thumbnail or filename, with previous and next controls.
- Report issue in the sidebar now opens a panel over the current page, with a screen capture started before it opens and an editable page route in the description. The full-page report remains available from its direct link and desktop menu.
- Coverage results, person coverage cards and alignment file pages now share a
  sequencing details panel. It shows saved sequencer estimates, read length and
  layout, insert size, read segments, gigabases, reference N bases, depth,
  coverage, duplicate marking and quality binning when available. Sex estimates
  appear on results and file pages; the person page keeps its existing sex card.
  Missing values stay hidden; displaying these details does not run file analysis.
- Add an **Ideogram** toggle button after **Snapshot** in the IGV Genome Viewer,
  render an unbanded chromosome overview bar even when cytobands are absent, and
  show cytoband hover tooltips when cytobands are installed and the ideogram is
  visible ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).
- Add a track toggle bar above the IGV canvas to show or hide individual tracks
  in place and a **+ Add track** modal to append BAM, CRAM, VCF/gVCF, cFASTA,
  BED, bedGraph, or bigWig tracks live from available local libraries
  ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).
- The reference genome list shows the presets of saved minimap2 indexes
  beside the other indexes for each genome.
- When indexing a reference with minimap2 in Tools, choose the same
  long-read preset you use for alignment.
- Classic and Next Reference Data now surface `Update available` for outdated
  installed data packs when a compatible newer entry is cached from
  `data-catalog.json`, Reference Genomes displays newly cataloged assemblies,
  and the opt-in startup update check refreshes the local catalog cache
  ([#3020, remote data catalog](https://github.com/WGSExtract/wgsextract-cli/issues/3020)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.18.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.18.0)).
- Updated Reference Data views, downloads, job labels, guided tasks, and daemon
  routes to use the consolidated `data` operations (`data/list`, `data/status`,
  `data/get`, `data/check`, `data/remove`, `data/recheck`) for managed datasets
  and VEP caches ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- In development builds, the yellow bar shows the age of the code and the
  time since the server was deployed. Hover over either to see the date
  and time. If annotations aren’t set up, the bar links to setup instructions.
- Added **TheYtree** to the Classic and Next Y-DNA tree pickers, added inline
  Y-DNA and mtDNA tree checklists in the Next UI, added TheYtree external
  links (`/tree/<clade>` and `/en/mtintro/<haplogroup>`) on lineage result
  cards, renamed MitoTree labels to **FTDNA Mitotree**, made **YFull MTree**
  optional and first in the mtDNA checkbox row, and grouped Advanced Y-DNA
  options in Classic UI behind a top radio selector with tree checkboxes right
  above the Run button
  ([#2772, TheYtree Y and mtDNA support](https://github.com/WGSExtract/wgsextract-cli/issues/2772)).
- File-type icons now distinguish aligned BAM/CRAM reads, unaligned FASTQ reads,
  consensus cFASTA, haploid hFASTA consensus, and sparse microarray genotypes.
- Opening or downloading a file from the library no longer requires checking
  every other genome file when the library’s folder and catalog information
  is unchanged ([#2784, library file checks](https://github.com/WGSExtract/wgsextract-cli/issues/2784)).
- The desktop app does less work when loading long job histories.
- In the New UI, open job logs now fetch just the new text as a job runs.
  Log updates pause while the window is hidden and resume when you return.
  The job itself keeps running
  ([#2785, job updates](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
- More New UI messages, including job output status and task guidance, now use
  the selected language.
- Opening the New UI's Library no longer loads code for the About dialog or
  Library editor. Their code loads when needed and is reused on later openings
  without adding loading panels to the page. If a dialog fails to load, opening
  it again retries; the Library also shows a message when its editor cannot open
  ([#2785, desktop performance audit](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
- Library starts without loading the batch and fix review dialogs. They load
  when opened.
- In the New UI, the microarray and HIrisPlex-S export pages follow job
  updates through the app's one shared connection instead of separate checks
  ([#2785, job updates](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
- The desktop app and command line now share one website. Find downloads,
  installation steps, file guides and interactive Learn lessons in one place.
  Existing links still work.
- Consolidated Classic UI file comparison into a single **Compare two files** section
  accepting RAW and/or cFASTA files
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Reordered Variant Calling columns to `SNP`, `InDel`, `CNV`, `SV` with column heading
  tooltips in both UIs, moved **Merge VCFs** before Repair, and placed Repair actions
  on an Advanced-only second row
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- The New UI top bar now scrolls with the page instead of remaining above the content.
- Male and female sample-sex values now include matching decorative icons on person pages and in sex evidence and family tables.
- In the Learn lesson on variants, the static genotype figure is now two small
  interactive diagrams: choose the allele on each chromosome copy to see the
  VCF genotype, and switch between an SNV, an insertion and a deletion to see
  the alignment shift and the matching VCF record. Both work by touch and
  keyboard on phones and desktops.
- Start batch analysis from **Tasks → Run for several people…**, rather than
  the Library home page. Choose the analysis and people, then review the same
  files, estimates and prerequisites before running. Older links to the Library
  batch picker open Tasks instead.
- The Library toolbar now includes **New person** alongside its other controls.
  Storage by file type appears below the toolbar.
- About shows one WGS Extract release version and the GPL-3.0-or-later and MIT
  licence information, with licence texts and notices available offline.
  Component versions and the computer name are in collapsed Version details.
- Show one clear-search action in the Library source picker, without a second button when no files match or a browser-native clear icon beside it.
- Show checking, starting and readiness status once in full tool forms, while keeping disabled action labels readable. Stopped jobs no longer repeat the stop message.
- Show one source-selection prompt for lineage, and omit the ancestry interval column when the result reports no intervals.
- Installed programs shows one **Check again** button and, when a check fails,
  one **Open setup** link beside the error. In the remote sidebar, **Sign out**
  changes to **Try again** after a failure instead of adding a second button.
  On phones, choose **Default order** to reset a table's sorting. Settings and
  Learn no longer repeat nearby labels and instructions.
- Removed repeated file-selection actions, FASTQ guidance, microarray file facts,
  starting labels, tool explanations, reference-data links and saved-conversion
  headings from the New UI. Calculation progress, measured results and lesson
  links remain available.

- Removed the extra Reference data link when the AADR panel already offers it.
- Guided microarray tasks show the average-depth caveat in an info tooltip next to the source instead of a separate paragraph.
- Guided tasks use **Change person or file** without a second **Change source** disclosure. **Use a different file** remains beside it, and assigned-file choices remain available when the library picker is unavailable.
- Guided task explanations and related tools open from compact, labelled help buttons. The upload and privacy notice stays visible outside help popovers. Info icons beside the depth figure have full touch targets on phones and touch screens. Saved results, saved conversions and reference-evidence tables remain in their existing disclosures.
- Coverage charts show the chromosome-measurement note in an info tooltip instead of a visible caption on person and file pages, job results and tool results. The figure description remains available to screen readers.
- Person-page sequencing details are collapsed until requested, while size, mean depth and the chromosome chart stay visible. File pages and job results keep the full panel.
- The person page ancestry card shows its note about reference populations in an info tooltip next to the heading instead of a Details disclosure. The wording is unchanged, and the heading reserves the tooltip button's height while saved results load.
- Added locally bundled YFull and FamilyTreeDNA marks and a simple Y monogram for HRAS beside external haplogroup links, including mtDNA tree links.
- Removed repeated log controls, previous-attempt links, status and finish times
  from job cards, job results and receipts. Coverage results show shared N-gap handling once,
  while keeping separate explanations when handling differs or is unknown.
- Removed duplicate Add files, storage totals, repair and calculation-options actions from the New UI Library, person and file pages. A person whose generated files are hidden now has a filtered-empty message and a Show generated files action.
- Moved the installed reference-data note into a keyboard-accessible info tooltip
  beside the format controls, with a compact **Reference data** link. Missing
  microarray target data still has a visible warning and **Reference data** link.
- Example datasets now share the reference inventory width, with download controls above the table and a message when no examples are listed.
- Task groups and Ancestry and lineage use the shared section spacing. Reference footnotes align with the inventory instead of sitting in separate padded panels.
- An empty program inventory now says that no programs are listed, rather than suggesting a filter hid them.
- Learn uses the app's heading sizes, gutters and spacing while keeping its reading column. Setup and demo settings use consistent headings, and Installed programs keeps its return-to-task action beside the title.
- Unavailable people and files, missing task-list people and changed file assignments use the shared empty or notice states.
- Moved person settings (name and details, photo, sample sex, and Remove from library…) into a **⋯** menu at the top right of a person’s page.
- Removed the duplicate Sex evidence by file disclosure from person headings.
- Added icons to every task on the Tasks page, matching the person page’s quick tasks.
- Follow an active realignment from the progress banner on the person page.
  The reference lesson and links to completed results are still available.
- Reference data rows now keep descriptions and per-build details in Details, with maintenance actions in a row menu. The View menu groups datasets, library folders and paths.
- Reference genomes now show the major build and exact model on separate lines, with index details in Details and maintenance actions in a row menu.
- Task pages show the person's avatar once, next to the selected source when
  the page has a source picker.
- On alignment file pages, sequencer, platform and read layout now appear under
  Coverage rather than File details & origin. Reference remains in the file
  header instead of being repeated in those cards. Sampled yield and duplicate
  percentages are marked as estimates.
- Classic reuses the daemon's parsed settings when loading configuration,
  resolving output folders and checking disk use. Saved settings and external
  file edits are still picked up on the next read.
- Classic tables, such as Tools, no longer check the files behind rows whose
  buttons don't need them, so long lists load with fewer background requests.
- Classic Settings waits until you select **Check disk use** before measuring
  storage. After that, it updates the totals when needed. Select
  **Refresh disk use** to check again immediately.
- A collapsed Classic section loads its status only when you open it, unless
  the status decides whether the section is shown.
- Classic pauses setup elapsed-time and development-build age display timers
  while its window is hidden. The displays catch up when you return; setup,
  progress messages, completion and saved results continue in the background.
- Classic shows the first lines of a completed job’s log while the rest is still loading.
- Classic keeps the previous My Genomes list visible while it reloads after an action. Row actions return when the new list is ready.
- Classic keeps its Tools, Reference Data, Reference Genomes and My Genomes
  inventories and disk-use totals when you change run preferences such as
  keeping the computer awake. Folder changes and explicit reloads still refresh
  them.
- Classic checks your installed programs once for the Tools page and the
  variant-caller choices on Extract, and reuses that check until a program,
  setup or a setting changes. Returning to these pages is faster.
- Classic loads the gene page, Genome Viewer and result cards when opened instead
  of at startup. When switching between the gene page and Genome Viewer while
  they load, only the latest selection opens.
- **Classic UI & Next UI parity (References & Tools)**:
  - Reference Data in both UIs now uses a per-row build selector for dbSNP
    (GRCh38, GRCh37, T2T), splits multi-build/release datasets when install
    states differ, and replaces installed rows' Install buttons with Remove
    (with Required shown for core Library Bootstrap).
  - Classic UI Reference Genomes, Reference Data, and Tools now show live
    inline row progress bars with Stop buttons without expanding the bottom
    terminal pane, grouped multi-tool Pixi environments on Tools, expandable
    provenance details, and toggleable optional columns.
  - Classic UI My Genomes now highlights the selected genome library entry with
    a tinted row, accent bar, `Selected` badge, and filled select button.
  - Updated Classic UI and desktop icons to match the Next UI logo.
- The Gene page now labels haploid read-coverage summaries when `lookup gene`
  applies a haploid callable-depth threshold
  ([#2930, haploid-aware gene callable depth](https://github.com/WGSExtract/wgsextract-cli/issues/2930)).
- Reference data now offers common rsIDs from dbSNP 157, including a set for
  T2T-CHM13. If you have the dbSNP 151 files, they keep working and show that
  an update is available
  ([#2939, dbSNP 157 common rsIDs](https://github.com/WGSExtract/wgsextract-cli/pull/2939)).
- Move the four resource status pills inline to the right of the IGV viewer
  status line, shorten the navigation help text, and keep the toolbar locus box
  updated continuously while panning or zooming
  ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).
- Desktop unit tests choose their default parallel worker count from available memory and CPU cores, including Linux container limits. `--test-concurrency` remains an explicit override. Browser-test worker counts and timeouts are unchanged.
- **Dense suffix-array files** have their own actions under **Sort and index**:
  one lists a reference's files and one removes them. They used to be options of
  **Index reference FASTA**
  ([#3074](https://github.com/WGSExtract/wgsextract-cli/issues/3074)).
- In Classic, **Download Example Datasets** without a tag still downloads the
  small starter set. Saved jobs keep working with the renamed commands.
- If a newer version of the app has already updated your data, this one opens a
  window that says so instead of closing. **Check for Updates** and
  **Uninstall** still work from its menu.

### Removed
- Removed the entire summary line below the person’s name in the New UI: relationship, first-tested date, file count and file types. The first-tested date remains in the edit dialog, which is available only in editable sessions.
- Removed the redundant recommended-formats note from the microarray format
  matrix. Use **Select recommended** to see and select the recommended formats.

### Fixed
- Desktop labels now distinguish site evidence inputs and optional microarray-to-VCF
  build conversion. New operation names, mitoLEAF reference data and the extended
  Y-STR panel have translated labels in English, German, French and Brazilian Portuguese.
- The Y-DNA Tools form labels both scoring engines and explains independent
  Clade Finder-style scoring without claiming parity with YSEQ's tool
  ([#2165](https://github.com/WGSExtract/wgsextract-cli/issues/2165)).
- Ancestral Roots no longer shifts down when saved results load with wider desktop
  fonts. Long component names shorten with an ellipsis; their full names remain
  available on hover and percentages stay visible.
- On the Person page, Lineage, Ancestral Roots and microarray results now
  reserve space while loading so the content below them stays in place.
- Batch review shows job counts and items that need a decision in the selected
  app language.
- More New UI requests now stop waiting when the app does not respond and
  recognize an expired sign-in. Library, photo, viewer, and settings requests
  use the same error handling without changing offline defaults.
- The New UI pauses checks for conversion, verification, folder-scan, download
  and repair progress, result and library metadata refreshes, disk space updates
  and the development-build clock while the window is hidden. Returning to the
  window refreshes these views, including when a previous check is still finishing.
  Pending library metadata and disk space updates share one disk read on return.
- A background library update no longer causes a successful refresh while adding
  files to be reported as failed.
- Glossary terms and their tooltips in the New UI now show readable text on
  first opening pages outside Learn, without needing to visit Learn first.
- In the New UI Library, a running job that reports progress for only its
  current step shows a moving bar instead of an out-of-date percentage and
  time estimate ([#2785, job updates](https://github.com/WGSExtract/wgsextract-cli/issues/2785)).
- Missing annotation data or a missing VEP cache now shows public-data or reference advice in the app instead of a generic failure.
- Runtime setup with an explicit `latest` CLI version now selects a published
  CLI release even when GitHub's Latest link points to a reference-data release.
- Tools now labels the CNVpytor and Spectre choices and copy-number options,
  including the optional SNV variant file and the long-read Spectre setting.
- The French variant file label now identifies a file rather than a folder.
  Bin-size help explains that it applies only to CNVpytor, defaults to 10,000
  bases and requires a positive multiple of 100.
- Restricted IGV vertical auto-expansion to BAM/CRAM alignment tracks, preserved
  Classic UI session jobs and tabs across UI switches, fixed Generate cFASTA default
  dropdown hydration, and moved the Library Entry Close button onto the Files header
  ([#2883, Make cFASTA work Part 1](https://github.com/WGSExtract/wgsextract-cli/issues/2883)).
- Review fix no longer shows **Sort and index** for a VCF whose sorted copy name is already taken. When both copy names are taken, it asks you to move or rename those files instead ([#2888](https://github.com/WGSExtract/wgsextract-cli/issues/2888)).
- Tasks hides batch analysis when the Library has no people to select. Returning
  to an older batch-picker link with Back reopens the picker.
- The New UI shows translated names for every K7 and K12 Ancestral Roots
  component, preserving hyphens, parentheses and lowercase connecting words.
- Coverage chart tooltips include their hover area in the tooltip's accessibility
  semantics, while keeping mouse, keyboard and touch controls working.
- After **Sort and index**, the Library recognizes `X_sorted.vcf.gz` as the usable copy of `X.vcf` instead of reporting that its copy names are taken. It checks that both files belong to the same person and are unchanged. This check covers files up to 3 MiB each ([#2896](https://github.com/WGSExtract/wgsextract-cli/issues/2896)).
- Size avatar initials by letter count with a readable minimum across Jobs, people, the library and other app views, including photo fallbacks. Avatars smaller than 26 px show only the first initial, with the full name still beside them. Larger avatars keep two initials; names with Chinese, Japanese or Korean initials use one initial.
- Kept person-page lineage links on one row on desktop with wider system fonts,
  without shrinking the service marks or mobile touch targets.
- Program licence review now spans the full inventory row, with the install
  action beside its terms instead of squeezed into the actions column.
- The library source picker search now displays as one field with a single focus indicator, including in guided tasks.
- The source picker search keeps the 16px minimum text size on narrow screens and touch devices.
- Aligned the Genome viewer landing page with the reference inventories, grouped
  its file-opening choices and kept the open viewer full width.
- Settings now shows when installed programs were last checked and the most recent
  result, including checks made from Setup or Installed programs. The result
  survives reloads and restarts without running another check.
- Restored the app release version display under `WGS Extract` in the sidebar
  header and browser title in `wgsextractd`.
- Elevated command output now keeps Unicode characters intact when Windows uses
  a legacy console encoding.
- Library folders reached through a link now explain why they cannot be read and
  which folder to choose instead. Missing and unreadable folders are reported
  separately from empty folders. Links are still not followed.
- Cancelling a job on macOS no longer reports a timeout when the app can't find the system's `ps` tool ([#2958, cancelling jobs](https://github.com/WGSExtract/wgsextract-cli/issues/2958)).
- The classic Tools table leaves the version blank when an installed tool does
  not report one, instead of displaying `Unknown` or the older `Available` marker
  ([#2969, tool version text](https://github.com/WGSExtract/wgsextract-cli/issues/2969)).
- Browser-fake unit tests no longer pick up Node 25's native Web Storage implementation in their child processes.
- The app now checks that Python and PowerShell can start, rather than choosing
  a Windows Store shortcut that cannot run them.
- If a selected app folder is a link, the app shows the real folder path to open
  instead. It still checks that files stay within the selected folder.
- After a workspace move, quitting the app stops setup and releases the moved
  job files. Jobs stopped during shutdown appear as interrupted in job history
  when you reopen the app.
- Opening a job log keeps its edge visible when the surrounding scroll container
  sits at a fractional pixel position.
- The Library explains when people or files are missing from an incomplete list. Local folder-scanning users can go straight to the allowed-folders setting; access-only and remote users get advice that applies to them. Empty searches remain announced, useful file-readiness reasons remain visible, and Add files reports when an added file is not listed, including the paths omitted after scanning and importing a folder.
- On ReFS drives, including Dev Drives, the app now recognises its own sorted
  copies and saved file checks.
- Starting the app from an activated Pixi environment no longer makes setup
  or the app use that environment instead of the app’s own tools.
- Replacing a person photo now removes older uploaded photos on ReFS even when
  they share the same older Windows file index. Files whose identity cannot be
  verified stay in place and are reported in the app log. If the saved photo
  cannot be selected, the app explains this and refreshes the Library
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, including Dev Drives, saved reports, variant tables and
  coverage results open again instead of saying that the file changed, and
  the library shows sex checks that already finished. Results saved by earlier
  versions work too
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- Saved result readers now check the recorded fingerprint when one is available,
  even if a replacement file has the same length and date
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, Library folder scans and disk usage checks
  distinguish files that share the same older Windows file index
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, person-photo cache tags, per-file Library cache versions and
  tokens for adding browsed files use the complete Windows file ID. This does
  not change the whole-Library version or deletion confirmations.
- When a drive does not provide a file ID needed to verify a photo or folder,
  the daemon reports the missing ID. Writes at the top of FAT32 and exFAT drives
  still work when Windows can verify the volume instead
  ([#2995, Windows file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- Add file and Move file now check who owns a file even when the Library
  lists only the first 2,000 files. An unreadable catalog for someone else
  no longer blocks the change. If an edit fails and the app can’t restore
  a catalog, it names the affected catalogs and explains how to retry.
- On Windows, uninstalling WGS Extract now clears the saved install location for
  that copy.
- After you submit a VCF sort and index job from Add files, its receipt keeps the
  correct label and job link when the Library refreshes.
- Setup now installs the intended analysis tools even when other Python tools are
  already active. If an earlier installation selected the wrong tools, the app
  offers a link to Setup to repair them. Setup keeps the previous selection until
  the replacement is ready and reports what it replaced.
- Developer-selected Python installations and source checkouts are unchanged.
- When the desktop app can't start, it now saves the kind of error in
  `startup-error.log` in its log folder, without file paths or access tokens.
  On Windows the log also says when the app was started without an interactive
  desktop, such as from a service or a remote command session.
- The Windows app no longer stays running unseen when it fails to start before its
  window opens, and its local server is stopped before it exits.
- Windows Setup no longer saves and restores your CLI settings while installing
  tools. Older installers now write their temporary defaults in Setup's own
  folder, so stopping Setup cannot leave your settings changed or overwrite
  changes you make afterwards.
- In the New UI, Library repair links keep the selected person and file. Sort & index
  opens Sort VCF for variant files and alignment sorting for BAM and CRAM files.
  Repair links from Add files, failed jobs, batch results and person calculations also
  keep the file and its person selected. VCF repair hints select the Library source
  even when the form offers both input fields.
- After an app update, the New UI now shows when the analysis tools need updating, with a link to Setup on every page outside Setup. The notice clears after Setup finishes, including in other open windows. Offline, it explains that Setup needs network access and that your library and saved results remain available.
- Downloads that need the updated analysis tools now ask you to run Setup instead of failing with an unknown command.
- Downloading the starter reference files on their own asks for Setup if the installed tools are too old.
- On macOS, moving the pointer over a chromosome coverage bar shows its tooltip
  again after the bar scrolls out of view and back.
- If an interrupted edit leaves a file in two catalogs, refresh the Library
  and choose Move file. You can now select the person already shown as the
  owner to remove the file from the other catalog, even if the Library
  shows only part of the file list.
- On the Viewer page, **Choose remote server config.toml** now works while the
  app is still checking the saved server. A click during that check used to do
  nothing.
- In the macOS app, opening a section such as Network from Setup moves keyboard and screen reader focus to its
  heading, and the page no longer takes focus away from a field you are using.
- The New UI's reference index form no longer sends a minimap2 preset after
  you switch to Dense suffix array or select another aligner.
- Checking installed programs no longer changes the size or spacing of unrelated text on the Settings and Setup pages.
- In Classic, Connect stays disabled while the viewer checks the saved remote server, even if a local Library request finishes during the check.
- On Windows ARM64, the genome viewer no longer runs x64 builds of `samtools`,
  `bcftools` or `tabix` when it chooses where to open a file. With an older
  WGS Extract CLI, which can't check them, it asks you to run Setup
  ([#3066, tool launches that skipped the check](https://github.com/WGSExtract/wgsextract-cli/issues/3066)).
- Uninstalling the app no longer deletes files through symbolic links or
  Windows junctions. The uninstaller reports folders it could not remove.
  On Windows, the uninstaller removes recognized Setup files and lists
  what it kept. Shared Pixi installations, personal files and MSYS2 home
  folders no longer prevent removal of the application or deletion of
  workspace data you chose to remove.
- A locked file no longer prevents a later uninstall from recognizing a
  Pixi environment. Windows removes Python bytecode from recognized
  packages. If Setup cannot record all installed files, it warns and continues.
- Uninstalling after an update runs the updated app's cleanup steps, even if
  you never opened it. It used to run the older version's copy, which could
  delete whole folders that also held your own files.
- Uninstalling, and opening the app's own folders, works on Windows Server 2019
  and Windows 10 version 1809. These versions refused every drive-letter path
  as if it were a link. Real links and junctions are still refused.

## [0.17.2] - 2026-12-18

0.17.2 is the first published 0.17 release. It includes all changes documented
in [0.17.0](../../docs/release-notes/v0.17.0.md) and
[0.17.1](../../docs/release-notes/v0.17.1.md), neither of which was published,
plus the uninstall fixes below. Compared with 0.16.1, the app adds File Detail
and Report Issue pages, more Y-DNA and mtDNA trees, and faster file conversion
and analysis, and replaces its background service.

When upgrading from 0.16.1, update the reference bootstrap on the Reference
page before making microarray files. Saved jobs and results migrate
automatically; scripts using the CLI or APIs need the renames listed in the
0.17.0 notes. Standalone Python installations now require Python 3.13 or newer.

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.17.2` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.17.2)).

### Fixed
- Uninstalling the app could leave tools behind because the uninstaller could not find the files created during setup. Setup and uninstall now use the same app data folder.
- Tool checks in the app could leave package index files in a shared cache folder that uninstall did not remove. They now use the app's own storage.

**Full changelog:** <https://github.com/WGSExtract/wgsextract-cli/compare/v0.16.1...v0.17.2>

## [0.17.1] - 2026-12-17

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.17.1` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.17.1)).

### Fixed
- Adding an allowed folder in **Settings → Folders WGS Extract may read** now
  succeeds in the Tauri desktop app instead of failing after the native folder
  picker closes
  ([#2810](https://github.com/WGSExtract/wgsextract-cli/issues/2810)).
- Restored desktop installer lifecycle hooks in `wgsextractd` and the Next UI
  (`WGSEXTRACT_GUI_AUTO_RUN_SETUP`, `WGSEXTRACT_GUI_SETUP_EVENTS_LOG`,
  Windows scheduled-task admin elevation, and outdated-runtime detection on
  upgrades) so automated Windows installer lifecycle checks and upgrades run
  setup and uninstall cleanly.
- Fixed `eventStreamWriter.Close()` in `wgsextractd` so HTTP/1.1 chunked NDJSON
  responses flush their final terminator cleanly and preserve keep-alive
  connections.
- Packaged `wgsextractd` as a Tauri v2 `externalBin` sidecar instead of an
  unsigned bundle resource so macOS builds sign `wgsextractd` with the
  hardened runtime and a secure timestamp for Apple notarization.
- Fixed a warm preflight worker handshake race in `wgsextractd` that could
  return `503 preflight_unavailable` or `504 preflight_timeout` under
  concurrent macOS load (`#2797`).

## [0.17.0] - 2026-12-17

### Added
- **Eye, hair and skin colour (HIrisPlex-S)** on the New UI's Tasks page
  creates a local CSV, counts the markers it could call, and lists those that
  were missing or had low coverage. WGS Extract makes no prediction and never
  sends the file. If you choose to use the Erasmus MC calculator, you open it
  and upload the file yourself.
- Selecting two or more people in the Library now shows matching multi-person
  tasks (such as Compare with a relative, Family trio, Compare dFASTA files,
  and Trio-phase dFASTA) and opens the shared task page prefilled with those
  people's files.
- Added a Library person and file selector across guided and full task forms in
  the New UI, with search by person, file name, format, and reference build,
  avatars, unavailable-file reasons, and quick switching between people and
  files.
- Automatically select matching file properties such as reference build and
  sample sex from Library metadata when choosing or prefilling a source file,
  while keeping manual overrides intact across source switches.
- Added an intended-use selector (`personal`, `academic`, or `commercial`) to
  the New UI first-launch setup flow and Settings so users can state how they
  use WGS Extract without leaving offline defaults.
- Added central-policy licence checks across the New UI that disable optional
  third-party datasets, program installations, tool forms, option choices, and
  `gene.iobio` links disallowed for the active intended use, showing the licence
  summary and terms URL explaining why.
- Genome Viewer Snapshot button on the locus bar to export the full IGV panel
  as a PNG image ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Diploid FASTA (`.dfna.gz`) input option on the Ancestral Roots and yFull
  pages, plus an Advanced-mode checkbox on Generate dFASTA to explicitly fill
  uncalled positions with the reference base
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Added single-entry **Yleaf Y-DNA Trees** and **Haplogrep Mito Trees** rows to **Reference Data** (each installing or removing all trees for that caller), and wired missing lineage trees into the **Cancel / Continue / Install and Continue** prerequisites dialog ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- Result cards for Yleaf and Haplogrep now render clickable public tree links matched to each called tree ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- Added an Advanced-only **Hide alt-site versions** checkbox (checked by default, with tooltip explaining that `-Alt` entries are original host mirrors duplicated on GitHub) to the Classic Reference Genomes table
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).
- Reference Genomes tables now display `Y PAR masked` and `Y PAR unmasked` tags
  for catalog assemblies that include a Y chromosome
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).
- Front Person page calculation cards (**Find Y-DNA**, **Find mtDNA**, **Estimate Mixture**, and **Calculate coverage**) now offer inline **Review download and run…** prompts for missing analysis or catalog reference data, inline online-only file confirmation, folder-allowance auto-retry, and one-click inline index/sort/compress repairs.
- Guided and tool preflight panels and Library **Review fix** dialogs now include inline one-click repair actions alongside tool links, with automatic preflight recheck after in-place index repairs.
- Person front-page cards now offer one-click **Calculate coverage** / **Recalculate**, **Find Y-DNA**, **Find mtDNA**, and **Estimate Mixture** buttons that launch jobs directly with live inline progress and job links, while keeping **Options…** / **Lineage details** links for custom settings.
- New UI download progress views (Jobs cards, Job detail view, Library
  progress rows, and Reference Manager transfer views) now show live
  locale-formatted network transfer speed alongside transferred bytes and hide
  stale speeds when disconnected or when detail polling fails.
- Person pages in the New UI now hydrate verified sample sex immediately from
  saved coverage and sex-detection job receipts, automatically screen local
  files in the background once when sample sex is unknown, and offer a
  **Determine sample sex** quick action beside **Sample sex** without overriding
  manual declarations
  ([#2730, automatic sample sex detection](https://github.com/WGSExtract/wgsextract-cli/issues/2730)).
- Added a one-click **Calculate microarray stats** quick action to ready local microarray rows in Person and Library file lists, reusing the inline stats runner, progress tracking, report link, and online-only download confirmation ([#2731](https://github.com/WGSExtract/wgsextract-cli/issues/2731)).
- Added a one-click **Microarray stats** card on the Person page for people with microarray files, with a file selector, inline progress and summary (chip, build, markers, call rate, and inferred sex), report link, and microarray quick links in the sidebar ([#2731](https://github.com/WGSExtract/wgsextract-cli/issues/2731)).
- Added an interactive circular crop editor for person photos in the New UI with pointer drag, keyboard arrow panning, zoom slider and buttons, scroll-wheel and pinch-to-zoom, reset, and an Adjust photo button to reframe existing avatars.
- Reference genomes hosted over passive FTP (including `THG1243v3`, JHU's T2T
  PR1 assembly) can now be downloaded from the Reference genomes page with
  offline size disclosure, live transfer speed, resume, and cancellation
  ([#2733, passive FTP reference genome downloads](https://github.com/WGSExtract/wgsextract-cli/issues/2733)).
- Added a **Reads mapped** glossary entry and wired its hover/tap definition
  tooltip onto the **Reads mapped** fact in coverage summaries.
- Added a **Why female samples can still show reads on the Y chromosome** Learn
  explainer (`#female-y-coverage`) and linked it from female `chrY` coverage bar
  tooltips and the expandable **Chromosome coverage** table when non-zero Y
  depth is present.
- Added a custom staggered-reads FASTQ icon (`fastq.svg`) for FASTQ rows in the
  New UI.
- Persist the native Go daemon's library scan cache (`library-scan-cache.v1.json`, mode `0600`) inside the local state directory so unchanged BAM/CRAM/VCF headers, `wgse-fp1` fingerprints, and VCF checks are reused across restarts without writing into genome folders (#2738).
- Add `?stale_ok=1` stale-while-revalidate loading with `X-WGSE-Library-Stale: 1`, coalesced concurrent scans, and bounded parallel sibling directory walking for faster Library startup (#2738).
- Added a **File details & origin** card on the person page in the New UI that
  shows saved fingerprint-verified lab/center, sequencer/machine, platform,
  aligner or variant caller, read length and layout, reference, flowcell, and
  run date for BAM/CRAM, FASTQ, and VCF/gVCF files, with one-click inspection
  and read-only remote / online-only safety
  ([#2740, file lab and sequencer detection](https://github.com/WGSExtract/wgsextract-cli/issues/2740)).
- New UI Library and Person pages now show a compact storage breakdown bar and
  legend grouped by file type (FASTQ, CRAM / BAM, VCF / gVCF, Microarray,
  dFASTA, and Other), with locale-formatted sizes and clean omission when no
  local file sizes are available.
- New UI chromosome coverage bar charts now show instant value tooltips on
  pointer hover, keyboard focus, and touch tap with the chromosome name,
  locale-formatted mean depth, bases covered percentage when measured, and an
  above-scale note for clipped bars, clamped within the plot and viewport.
- Reference Genomes now lists the legacy UCSC NCBI Build 36 (`hg18`) reference
  genome with an `NCBI36` build pill, ordered after GRCh37, GRCh38, and T2T
  references.
- Clicking any file name in a person's file list or the Library's All files view
  now opens a dedicated File Detail page (`/next/people/<person>/files/<file>`
  and `/next/files/<file>`) showing format details, coverage, file origin,
  microarray stats, read/VCF quality checks, diploid FASTA details, and saved
  results or jobs for that file.
- Added a **Report issue** link in the New UI left sidebar that navigates to
  Settings and expands the Problem report section automatically.
- Added a dedicated **Report issue** page (`/next/report-issue`) in the New UI
  sidebar with local screenshot support: capture a screen frame, paste from the
  clipboard (`Cmd+V` / `Ctrl+V`), or attach up to 4 PNG, JPEG, or WebP files,
  then copy or save them as PNG to attach manually to the GitHub issue form.
  Screenshots stay local and are never uploaded automatically.
- Files flagged with an older index (`Index is older than file`) now offer
  **Verify index** alongside **Rebuild index** both inline on file rows and in
  **Review fix**, testing the existing index in roughly a second and clearing
  the warning when valid, or surfacing the diagnostic error and highlighting
  **Rebuild index** when verification fails.
- mtDNA haplogroup results now always include the **YFull MTree** haplogroup, with a link to its YFull page. If the tree isn't installed, the app offers to install it before the run ([#2768, YFull MTree for Haplogrep 3](https://github.com/WGSExtract/wgsextract-cli/issues/2768)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.17.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.17.0)).
- Updated desktop Classic UI, New UI, and Go daemon startup migration parity (`ExpectedMigrationVersion = 13`) to use `consensus compare` and `consensus phase` (`consensus/compare`, `consensus/phase`) after retiring the `raw` CLI group ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated desktop Classic UI, New UI, and Go daemon file-origin and file-info operations to use the consolidated `inspect` and `inspect build` commands ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated Classic Datasets & Workflows, New UI sample-facts and automatic sex
  detection, Reference Examples transfers, and Go daemon routing to use the
  consolidated `library` (`library list|show|scan|add|remove|set`,
  `library facts [set|unset|detect-sex]`, `library examples`) CLI commands and
  HTTP operations
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated desktop Classic UI, New UI, and Go daemon microarray export and chip identification operations to use the consolidated `microarray make` and `microarray identify` commands ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated Classic UI and New UI MultiQC forms and saved-job reopening to use
  `qc multiqc --metrics-only` (`qc/multiqc` with `metrics_only: true` and
  `recipe_selector: "metrics"`) instead of the retired `qc multiqc-metrics`
  command ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Format conversions (CRAM, BAM, paired FASTQ, and unaligned BAM) in Convert,
  Tools, and Classic pages now use the unified `reads/convert` operation with
  per-format options and saved-result selectors
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated Classic Reference Genomes, Reference Data custom downloads, New UI
  Reference Genomes & Tools, and daemon routing to use the consolidated `ref`
  reference-genome verbs (`ref list`, `ref get`, `ref remove`,
  `ref index --dense-sa`, `ref check [--count-ns]`) and HTTP operations
  (`ref/list`, `ref/get`, `ref/remove`, `ref/index`, `ref/check`)
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated desktop workflows, task routes, gene lookup, personal report, and report comparison operations to use the reorganised `report make`, `report diff`, `lookup variant`, `lookup gene`, `workflow run`, and `workflow batch` commands ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated Classic UI, New UI, and Go daemon operations for region extraction
  and HIrisPlex-S export to use `reads region` (`reads/region`) and
  `report hirisplex-s` (`report/hirisplex-s`), retiring the `extract` command
  group, and bumped daemon startup migration to version 13
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Updated Classic Tools, prerequisite checks, Next tool-inventory probes and
  daemon routing to use the reorganised `tools` (`tools list`, `tools check`,
  `tools needs`, `tools install`, `tools remove`) and `dev` (`dev fake-data`)
  CLI commands and HTTP operations
  ([#2181](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
- Every task in the New UI now uses a curated task form with plain-language
  guidance, sensible defaults, inline validation, and a collapsed **All
  options** section — covering variant lookup, VCF comparison, report changes,
  FASTQ archive and restore, GTEx and regulatory annotation, regional
  methylation, paralogous gene typing, targeted copy-number screening, research
  panel checks, private Y variants, runs of homozygosity, and the full
  HIrisPlex-S form.
- GTEx expression overlap, regulatory-region annotation, and regional
  methylation now prefill compatible files from the Library, and unavailable
  task messages display plain task names instead of internal identifiers.
- Upload to YFull and Generate dFASTA now use the guided task layout. Choose one
  source, run with the suggested settings or adjust All options, and reopen
  saved results for that source.
- Upload to YFull now shows the resolved output filename (for example
  `gordon_hg38_Y_MT_T2T.bam`) in its description, sticky footer, and T2T
  option help once a source file is chosen.
- Trio-phase dFASTA now provides Library file selectors for Child, Mother, and
  Father roles matching Family trio.
- Translated all remaining Tasks page names, group headings, descriptions, and
  search text into German, French, and Brazilian Portuguese.
- Updated New UI global search to show each sub-tool's owning task name rather
  than legacy category labels.
- **DNA test files** use the reference bootstrap's prebuilt microarray targets
  and liftOver chains. Update the bootstrap on the Reference page (v1.0.2)
  before generating files. The "Allow missing public-data downloads" checkbox
  is gone from DNA test file generation, and **Lift over** no longer offers a
  chain download: everything ships with the bootstrap
  ([#2609, missing hg18ToHg19 chain on a GRCh37 run](https://github.com/WGSExtract/wgsextract-cli/issues/2609)).
- Before a run starts, DNA test files, **Lift over** and GRCh38 AADR exports
  report a library without bootstrap v1, or without the chain they need, and
  point to the Reference page. **Install** on the Reference page's microarray
  targets row now updates the bootstrap.
- Genome Viewer now expands to fill the available window space and resizes with
  the window, condenses missing-resource notices to first-sentence summaries
  with tooltips, and moves the trailing capabilities note to a title tooltip
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Genome Viewer VCF tracks now color variant site bands and sample genotype
  rows using IGV's A/C/G/T/N nucleotide palette (splitting heterozygous SNVs
  top/bottom by allele)
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Variant Calling matrix now hides redundant unavailable status text beneath
  each caller button while keeping the full reason in tooltips
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Promoted **Y tree** and **Mito tree** (renamed from **Haplogrep tree**, with `mitotree-rcrs` labeled **FamilyTreeDNA**) to Basic mode as inline multi-select checkboxes with non-commercial-use tooltips on the FamilyTreeDNA options, and removed the **Allow missing public-data downloads** checkbox from Ancestry and Admixture ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- Reference Genomes now highlights the Y-PAR-masked T2T-CHM13 v2.0 reference
  (`T2Tv20`) first as recommended and moves the unmasked `T2Tv20u` assembly to
  the advanced section
  ([#2626, T2T-CHM13 v2.0 masked Y PAR catalog](https://github.com/WGSExtract/wgsextract-cli/issues/2626)).
- Narrowed the one-time health acknowledgement in the New UI to clinical and
  medical interpretation reports (personal reports, report comparisons,
  pharmacogenomics, and polygenic scores) so general tools — gene and rsID
  lookup, VCF annotation and filtering, and gene typing — appear directly on
  the Tasks and Person pages.
- Removed the Settings toggle, restart step, and second confirmation checkbox
  for deleting generated output files on the local desktop; deletions still
  ask for confirmation, lab and original files remain protected from deletion,
  and remote sessions remain read-only.
- Always display already-saved Y-DNA haplogroup results alongside sample-sex
  context instead of hiding them when inferred sample sex does not match.
- Allowed shipped static documentation and repository links to open directly on
  trusted user click without being blocked by the offline network mode, while
  keeping exact URL validation and consent checks for sample-derived lineage
  links.
- The desktop app now runs on a single native Go background service (`wgsextractd`) instead of shipping a separate Node.js server alongside it, cutting installer size and starting faster across macOS, Linux, and Windows.
- Installed programs in the New UI now displays an animated spinner and live
  progress bar (with checked/total counts when streamed from the CLI) while
  checking installed tools
  ([#2682, Installed programs live progress](https://github.com/WGSExtract/wgsextract-cli/issues/2682)).
- Cached Reference genomes, Reference data, and Installed programs status probes in the desktop daemon (`wgsextractd`) using filesystem stat keys with singleflight request deduplication, `force` refresh bypass, and immediate cache invalidation after reference, settings, or tool changes.
- Kept the last known snapshot visible while refreshing Reference genomes, Reference data, and Installed programs, with a stable non-shifting inline refresh indicator and widened desktop table layout.
- Widened desktop page containers on wide screens across Library, Person, Tasks, Settings, Jobs, and guided tasks, and switched the Tasks page to a two-column card grid on wide displays while preserving single-column mobile layouts.
- Grouped the person photo actions directly with the avatar in the Person page header.
- Reference Data now installs all AADR v66.p1 SNP panels (HO, 1240K, and 2M) together as a single ~38 MB package (`wgsextract ref aadr --install`), and all three AADR formats on the DNA Test Files page unlock together once installed ([#2696](https://github.com/WGSExtract/wgsextract-cli/issues/2696)).
- Redesigned the Lineage cards on the Ancestry and lineage page with matching hero haplogroup typography for paternal and maternal calls, a two-column divided layout with aligned footers, a structured metadata list with tabular numbers, flush-left pill links for external tree sites, and quiet footer controls for viewing saved results and running again.
- Compacted the Person page Lineage and Ancestral Roots cards: shortened external
  tree link chips to **YFull**, **HRAS**, and **FTDNA** so all three fit on one
  row on desktop while preserving full destination disclosures, and tucked the
  source-file, lineage evidence, and ethnicity disclaimer footnotes inside
  collapsible **Details** disclosures.
- On female samples, emphasized the Maternal line (mtDNA) first in the Person
  Lineage card and collapsed the Paternal line into a quiet muted note with
  screening details tucked inside a **Details** disclosure, and moved the
  **Y-DNA unavailable** row in the Person tasks sidebar under a collapsed
  **More tasks** disclosure.
- Tidied the Person page **Sample sex** row so provenance is shown in a
  hover/focus/tap tooltip instead of inline parenthetical text, and renamed the
  re-check action to **Redetermine sample sex** once sample sex is already known.
- Renamed the **Microarray files** task label to **Make microarray files** so it
  reads clearly as an action.
- Moved the male sex-chromosome coverage depth note out of the front-line
  Coverage card into the **chrX** / **chrY** bar chart tooltips and the
  expandable **Chromosome coverage** table.
- Replaced inline word-definition disclosures across the New UI (including
  *What’s a haplogroup?* on Ancestry & lineage, *What’s a VCF?* and
  microarray-vs-genome notes on person pages, *What’s a reference genome?* on
  Reference genomes, *What are these files?* on microarray job outputs, and the
  Library file-format blurb) with accessible inline hover-and-tap definition
  tooltips supporting fine-pointer hover, touch/click toggle, keyboard focus,
  outside-click and `Escape` dismissal, viewport clamping, and light/dark
  themes.
- Single-file and batch **Unlist** dialogs in the New UI now explain why WGS
  Extract hides files instead of deleting them from disk (as a safety
  precaution so irreplaceable genome and sequencing files are never deleted by
  mistake), instruct users how to delete files manually in their file manager,
  and provide a **Show in folder** shortcut inside the single-file unlist
  dialog on the local desktop.
- Promoted the development build bar into the browser Top Layer (`popover="manual"`)
  so it stays visible and interactive above open modal `<dialog>` overlays, and
  adjusted modal `<dialog>` vertical bounds to reserve space above the bar.
- Embedded calculation and inline job progress bars on person pages now stretch
  fluidly to match their parent container width instead of stopping at a narrow
  static width.
- Library **Review fix** now queues **Sort and index** inline as a non-overwriting sorted copy for blocked VCF, gVCF, and BCF files (such as uncompressed VCFs whose compressed copy already exists) instead of navigating away to a separate tool form, so several files can be queued in sequence from the same dialog with live queued, running, and completion status and inline online-only confirmation.
- Paint the New UI Library and Person pages immediately from the daemon's cached snapshot and refresh in place in the background instead of blanking to a loading screen during initial reload or library refresh (#2738).
- Aligned paragraph widths across Learn lessons, the Glossary, narrow pages, and bounded cards to match their enclosing containers instead of chopping lines at narrow `ch` limits.
- Right-aligned table `Actions` headers and controls in Installed programs, Reference data, and Reference genomes, with top-aligned cells and consistent right-aligned numeric columns across New UI tables.
- Ordered multi-build badges canonically (`GRCh37`, `GRCh38`, `CHM13v2.0` / T2T) in Reference data.
- Redesigned the genome viewer “How to read it” guide into a full-width two-column card and removed the global `76ch` / `72ch` paragraph width caps across dashboard, library, person, viewer, reference, and utility pages.
- Replaced the inline raw filesystem path strip on Reference genomes and Reference data with a compact Settings link and an optional collapsed “Show paths” disclosure (hidden in remote sessions).
- Streamlined Reference genomes and Reference data row title cells with compact inline pills, curated human summaries, and technical catalog details tucked inside the collapsible `Details` drawer.
- Improved reference matching for canonical build aliases, FASTA filename stems, and non-CRAM files, and added direct Person, Identify reference, Realign, and Inspect file links to unmatched reference rows.
- Slimmed the guided task sticky action bar on `/next/task/microarray` and other guided tasks and eliminated sub-pixel horizontal overflow on wide viewports.
- Rebalanced Installed programs table column widths so the Program column takes the majority of horizontal space rather than Actions.
- Improved `/next/setup` checklist spacing, changed its primary button to “Continue to Library”, and linked “Network settings” directly to `/next/settings#network`.
- File-format pills in New UI file rows (`CRAM`, `BAM`, `FASTQ`, `VCF`,
  `gVCF`, `BCF`, `MICROARRAY`, `dFASTA`) are now tinted to match the storage
  breakdown category colors across light and dark themes.
- Moved standalone Microarray stats and File details & origin cards off the
  Person page into each file's File Detail page to reduce clutter while keeping
  the person's preferred coverage overview linked directly to its file page.
- Embedded the About details (versions, license, repository link, update
  status, and Copy versions) and **Computer name** directly inline inside
  Settings instead of hiding them behind an Open About dialog and disclosure.
- Tightened Problem report and Settings error alerts so every failure states
  why it happened and offers direct recovery actions (such as copying the
  report text or opening the GitHub new-issue page).
- Moved the New UI problem report flow out of the Settings Diagnostics accordion
  onto `/next/report-issue`, redirecting legacy `/next/settings#report-issue`
  links automatically.

### Removed
- Removed the legacy **YFull 10.01** option from the Classic UI Y tree selector ([#2624, lineage trees in Reference Data and multi-tree calling](https://github.com/WGSExtract/wgsextract-cli/issues/2624)).
- Removed the placeholder **Phone access** sidebar item and `/next/phone`
  notice page while keeping Genome viewer and remote-browser sign-in intact.

### Fixed
- Showed saved person photos across the Jobs page (running, queued, needs-attention, and history rows), job detail headers, sidebar live job progress, relatedness results, multi-person tool pickers, batch review and outcome lists, quick search, person task headers, Genome viewer track choices, person edit dialogs, and DNA match suggestions, reusing the shared 64 px thumbnail cache.
- Preserved person photo metadata in batch plans and resolved live person names in batch outcome summaries after renames.
- Displayed date and time consistently for failed, interrupted, and cancelled jobs (falling back from finished to started to created) and aligned History sorting with the displayed timestamp.
- Added vertical spacing around job log, command, setup, preflight, receipt, and conversion `<pre>` boxes so action buttons no longer sit flush against log output.
- Fixed overlapping Classic UI async updates across storage summaries, setup
  disk-space checks, network-mode refreshes, prerequisite checks, result card
  dialogs, app update checks/downloads/installs, and the browser folder picker
  so slower or cancelled requests no longer overwrite newer results or block
  follow-up actions
  ([#2294](https://github.com/WGSExtract/wgsextract-cli/issues/2294)).
- Convert can now make an unaligned BAM from FASTQ files assigned to a person
  in the Library. Convert also accepts `.fastq.bgz` and `.fq.bgz` inputs.
- Choose files and folders from allowed folders in the Classic and Next browser interfaces on Windows, Linux, and macOS. Next can also save results and logs to a new file in an allowed folder. Remote sessions can still view or download permitted files, but cannot browse server folders or save to them.
- Guided Convert and Ancestry and lineage use the output directory from Settings
  when no folder is chosen, even if the source is on read-only storage. Each run
  keeps its own subfolder, whether you choose a folder or use the server default.
- Runs from the Library save in `WGSEv6/` beside the lab originals by default. If the lab folder is read-only or not yet allowed, preflight explains why and offers **Allow this folder** or choosing another output folder. Finished jobs show the saved paths and let you open the output folder.
- Fixed mouse clicks on GATK and other fixed-type Variant Calling checkboxes
  being blocked by label tooltip click handling
  ([#2618](https://github.com/WGSExtract/wgsextract-cli/pull/2618)).
- Detached external file and folder opening from the app's process manager so
  opening or revealing results no longer stalls requests or closes the user's
  file manager or browser on shutdown, and fixed Windows Explorer file
  selection for paths with spaces
  ([#2647](https://github.com/WGSExtract/wgsextract-cli/issues/2647)).
- Prevented a port-agnostic `wgse_session` cookie on `127.0.0.1` or `localhost`
  from locking out the local desktop web UI with HTTP 403 while keeping all
  remote-listener session and origin protections intact
  ([#2647](https://github.com/WGSExtract/wgsextract-cli/issues/2647)).
- Open job event streams no longer hold workspace-use locks or block moving the
  Users Workspace or storage folders, and now close cleanly when a workspace
  move starts
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Job event watchers now use exponential backoff with bounded retries on server
  errors or stream closes, reconcile finished jobs over HTTP, and clean up
  missing watchers
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Native desktop Update and Uninstall menu commands now ignore overlapping
  clicks while an update or uninstall workflow is already running
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Tool forms no longer clear checked preflight state or flicker the Start
  button on unrelated background library refreshes, and active job result pages
  preserve the running view and live log across transient poll failures
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Toggling Allow removals before the job server starts no longer shows a false
  restart warning, saved-result lookups tolerate individual missing or failed
  historical jobs with per-request timeouts, native file pickers no longer time
  out after five minutes, and Remote Access now includes a Try again button on
  load errors
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Redesigned file rows on person and Library pages so long filenames stay
  readable across desktop and narrow viewports instead of wrapping vertically
  into narrow columns beside badges and buttons, unified the duplicate overflow
  menus into one actions menu per row, aligned the select-all toolbar and row
  checkboxes, and gave wide two-column person pages more horizontal room
  ([#2681](https://github.com/WGSExtract/wgsextract-cli/issues/2681)).
- Eliminated vertical table jumping and redundant re-polls on Reference data and Reference genomes, prevented mid-token wrapping in Build and multi-build Status cells, and organized secondary verify and remove row actions cleanly.
- Fixed Starter reference files displaying Not installed when installed without a version marker, and prevented uninstalled catalog genomes from showing auxiliary sidecar file sizes instead of download size or Unknown.
- Hid internal background query checks by default on the Jobs page and added a **Show background checks** toggle so user-initiated analyses stay front and center.
- Added localized placeholder text to browser-mode folder path inputs in Settings so it is clear why **Choose folder…** enables once a path is entered.
- Prevented **Version not reported** from wrapping onto two lines on the Installed programs page and improved column spacing and alignment.
- Served the Classic UI sidebar logo and browser favicon from the app's assets directory with strict path confinement and no symlink traversal, fixing the broken icon placeholder and 404 favicon responses.
- Recognized an already configured or installed WGS Extract Python environment when reporting Classic setup status and loading data tables, preventing false-positive Run Setup locks on My Genomes, Reference Data, Reference Genomes, and Tools.
- Prevented stacking two Run Setup banners when setup is genuinely incomplete by showing a single prompt per page.
- Consolidated repeated `Missing: BAM/CRAM` action captions into a single line while keeping disabled button tooltips and accessible descriptions intact.
- Added spacing before info icons inside checkbox labels, separated side-by-side inline option groups, and constrained table containers inside grid cards to eliminate horizontal overflow on the Classic Tools page.
- Restored saved whole-file coverage summaries (`coverage`, `depth`, and
  `depth_estimated`) on BAM and CRAM files in the Go daemon library snapshot so
  completed coverage runs appear on each person's page instead of `Not measured`.
- Person-page and task runs of Y-DNA and mtDNA haplogroup analysis no longer
  overwrite another person's saved `yleaf/hg_prediction.hg` or
  `haplogrep_results.txt` reports in the shared default output folder.
- Hide the **Open** action on binary sequencing, alignment, index, and
  compressed files (`.cram`, `.bam`, `.fastq`, `.vcf.gz`, etc.), hide
  host-only **Open** and **Show in folder** actions when browsing over
  Tailscale or LAN so **View** and **Download** lead, and display the server's
  error message if a file action fails.
- Library **Review fix** and **AddIndex** now offer **Rebuild index…** for files with stale indexes (`index: "stale"`) and support BCF files, uncompressed FASTQs, and blocked index repairs without dead-end rows.
- Batch **Ancestry proportions** and resource-backed batch analyses now resolve missing public data through the unified Batch Sheet consent flow instead of blocking every selected person.
- Yleaf preflight, `ref status`, and `tools needs` now recognize verified pre-#2676 version-keyed Y-tree folders and report only genuinely missing or mismatched modules.
- Microarray format matrix: label `23andMe` v2 as `v2` and mark it with the
  Build 36 footnote in both the New UI and Classic UI, and mark `SelfDecode`
  with the Build 38 footnote in the Classic UI to match the New UI and CLI
  ([#2692](https://github.com/WGSExtract/wgsextract-cli/issues/2692)).
- On Windows, the Reference Data, Reference Genomes and Tools pages no longer
  fail with "Process timed out after 15 seconds", and Tools loads faster on
  later visits.
- Prevented Safari from vertically squashing and clipping person group cards,
  format tags, and file facts inside the **Choose a person and file** dialog
  when scrolling multiple people.
- Fixed the "Program installation instructions" link in Settings > Installed
  programs to point to `https://wgse.bio/wgsextract-cli/install.html` instead
  of the broken `installation.html` URL.
- Fixed Linux connection cost detection in the desktop daemon so wired Ethernet
  and Wi-Fi hosts without NetworkManager (such as `systemd-networkd` / `iwd`,
  including alongside Tailscale tunnels) are detected as Full instead of
  falling back to Low data, while cellular and USB-tether uplinks remain Low
  data.
- Fixed **Open draft on GitHub** in separately authenticated desktop-bridge
  browser sessions (such as viewing a local desktop daemon over Tailscale or a
  reverse proxy where the browser origin is non-loopback while remaining a
  desktop session) to open the allowlist-validated draft URL in a new
  `noopener,noreferrer` browser tab instead of failing on host-side `xdg-open`,
  while keeping the daemon's `desktop_only` guard intact for ordinary remote
  sign-in sessions.
- Desktop daemon job listings, history pruning, guided saved-result lookups,
  coverage enrichment, and sex enrichment now order jobs using a persisted
  monotonic admission and completion sequence instead of whole-second
  timestamps and random IDs, so jobs created or finished within the same
  second or across a backward clock step stay in exact order across restarts
  ([#2759](https://github.com/WGSExtract/wgsextract-cli/issues/2759)).
- Keep library scan coalescing, in-memory cache reuse, and warm SSD cache reuse
  consistent across coverage, sex-evidence, and job-lineage enrichments so
  concurrent or cached scans never return a snapshot missing requested sex or
  lineage metadata
  ([#2760](https://github.com/WGSExtract/wgsextract-cli/issues/2760)).
- Library folder deep scans, genome comparison suggestions, and Python import
  probes now launch through the shared background helper launcher, scrubbing
  internal daemon environment variables (`GFC_*`), prepending the configured
  Python environment's tool directory to `PATH`, isolating each subprocess in
  its own process group, and terminating the entire child process tree cleanly
  on cancellation or timeout
  ([#2761](https://github.com/WGSExtract/wgsextract-cli/issues/2761)).
- New UI Node test and browser test runs now enforce a 120-second per-test
  timeout (`--test-timeout=120000`) locally and in GUI CI so a hung browser test
  stops promptly
  ([#2762](https://github.com/WGSExtract/wgsextract-cli/issues/2762)).
- Classic mode's Jobs list now renders saved run history reliably without
  failing on daemon-written timestamps or status fields, and option tooltips
  (such as in Haplogroup Analysis) now display localized text instead of raw
  string keys
  ([#2791](https://github.com/WGSExtract/wgsextract-cli/issues/2791)).

### Security
- Online-only job approvals no longer carry over to a different file through
  a directory symlink and a `..` path component. Use the file's direct path
  without `..` when creating or rerunning a job
  ([#2552, online-only approval paths](https://github.com/WGSExtract/wgsextract-cli/issues/2552)).

## [0.16.1] - 2026-12-10

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.16.1` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.16.1)).
- Microarray files, Convert and Ancestry and lineage now share a task layout with
  a consistent source-file card and a shortcut to a person's Tasks list when
  working with their files. The full forms stay under **All options**, and
  closing the section no longer clears the settings entered there. Convert shows
  its main action without opening **All options**, and the full forms scroll
  with the page while keeping their actions within reach.

### Fixed

- Opening **All options** in Microarray files, Convert and Ancestry and lineage
  no longer shows a second source picker or replaces the run controls. Advanced
  settings apply to the same run and are kept when you close the section.

## [0.16.0] - 2026-12-10

### Added
- New UI: preflight now offers consent-gated public-data download prompts for
  first-run Polygenic scores (PGS), ancestral roots, Y-DNA and mtDNA lineage,
  microarray / liftOver, and VCF annotation tools. Each prompt discloses the
  files, size (when known), source hosts, destination folder, and licence
  before any transfer, honours offline Network mode, and keeps defaults
  strictly offline (without enabling silent `allow_reference_downloads` in
  New UI Settings).
- Added a **Tasks** page to the New interface that lists everything WGS
  Extract can do in goal groups (sharing with DNA-testing and genealogy sites,
  lineage and ancestry, health and medicines, checking and tidying, making new
  files, specialist and advanced). Its search also finds Classic page names,
  such as *Generate dFASTA* and *yFull*. Capabilities that were only in the
  command line, such as variant lookup, FASTQ archives, private Y variants,
  runs of homozygosity and comparing two personal reports, now have tasks too.
- Each person now has a Tasks page with only the tasks that fit their files,
  reached from **More tasks for *name*** at the bottom of the person page.
- Health and medicine tasks are listed after a one-time acknowledgement that
  their results are for research, not diagnosis.
- Allow diploid consensus FASTA (`.dfna`, `.dfna.gz`, `.dfna.bgz`) files as
  inputs to the New UI DNA test / microarray export flow
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
- Recognize diploid consensus FASTA (`.dfna`, `.dfna.gz`, `.dfna.bgz`) files as
  `dFASTA` items in the New UI Library and file picker, with their custom icon
  and input selection for `raw/from-fasta`
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
- **Desktop UI & preflight parity for diploid consensus FASTA (`.dfna` / `.dfna.gz`)** (#2324):
  - **New UI:** Person pages now keep generated `.dfna` files as first-class inputs, recognize `.dfna` as a genome source for Ancestry, Lineage (Y/mtDNA), and Relatedness, expose dedicated quick tasks (*Inspect dFASTA*, *Compare dFASTA*, *Trio-phase dFASTA*, *Decode to gVCF*, plus *Polygenic scores* and *Pharmacogenomics*), and add `raw/info`, `raw/compare`, and `raw/phase` to the tools catalog and recipes.
  - **Classic UI:** Added **dFASTA (.dfna)** as an input source on *Generate DNA Test Files*, added **Diploid FASTA Inspection** (`raw info`) and **Compare dFASTA / Microarray** (`raw compare`) sections on the *RAW: Analyze & Report* page, and added **Trio/Duo Phase dFASTA** (`raw phase`) alongside **dFASTA to gVCF** (`raw from-fasta`) under Advanced on *RAW: Extract & Transform*.
  - **Server preflight:** Added bounded `.dfna` readiness checks (header readability, BGZF and `.fai`/`.gzi` index freshness warnings, cross-file build compatibility for `raw/compare` and `raw/phase`, relatedness pair counting, and reference-free readiness for direct `.dfna` workflows).
- The guided Ancestral Roots page has a third level of detail, **Regions**,
  when the result includes the regional view: shares of 37 named regions, each
  shaded within its continent's colour. The K=12 button is now called
  **Sub-continental** ([#2349](https://github.com/WGSExtract/wgsextract-cli/pull/2349)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.16.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.16.0)).
- Show run estimates in the New UI only when known and non-zero, consolidated
  into one summary per action strip instead of showing `0 bytes` or `Unknown`
  placeholders or duplicating estimates (#2285).
- Removed the per-action Recheck estimate buttons in guided flows; preflight
  estimates refresh automatically when inputs, dependencies, or window
  visibility change (#2285).
- Omitted unknown ETA placeholders on running jobs and transfers when no time
  remaining is reported (#2285).
- New UI now shows one progress view per running job on each screen, hiding the
  sidebar live-work card for jobs already shown on the current page and keeping
  a single progress bar on the person and Library views.
- Renamed internal concepts in the New UI across all four locales: *All tools*
  and *Tools* are now *Tasks* and *Installed programs*, *Users workspace* is
  *Your files folder* (with plain-language results-folder descriptions instead
  of folder slugs), *Interface: Next* is *New interface*, *Bootstrap support
  files* is *Starter reference files*, and *Core WGS Extract tools* plus its
  setup steps use *Bundled programs* and plain step names.
- Replaced the obsolete phone-pairing specification card on the Phone access
  page with a pointer to **Remote access** in Settings.
- In the New UI, empty states and short notes sit directly on the page, and
  Settings uses simple dividers between rows. Setup has one button to recheck
  installed programs and retry loading setup steps. On narrow screens, tool
  actions take up less space and the details stay in the page.
- The person page keeps its summary and shows a short list of the most used
  tasks for that person's files, with the file already chosen.
- Individual task pages keep the existing forms, and
  the microarray, Convert and haplogroup pages keep their guided layout with the
  full form under a collapsed **All options** section.
- New interface addresses moved: `/next/tasks` and
  `/next/task/<task>/<person>/<file>` replace `/next/tools`, `/next/tools/<tool>`,
  `/next/dna-test`, `/next/convert` and `/next/ancestry`; the Gene page is at
  `/next/gene` and installed programs at `/next/programs`. Old bookmarks to
  these pages no longer open them.
- Add has one **Scan a folder**. When its quick scan stops at a folder,
  entry or file limit, **Scan deeper** scans the whole folder in the
  background, with progress and **Cancel scan**. The scan skips symbolic
  links and says how many it skipped. On Windows, online-only files are
  listed, unticked, without being downloaded
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).

### Removed
- The separate **Find genome files in a folder** action; **Scan a folder**
  covers it
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).

### Fixed
- In the New UI, screen readers can hear the build notes for microarray files
  and why AADR 2M is unavailable. The format list explains that selecting an
  AADR panel omits CombinedKit v5 except for CHM13/T2T inputs.
- Quick and deep folder scans use the library version from when they started.
  If the library changes, refresh it to scan again and review the new proposals
  before importing (#2251).
- Changing allowed folders no longer restarts the job server in the middle of
  a Library comparison, while a Classic, Reference or Tools action is still
  reading its result, or while a submission is reaching the server after the
  page closed. The restart also waits until every helper process has exited.
  If folder changes delay Verify conversion, Move original or a conversion
  before it starts, you can try again.
- In Settings, the restart warning for Allow confirmed removals now clears once
  changing an allowed folder or choosing Apply now successfully restarts the
  job server, and stays visible if the restart is deferred or fails
  ([#2263](https://github.com/WGSExtract/wgsextract-cli/issues/2263)).
- On macOS, the desktop viewer and saved-file actions now detect online-only
  iCloud files without downloading them.
- Download and run waits until unrelated preflight errors are fixed. You can
  still install public resources separately.
- Guided ancestry and lineage can find a download-and-run job you approved
  before leaving the page, without starting a second job.
- Large quick folder scans can be imported without scanning deeper. Closing the
  panel cancels a deep scan even if it is still starting. Cancelling a refreshed
  deep scan restores a fresh set of quick results for review and import. When
  scan results are no longer available, the rescan notice no longer says the
  library changed.
- Gene typing links to paralog and targeted copy-number tools now select the linked BAM or CRAM.
- Changing the source on a file-specific microarray link keeps unsaved formats and filters and updates the address so reloading keeps the new source.
- When a background job adds a Library file, a person’s task page no longer discards edits in the current tool form.
- For a person with only a FASTQ pair, “Align to a reference” opens Align instead of Realign and lets you choose the reads.
- The New UI uses the resolved reference to show whether a microarray export
  with AADR saves CombinedKit v5, including when you enter a path or choose an
  explicit reference. The guided output preview includes the kit when it will
  be saved (#2526).
- Resuming a public download now asks separately before verifying a staged
  cloud-only reference file. Approving the file does not approve the public
  download (#2524).

## [0.15.0] - 2026-12-07

### Added
- Next checks conversion and ancestry settings offline before a run and shows
  the output size, temporary disk space and time estimates the CLI can provide.
- Person, Convert and Ancestry pages find saved results for the current source
  file. A DNA-test kit can show ancestry estimates, not haplogroups. A verified
  recovery move keeps the original on the same disk; it is not Trash.
- Results for samples in a shared VCF stay in Jobs rather than being attributed
  to a person from the file alone. Older VCF and BCF jobs without recorded
  single-sample evidence also stay in Jobs, as do ancestry and lineage results
  from BAM or CRAM whose single-sample read groups cannot be verified.
- The Next desktop preview guides you through running haplogroup and ancestry
  jobs and viewing the results reported by the server.
- Guided Convert checks whole BAM ↔ CRAM conversions against the original.
  When verification passes and the server permits it, you can choose to
  move the original to a recoverable folder beside it.
- The Next desktop preview guides you through converting BAM and CRAM files,
  exporting reads, or keeping a subset in a new file. The original is kept.
- The Next desktop preview guides you through selecting DNA-test formats and
  starting a local export from a BAM, CRAM or VCF file.
- Next can rerun offline jobs and resume catalog reference and HTTP example downloads from Jobs. Before a download, Next shows which servers will receive requests and where the files will be saved. Off mode blocks the transfer; approval in Low mode applies only to that attempt.
- Jobs has a States review sheet that shows the latest server record for each job status, saved results, and when the snapshot may be stale.
- In the installed Next app, review and assign multiple local genome files from Library or a person’s page. Register files in place, compare eligible VCFs locally, and confirm any missing-index work separately.
- Rename people, edit notes, unlist or restore files, and remove people from Library without deleting their files.
- The installed Next interface can use the local job server without exposing
  its access token to the browser. Next job submissions stay offline.
- Next opens saved DNA-test exports from Jobs, lists the files and format-specific next steps, and links back to a person when the recorded source matches their Library file. Show in folder works only for saved outputs still available in an allowed folder. Result details show recorded provenance on demand; starting another export and running the same job again are separate actions.
- Inspect a gene offline in New UI with optional reads and variants from one Library person. Review exon coverage and annotation provenance, filter and export variants, or open the exact locus in the genome viewer. Opening gene.iobio still asks for confirmation each time.
- The Next interface has eight offline genomics lessons and a searchable glossary. Public documentation opens in the system browser only when selected and permitted by the app’s network settings.
- Next Settings can move the users workspace, open the separate bundle folder, and manage the folders the CLI may browse. The app tells you when saved settings need a restart.
- Next Setup checks existing tools without installing anything. Settings can preview and copy a local problem report without paths, logs, credentials, or genome data.
- The Next interface can review first-run network choices, run setup, check local analysis tools and edit shared CLI settings.
- All tools in Next can choose compatible Library files, browse allowed folders, and select installed references. Enter a filename in an allowed folder for auxiliary files and custom references not listed by the genome browser. Offline preflight shows planned steps, resource estimates, and links to repair actions.
- File inspection, variant table, and personal report jobs can open saved results in Next. Report sections and variant searches use only the artifacts saved by that job.
- Open local genome tracks and their matching reference directly in New UI. Add BED, bedGraph or BigWig tracks, or jump from a saved extraction or finding to its recorded position.
- Next opens the built-in genome viewer for real local tracks, with a link back to Next. Its Phone access page explains the safeguards that pairing will need without offering pairing controls before they work.
- Open indexed BAM, CRAM and compressed VCF files directly from a person’s Library or a saved job result in Next. The viewer stays local, selects an installed reference, and returns to the same person or result. Missing files, indexes and references point to repair options.
- Run Ancestral Roots (an Admixture calculator), haplogroups, quick coverage, file information or
  microarray exports for several people at once. Review each selected Library
  file, skip matching saved results, and follow each job to its result. Approve
  any catalog FASTA or ancestry panel downloads before the batch starts. The
  analyses themselves stay offline. Review missing local data before submitting,
  see reported results in the Library, or cancel the remaining work. Lineage
  and kit batches stay in Jobs when the Library reloads.
- Choose the New UI’s interface language in Settings or let it follow the
  system. The Classic and New interfaces share the saved language choice.
- Use the New UI, including its Learn lessons and glossary, in English,
  German, French, or Brazilian Portuguese.
- Next can make missing indexes for several Library files in one go. Review what will be written, then follow progress and see which files still need attention.
- Next can download catalog reference genomes and public examples after you review the source, local destination and transfer size, when known. Watch or stop the transfer in Jobs. Verifying or indexing an installed reference is a separate offline action.
- Reference data groups exact matches for files in Library, shows installed size and disk, and can create new reference folders inside the users workspace without going online.
- Settings can launch the new desktop UI preview. Classic remains the default
  and still opens local genomes; the new Library is available with demo data
  in the developer preview.
- The Next Library shows source and result filenames, index presence, and
  declared alignment sort order in the file table.
- In the opt-in local Next preview, rename a person, edit their note, or remove
  them and leave their files unassigned. Unlisted files can be restored from
  the Library. No files are moved or deleted.
- The Next development preview can read a running CLI server's genome library and disk inventory without sending its bearer token to the browser.
- A person's page in the Next Library shows the folder they stand for.
- In Add files, compare a small VCF with files already in your local library.
  Review the evidence and choose a person before confirming the assignment.
- The Next Library shows running jobs’ disk budgets beside live free space.
  It identifies unavailable estimates instead of treating them as zero.
- Next shows the local reference inventory, index status, partial downloads and available catalog genomes. Catalog references can be removed after confirmation when the local server explicitly allows it.
- The next desktop interface shows live jobs, queued work and past results. Stop a job after confirmation, or rerun it offline from its saved settings.
- Next shows server downloads separately from analysis jobs, with transferred bytes, an estimate when known, and a Stop control.
- Open index, sort and compression repairs from a blocked tool or Library
  review with the affected file already selected. Missing catalog references
  link to the public-download review.
- In the opt-in local Next preview, Add files can browse allowed folders and
  add a genome to a person without copying the file.
- The Next interface has a searchable All tools catalog. Forms use the
  connected server's options and check inputs before starting a job.
- Choose **Run several callers** in Variant calling, DeepVariant, GATK or
  Clair3 to check which callers can use one BAM or CRAM, then queue the
  selected calls together. Each caller has its own output folder and result.
- All tools now includes FASTQ merge and split, DNA-test compare, liftOver and
  merge, VCF index removal, gVCF conversion, DISCVRSeq VariantQC, Granite QC,
  and reference N counts. Index removal still requires destructive permission.
- Copy the equivalent terminal command from Next Jobs or the tool action bar.
  It uses the arguments recorded by the worker, including the resolved paths
  and network mode.
- The Next Jobs detail and tool action bar can show live job output. Scroll up
  to pause following, copy the displayed text, or download the full log.
- Manage gene maps, dbSNP, cytobands, microarray targets, AADR 2M, YBrowse, and
  VEP caches from Reference Data. The page reports local status, and downloads
  show the planned sources, destinations, and known sizes before starting.
- Datasets can install and check the small test genome and review public
  example transfers individually, by tag, or as a collection.
- Reference Data now shows the exact catalog filenames and both library roots.
  Verify local FASTAs, choose BWA or BWA-MEM2 for indexing, or count N bases.
  Track and stop reference transfers without leaving the page.
- Next Settings can choose or move the six shared folders, return the users
  workspace to its default location, check folder sizes and storage warnings,
  and save the atomic-output preference.
- Next can preview and copy a redacted problem report and, after confirmation,
  open a prefilled GitHub issue without submitting it.
- New UI Setup can run, rerun, and cancel the same locked runtime installer as
  Classic. It shows local tool status, installation steps and a copyable log.
  You can install or remove optional tools, including Dorado after accepting
  its license. A tool check that identifies a missing dependency links to that
  tool in Setup without clearing your inputs. If the local job server fails,
  Next offers a retry, Setup and a startup log. The sidebar and About show
  available app updates only when update checks are enabled.
- Relatedness results show pair estimates, comparisons with the expected family,
  sample checks and ancestry estimates when available. Open saved comparisons
  from each participating person's Results section.
- Switch between Classic and the New UI from either sidebar without restarting
  the app or stopping running analysis jobs.
- Set the SSD working-copy policy, cache folder, size cap and idle limit in New UI Settings. See which copies are in use and remove idle copies without touching the originals. Job details show how much SSD working-copy space the job used.
- The New UI's Settings shows saved job history usage and lets you change how
  many recent jobs to keep and how much storage to target. The Jobs page can
  show all retained jobs ([#2101, job history retention](https://github.com/WGSExtract/wgsextract-cli/issues/2101)).
- The New UI shows how many Y-DNA markers support or conflict with a saved
  haplogroup call, and explains the recorded Yleaf quality checks in a
  disclosure. Older results still work without these counts.
- Until setup has succeeded, the Setup section has Report a Problem. It opens
  a pre-filled GitHub issue with the app and system versions and the failed
  setup step's output, with your home folder and user name removed; the full
  bug report needs the CLI that setup installs
  ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).
- On Windows the installer can install WGS Extract for every user of the
  computer, in `%ProgramFiles%\WGSExtract`: an administrator's account
  installs this way by default, and a standard user still installs for
  themselves. Installing for every user replaces a copy installed for the
  current user, keeping its setup and data, and offers to turn on Windows
  long paths. Updates to a copy installed for every user ask for an
  administrator; a standard user is told to ask one
  ([#2154, install for every user](https://github.com/WGSExtract/wgsextract-cli/pull/2154)).
- Y-DNA and mtDNA haplogroup results in the New UI now include user-clicked
  **Open on YFull** (YTree / MTree) and **Where it’s found (HRAS)** buttons.
  Only the URL-encoded haplogroup name is included in the URL, nothing is
  fetched in the background, and opening a link respects network consent and
  **Network mode** ([#2171, lineage links to HRAS and YFull](https://github.com/WGSExtract/wgsextract-cli/issues/2171)).
- New UI Library quick fixes and preflight diagnostics now detect unsorted
  plain, gzip, or unindexed BGZF VCFs and offer a one-click "Sort and index"
  fix backed by `vcf/sort`, which writes a sorted, indexed copy beside the
  original and lists it when the job finishes
  ([#2176, VCF sort operation](https://github.com/WGSExtract/wgsextract-cli/issues/2176)).
- Made **Generate dFASTA** and **YFull upload** first-class actions on each person’s page when a suitable file is present, deep-linking into the tool form with that file preselected.
- Added a compact **Common tasks** strip at the top of **All tools** featuring DNA-test files, Generate dFASTA, YFull upload, Y and mtDNA haplogroups, and Ancestral Roots.
- Added a **YFull upload** preset (`extract/y-mt-extract` with T2T CHM13 v2.0 enabled by default) with upload-ready output naming, local T2T reference readiness and preflight download guidance, and an on-click link to YFull’s upload instructions.
- Added Classic page-title search aliases across global search and the tool catalog so every Classic page name resolves to a New UI destination.
- Added a **Use names in links** privacy switch (on by default) in
  **Settings → Display** to omit person and file names from local page URLs
  when sharing screens or links.
- The New UI now includes a 14-icon WGS Extract genomics icon set (`WgseIcon`)
  for genomes, chromosomes, Y-DNA, mtDNA, haplogroups, reference genomes, VCFs,
  dFASTA, YFull upload, microarrays, coverage, ancestry, relatives, and
  person-with-genome actions, wired across the sidebar, All tools categories
  and list, person page tasks, and Library rows.
- New UI Reference data now supports consent-gated installation and updates,
  offline verification, confirmed removal, build/release selectors (hg38/hg19
  for CADD, GERP and PhyloP; v2.1.1/v4.1 for gnomAD), and offline source,
  license, purpose, version and size details for ClinVar, REVEL, gnomAD, CADD,
  GERP, PhyloP, SpliceAI, AlphaMissense, PharmGKB, Ancestral Roots, and the
  reference library bootstrap ([#2194](https://github.com/WGSExtract/wgsextract-cli/issues/2194)).
- Added an off-by-default **Allow confirmed removals** opt-in in Next Settings
  (saved as `server.allow_removals` in `config.toml`, local desktop only) that
  launches the bundled loopback job server with `--allow-destructive` after
  restarting WGS Extract so confirmed removal of alignment and VCF indexes,
  sample overrides, installed reference genomes, reference data, VEP caches,
  and the test genome can run, and added an explicit confirmation dialog in the
  Next Tools form before running destructive operations ([#2195](https://github.com/WGSExtract/wgsextract-cli/issues/2195)).
- Exposed **View files on a remote server** directly on the New UI **Genome
  viewer** (`#viewer`) page with native controls for importing or forgetting a
  private server `config.toml`, selecting remote track/index/FASTA paths and a
  locus, reviewing explicit transfer consent (including unencrypted HTTP and
  Network-mode offline notices), and revoking session grants on close.
- Allowed folders added or removed in Settings now take effect immediately when no jobs are running by restarting the local job server automatically, deferring with an in-place Apply option only while a job is active.
- Added an inline "Allow another folder…" shortcut backed by the native OS folder picker and confirmation prompt inside the Next UI Add Files and Tools path pickers on the local desktop.
- New UI inventory tables (Library, Reference genomes, Reference data, and
  Tools) now support multi-word keyword filtering with live match-count
  announcements, clickable keyboard-accessible column sorting (including
  numeric byte-size, coverage, file-count, and version sorting), narrow-screen
  sort controls, a Reset order button, and a Clear filters empty state.
- **New UI DNA-test export (`#dna-test` and `#tools/microarray`)**: added **Select Recommended**,
  **Select All**, and **Select None** quick-selection presets, the complete Classic vendor and chip
  revision matrix (CombinedKit v3/v5, 23andMe, AncestryDNA, FamilyTreeDNA autosomal and Y-only,
  Living DNA, MyHeritage, tellmeGen, Genera, MTHFR Genetics, meuDNA, SelfDecode, and Nucleus
  Genomics with Build 36/38 footnotes), and an opt-in **Reich Lab · Research panels** (AADR HOv1,
  1240K, and 2M) section. AADR 2M stays disabled until its ~135 MB SNP panel is installed locally
  via the existing explicit download consent flow or **Reference data**, and missing local
  `microarray-targets` data links directly to **Reference data** while keeping exports offline by
  default ([#2201](https://github.com/WGSExtract/wgsextract-cli/issues/2201)).
- In the New UI Jobs view on the local desktop, you can now remove individual
  finished history entries, select multiple entries to remove, or clear all
  finished history with a confirmation stating that saved output files on disk
  are kept ([#2203, job history deletion](https://github.com/WGSExtract/wgsextract-cli/issues/2203)).
- Next UI About dialog now shows the app version, bundle version, and installed CLI version from local sources, adds a Copy versions button for bug reports, and provides a clickable consent-gated project repository link.
- Added optional remote sign-in under **Settings → Remote access** (**Allow signing in from other devices**, off by default). Turning it on stores a salted scrypt password hash in `config.toml`, starts a separate all-interfaces remote listener (configurable via `server.remote_port`, keeping the desktop listener loopback-only), displays the connection URL(s) with an unencrypted-HTTP/Tailscale notice, serves a password sign-in page without the desktop API token to non-desktop devices, sets a 30-day `HttpOnly`, `SameSite=Strict` (and `Secure` over HTTPS) session cookie with rate-limited failures, and lists signed-in devices with per-device sign-out. Changing the password ends every session while keeping remote access on and listening; turning remote access off ends every session and stops the remote listener.
- New UI Library (`Add files` → **Scan a folder**) and Classic My Genomes now
  support folder-level scanning with **Folder layout** (`auto`,
  `single-tester`, `subfolders-per-tester`, `multi-tester`) and
  **Original vs. generated** (`auto`, `top-lab-subfolders-generated`, `mixed`)
  qualifiers, plus pre-import review to rename/merge people, flip file origins,
  and move files between proposed entries
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- New UI person pages now display `Lab original` and `Generated` badges, a
  **Hide generated files** toggle, and per-file menu actions to toggle origin
  or move a file to another person
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Display detected person photos in the New UI sidebar and person page header with initials fallback, HEIC browser-decode fallback note, and **Choose photo…** / **Remove photo** controls on the person page ([#2191](https://github.com/WGSExtract/wgsextract-cli/issues/2191)).
- New UI Library now supports recursively scanning an allowed folder into
  reviewable person and file proposals with **Find genome files in a folder**
  in `#add` (with Add selected, Add all,
  Dismiss, and a clear limit notice when more files exist), reusing the
  existing `mygenomes scan` grouping without a 20-file import ceiling
  ([#2198](https://github.com/WGSExtract/wgsextract-cli/issues/2198)).
- New UI Library and `#add` now let you create a named empty person (with
  optional relationship and note) before genome files exist
  ([#2198](https://github.com/WGSExtract/wgsextract-cli/issues/2198)).
- Added person and file metadata management in the New UI Library matching
  Classic's My Genomes entry editor: edit `First tested` on a person, set a
  person's default alignment/VCF/FASTQ file, toggle files between Lab and
  Generated roles, select multiple files on a person page for batch origin
  updates or batch unlisting, and optionally delete verified generated outputs
  with an explicit off-by-default confirmation showing exact file paths when
  removing a person ([#2199](https://github.com/WGSExtract/wgsextract-cli/issues/2199)).

### Changed
- Bump the bundled WGSExtract CLI installer target to `v0.15.0` ([release notes](https://github.com/WGSExtract/wgsextract-cli/releases/tag/v0.15.0)).
- Next Jobs separates queued analysis from downloads, shows reported steps
  and timing, and names the person when the Library can identify the job.
- Failed or interrupted jobs offer recovery links for known problems. For
  supported operations, check another output folder before starting a new
  offline attempt without changing the original job.
- The Next desktop guides show the selected source first. Conversion and
  DNA-test exports keep estimates, disk space, and repair links beside the
  action while you scroll. Ancestry shows which populations carry each
  component most when the reference panel reports them, and sends a blocked
  sequencing file straight to the repair it needs.
- Next desktop Jobs separates analysis, waiting work, downloads, and recovery. Jobs linked to a person use their name, and History shows recent results first with older runs available on demand.
- Saved results group files, format guidance, and recorded run facts. A shared folder action appears only when the app can verify the files are together.
- The state gallery previews the same empty, loading, and recovery designs used by Jobs, Library, and saved results.
- Next’s Learn pages match the v2 lesson and glossary layout, with a return link in each lesson’s top bar. Contextual links open local tools, and expandable fictional examples explain ancestry intervals, ClinVar review stars and variant read support. Back restores the expanded example and your place in the lesson.
- Next’s Learn lessons link to local workflows and glossary definitions. Section links can be reopened directly, and Back returns to the link you followed. New fictional examples explain ancestry intervals, ClinVar review stars and variant read support.
- The Next Library groups related people and paired reads, shows verified lineage
  and realignment progress, and uses short names for storage locations.
- Add files keeps the allowed-folder picker, assignment review and confirmation
  together. Person pages explain what each source can do and link to saved results.
- Next’s Library shows which files need an index or reference and lets you
  review repairs before running anything. Person pages show their files and
  provably related outputs. Use Ctrl+K (Command+K on Mac) to find a person or
  page without leaving the app.
- Next keeps navigation visible while pages scroll, puts contextual return
  links in the top bar, and searches people, files and tools from one palette.
- The sidebar highlights user jobs instead of background checks. Theme
  selection now lives under Settings → Display.
- All tools shows compact source rows, task-specific choices and a shared
  output and estimate strip. Compare trio members by role, choose and combine
  annotation scores, and reorder local annotation steps. Check inputs validates
  the current recipe offline before starting a job.
- Restricted scopes require an explicit region or gene, and switching scopes
  requires a fresh input check. A dry-run receipt no longer hides the real
  Start action.
- Detailed Coverage switches between depth bands and BED targets without
  sending both options together.
- Scope choices keep their drafts when you switch between them. Annotation
  chain runs only the selected scope, including a BED panel when chosen.
- Next Settings and first-run setup show a shorter workspace path and available space. The tools inventory separates local diagnostics from environment management instructions. Reference data compares each person's known build and exact reference status, and explains how to prepare offline viewer data.
- Reference data includes build-only gVCFs. The tools inventory shows how to review a required license before accepting it and installing the tool from your terminal.
- The scoped Next viewer puts position search, zoom, the starting-position
  shortcut and the opened track’s visibility control beside the title.
- Relatedness now lets you choose several people from the Library or add files from allowed folders. It can preview and use recorded family roles without guessing missing parents or sex. Library selections survive reopening a tool link. Merge read files, merge variant calls, comprehensive analysis, PharmCAT and checksums also have multi-file pickers.
- Tools check complete inputs offline after opening or editing them. The action strip shows readiness, then job progress, Stop, and a result summary or log without taking you away from the form. After a successful run, you can reopen the inputs without starting another job.
- Quality, file, extraction and lineage recipes now show local compatibility
  and offer compact mode choices where the CLI has alternatives. Saved results
  show recorded measurements, including chromosome coverage and Y-STR marker
  evidence when available.
- New UI Jobs links directly to recovery when a failed job reports a missing
  prerequisite. Results explain when no manifest was saved and offer file
  actions only for confirmed files. Guided conversion and DNA-test exports keep
  checks separate from the sticky summary, and ancestry shows which uncertainty
  information the saved result includes.
- The New UI shows the same file details and status labels in the Library and
  on person pages. Paired reads share a row, and file actions stay in place when
  the overflow menu opens.
- The New UI uses buttons for common actions such as adding a person's files,
  opening coverage and saved results, and moving between setup and reference data.
- The New UI reviews paired FASTQ files as one item and links back to the person
  after adding them. Person pages explain when a realignment is useful and
  suggest the new alignment only after its result is verified. Library and the
  sidebar distinguish running jobs from jobs that need attention.
- Next links tool instructions, DNA-test results and person pages to the
  relevant lesson sections. Lesson examples and the read pileup are easier to
  find.
- The Next genome viewer labels authorized tracks with their local filenames
  and, when known, the person they belong to.
- Next’s main tool recipes show compatible inputs and check local prerequisites
  before running. Alignment makes paired reads explicit, and supported score
  workflows let you review and change the processing order. Saved results show
  recorded outcomes and open their verified local files from the recipe.
- The Next Library lists one entry per person rather than one per subfolder,
  shows which subfolder each file is in, and orders a person's files as
  alignments, reads, variant calls, then DNA-test files.
- Install or remove analysis tools in Settings, alongside their status and
  version. When a task needs a missing tool, its setup link opens the matching
  row, and you can return to the task without re-entering your inputs.
- Next keeps first-run actions near the setup checklist, summarizes tool checks
  before showing details, and groups folder and report controls in Settings and
  Reference data. The sidebar only flags available updates; the installed app
  version is in Settings under About.
- Next shows saved coverage on job and person pages, including measured
  chromosome depths, breadth and verified TSV depth bands. The Library shows
  verified whole-file depth for registered alignments outside sample workspaces.
- Next Jobs shows the library people and input filenames for running, queued,
  failed and saved jobs. Queued rows report their current position and what
  is holding them up when the server knows.
- See where a job started and read what to do next for common failures.
  Logs include the submission context and recorded command when available.
- Find datasets at the top of Reference data. Installed checks sit with the genome inventory, and dataset download controls sit with the examples they apply to.
- Scan filenames more easily in Library and open the batch picker without a repeated control above the form.
- Keep tool checks and evidence together, and make the tool catalog easier to use in narrower windows.
- Keep file details and controls together in Add files, person pages, guided tasks, and the variant caller matrix.
- Coverage has its own section on the person page, with a file selector when
  several alignments are available. Mitochondrial depth is shown
  separately so it no longer compresses the nuclear chromosome chart.
- The app icon now carries a large light cyan "6" for WGS Extract v6.
- Generate Microarray files now says microarray instead of DNA-test and lists
  genotype analysis sites that accept uploads today: Gene Inspector, Genvue,
  PatientUser, Genomelink, DNAGenics and GEDmatch. MyHeritage and FamilyTreeDNA
  no longer accept uploads. The pane names gVCF as an input and notes that
  mentioning a third-party company or service is not an endorsement. Its
  button is Generate again, in Basic and Advanced
  ([#2152](https://github.com/WGSExtract/wgsextract-cli/pull/2152)).
- The Generate dFASTA page's description now says the BAM/CRAM's gVCF is kept in
  the output folder, that a region to try one chromosome first is set in
  Advanced mode, and points to the RAW: Extract & Transform page for turning a
  .dfna back into a gVCF.
- The **Viewer** button on BAM / CRAM: Analyze & Report and VCF / gVCF:
  Analyze & Report is now **IGV Viewer**.
- The detailed Information card right-aligns the MAPPED and RAW numbers, so
  they line up with each other and with their column headings.
- **Ancestral Roots** asks before it runs when its reference isn't installed:
  Cancel, Continue (after installing it yourself), or Install and Continue,
  as other actions do for their reference data.
- The New UI now gives **Reference genomes**, **Reference data**, and **Tools**
  their own sidebar pages under "On this computer", each with a single
  filterable table and inline row actions for downloading, cancelling,
  verifying, indexing, installing, and removing items, while Settings focuses
  on configuration.
- Updated Classic page manifests and the New UI catalog, guided views, batch
  analyses, job result readers and translations to use the reorganised
  `ancestry`, `lineage`, `health` and `reads` CLI commands and `/v1/ops/...`
  operation names
  ([#2181, CLI and API reorganisation](https://github.com/WGSExtract/wgsextract-cli/issues/2181)).
  Saved job records and result manifests on disk are migrated automatically
  once when the local server starts after upgrade.
- The New UI Library now shows one summary row per person (and person cards on narrow screens) with compact file type counts, build, coverage, live job progress, attention badges, and quick-fix counts, plus inline search, status filtering, and a secondary All files view. Clicking a person opens their page with the full file list.
- Replaced hash-based New UI URLs (`#…`) with History API path routes under
  `/next/` (such as `/next/people/<slug>`, `/next/ancestry/<slug>`,
  `/next/jobs/<short-id>`, `/next/tools/<tool>`, and `/next/references/genomes`)
  using readable display-name slugs with a stable short ID suffix so bookmarks
  survive renames and deep links reload cleanly across the desktop server,
  Tauri shell, phone access, and dev server.
- **Phone access** now uses the smartphone icon in the sidebar, page header,
  and notice card instead of a server icon.
- Updated the **Settings → Network** remote viewer link in the New UI to open
  the in-app `#viewer` page instead of navigating away to the legacy standalone
  viewer.
- **New UI DNA-test default selection**: unified the initial and **Recommended** selection across
  `#dna-test`, `#tools/microarray`, and batch analyses to match Classic's recommended set
  (`all`, `23andme_v5`, `23andme_v35`) instead of the earlier Next-only `all` + `myheritage_v2`
  default ([#2201](https://github.com/WGSExtract/wgsextract-cli/issues/2201)).
- My Genomes edits in Classic view (saving an entry, adding, removing or
  marking files, setting the default and removing entries) run in the
  background instead of adding rows to the Jobs list and Run history. A failed
  edit still opens an error tab with the command's output.
- New UI Library and Classic My Genomes now share the same catalog database so
  switching views preserves entries and edits
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Generated outputs are no longer flagged for fixes, missing reference genomes
  appear only as non-blocking warnings without fix offers, stale indexes on
  original files offer quick index refresh, and uncompressed original FASTQs
  are flagged
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Updated New UI terminology across all locales from `kit` / `DNA-test` to
  `microarray` / `genotyping result` and from `Proportions` / `Estimate
  proportions` to `Ancestral Roots (an Admixture calculator)` / `Estimate
  Mixture` ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Online-only Windows cloud files (OneDrive Files On-Demand placeholders) are
  now shown with an **Online only** state in the Library, file picker, and
  Classic My Genomes table without triggering downloads. Actions that need
  contents prompt to make the file available on the device first, and opening
  an online-only file in the viewer or running a tool requires explicit
  confirmation before downloading
  ([#2223](https://github.com/WGSExtract/wgsextract-cli/issues/2223)).
- Sidebar, library table, and person header avatars now request size-bounded
  thumbnails (`64` px and `256` px). When the server can't make thumbnails, the
  app downloads the original photo once and shrinks it in the browser for both
  sizes. A large photo the browser can't shrink, such as HEIC outside Safari, is
  kept in memory only while it's on screen and is revalidated from the browser
  cache when shown again ([#2218, person photo thumbnails](https://github.com/WGSExtract/wgsextract-cli/issues/2218)).
- Rewrote New UI messages, errors and labels to describe the person’s task and
  the fix instead of internal architecture details such as the job server, CLI,
  runtime, bundle, recipe or preview (#2281).
- Show the New UI top-bar connection status only for exceptional states
  (disconnected or remote sessions) while keeping status announcements
  accessible for assistive technology (#2284).
- Replaced the duplicate unlabelled Jobs count pill in the New UI sidebar with
  a single active-job count alongside a warning indicator for jobs needing
  attention (#2284).
- Removed the permanent `Mandatory` tags from rows in Settings → Tools;
  required-tool health remains summarized above the table (#2284).
- Mapped every operation, schema field and enum value in the New UI through the
  localized string catalog (including established sequencing platform and build
  names) and failed closed to generic labels instead of showing raw identifiers
  or CLI help text (#2282).
- Labelled fields that several tools share by what they do in each tool, for
  example the Y-DNA option that bypasses the female-sample safeguard, and kept
  the safety warnings, such as the haplogroup bias of assuming reference bases,
  in localized help (#2282).
- Kept the restrictions and caveats from each tool's command-line help in the
  New UI field help, for example that treating missing pharmacogene positions as
  reference is only for whole-genome variant files and can't be combined with a
  matching alignment (#2282).
- Removed “offline” from New UI action labels (*Run again*, *Resume*,
  *Start in this folder*, *Verified*, and *Automatic*), moving the local-only
  distinction into help text where relevant while leaving network consent
  prompts unchanged (#2283).
- De-duplicated repeated privacy and no-download reassurances across New UI
  screens so the reassurance appears once on Library and in Learn › Privacy
  (#2283).
- Replaced the New UI cyan-to-magenta progress bar gradient with a solid primary
  fill, switched dark-mode primary buttons from bright cyan to a high-contrast
  light neutral, and consolidated theme tokens into `v2-tokens.css` with unused
  tokens removed (#2289).
- Standardised New UI icons to 16 px (inline) and 18 px (navigation, headings
  and notices), replaced the Terminal icon on Jobs with a task-list icon,
  reserved the Wrench icon for file-fix actions instead of Tools, and used the
  WGS Extract genomics icons in Common tasks and Jobs cards (#2289).

### Fixed
- Switching between alternative inputs in All tools clears incompatible fields and names what changed. Imputation no longer keeps a manually entered BAM when you select a Library VCF.
- Next Jobs puts reported steps in order when live history catches up after
  the initial snapshot, and ignores repeated events when reconnecting.
- If an uncertain rerun is still absent after refreshing Jobs, the user
  can explicitly unlock retry controls without starting another job.
- Leaving and returning to Jobs no longer lets the same rerun be submitted
  again while its request is in flight or before the accepted attempt is listed.
- Next opens the Library using the folders configured for the local CLI server
  instead of scanning your entire home directory. Jobs no longer report a
  connection error while the Library is starting the server.
- Genome viewer now renders reads when the matching compressed FASTA has a
  single BGZF data block or the viewer needs bases from its final block.
- Next can batch-compress small plain VCFs into indexed copies beside their originals. Verified copies are grouped with their originals.
- The Library explains empty files and incomplete headers and accepts larger valid VCF headers. Empty files and fragments can be hidden without deleting them.
- Next explains why a cut-off VCF can't be indexed. When a broken merge appears to have been made from Ready files for the same person, it points to those files and offers to hide the broken copy without deleting it.
- Person pages keep reassigned files visible, show verified alignments made from
  raw reads, and offer to estimate coverage for alignments without a measurement.
- Resuming a reference from Reference data now links the matching interrupted transfer in Jobs. The original moves to History, and Jobs cannot start a second retry while the first is being submitted.
- Next shows complete filenames in the Library, clearer reference names and storage totals, and no longer draws a focus ring around the entire page when you navigate.
- Small file sizes in Next now use the correct singular or plural byte unit.
- Next keeps spaces around separators in tool output folder summaries and job failure messages.
- Tools explains which variant file is used when both input fields are filled,
  and labels the FASTA field in the reference index repair.
- A person’s failed job now shows recovery actions, including a download
  review for missing PGS Catalog data. Jobs and preflight checks put the
  plain-language cause first and keep command-line details out of the way.
- Library can queue a compressed, indexed copy of a large plain VCF after
  showing the estimated disk space. The original stays unchanged.
- The New UI now fits phones and small tablets, with a navigation drawer,
  larger touch targets, and readable relatedness cards and result tables.
- The New UI groups common numbered FASTQ mates in the same folder.
- Repeated file and job actions use secondary buttons, and Coverage gives
  read lengths and reference names room to stay on one line.
- Retry eligible interrupted or failed analyses with fresh public-download
  consent. Jobs links reruns by the earlier run’s time and moves resolved or
  dismissed failures out of Needs you without deleting their history.
- New UI Settings displays resolved workspace paths without changing saved settings.
- The reference genome removal confirmation explains which files are deleted and which stay in place.
- Keep confidence ratings and labels separate in the per-file sample sex evidence.
- Batch analysis shows localized names and data requirements instead of translation keys.
- Coverage cards link their reference label to the glossary.
- In the New UI, browsers on another computer can view saved reports and small
  text files, or download files from the Library and job results. File manager
  actions and native file pickers stay on the computer running the app.
- Job logs remain local because they can contain full file paths and run
  details. The desktop app uses a native dialog to save downloads.
- Clicking the current person or Genome viewer in the Next sidebar now closes the open track. The viewer can also read indexes linked to regular files within the same allowed folder.
- The Library screens supported genome files for sample sex and shows the
  evidence and any declaration on the person's page. When the evidence
  supports a female call, Next disables new Y-DNA work and offers mtDNA.
  Previously saved Y calls remain reachable with “View anyway” when they
  aren't meaningful. Long exclusion lists are available behind a disclosure.
  Summaries prefer an attributable call, and runs made with Force say so.
- Switching pages, toggling Basic/Advanced mode, or changing appearance settings now redraws immediately instead of waiting for saved state writes.
- The update offered before first-time setup has finished has Not Now next to
  Download, so setup can carry on in the installed version
  ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).
- On Windows, setting up the WGS Extract CLI after an app update no longer
  fails at once with "Cannot lock WGS Extract CLI setup". Setup waits for
  another Setup to finish, stops one left running by an app that has closed,
  and otherwise says what to do. Installing an update stops a running Setup
  first ([#2150](https://github.com/WGSExtract/wgsextract-cli/pull/2150)).
- Ancestral Roots in the New UI now keeps the same colour for a region across
  people and results, even when their largest shares differ. Regional
  components use shades of their continental colour.
- Classic UI state saves now commit in order per bundle, reject stale requests after switching bundles instead of overwriting the newly loaded bundle's saved state, and preserve pending edits if loading a replacement bundle fails.
- Revoked the remote genome viewer grant immediately when an open response is
  lost, truncated, or fails to parse instead of leaving it active until backend
  expiry.
- Classic UI config saves now replay automatically if a bundle replacement fails after rejecting them with HTTP 412, and unexpected stale-generation 412 errors on prechecks, config loads, action requests, and streams now display the reload banner.
- The New UI Library now still lists everyone when one person's
  `genome-config.toml` in the shared My Genomes library can't be read: that
  person's files are listed from their folder with a warning, and deleting
  generated outputs stays blocked until the catalog is fixed
  ([#2264](https://github.com/WGSExtract/wgsextract-cli/issues/2264)).
- The remote sign-in page now uses the browser's language
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- **Settings → Remote access** refreshes the signed-in device list every 10
  seconds, so a device that signs in while Settings is open can be signed out
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- When a device sign-out can't be saved, **Settings → Remote access** keeps
  showing it with **Sign out all devices** to try again, even when no device
  is signed in any more
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The remote access password fields accept at most 256 characters, and a
  password the app refuses shows the length limit instead of a generic error
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The privacy guide explains why the desktop address must never sit behind a
  reverse proxy, and how to put HTTPS in front of the remote listener
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- Deleting generated outputs in the Library stays blocked while the My
  Genomes folder can't be opened, and a lab mark in a catalog deep inside an
  older genome folder now protects its file. A folder scan keeps the lab
  marks you set in the Library. Unlisting a file that another person's
  catalog calls generated keeps it protected and restorable if saving the
  Library fails partway, and a lab/generated change across several catalogs
  now names the files it did and didn't change when one save fails
  ([#2275](https://github.com/WGSExtract/wgsextract-cli/issues/2275)).
- Classic view no longer persists the My Genomes **Results Folder** scan path
  or its transient proposal selection/removal lists in `state.json`, preventing
  stale `Not found` errors after a previously scanned folder is renamed, moved
  or disconnected. Added a **Close** button to **Proposed Entries** to clear
  the scan folder and dismiss the proposals pane.
- When turning on remote access or changing its password fails and the
  previous settings can't be restored, **Settings → Remote access** now says
  the settings file changed only when it did, including when that happens
  just as remote access is being turned off, and otherwise says that
  config.toml still has remote access on
  ([#2334](https://github.com/WGSExtract/wgsextract-cli/issues/2334)).
- Reference data now offers Verify, Remove and Update for gnomAD only when
  the selected release is installed; with only v2.1.1 installed, choosing
  v4.1 offers Install
  ([#2247, gnomAD state per release](https://github.com/WGSExtract/wgsextract-cli/issues/2247)).
- Readable job and tool receipt links now resolve short job IDs against the
  union of listed and cached jobs so an 8-character prefix collision fails as
  ambiguous instead of opening a different job
  ([#2279](https://github.com/WGSExtract/wgsextract-cli/issues/2279)).
- Learn in the New UI no longer reloads the lesson or moves keyboard focus back
  to its heading when the library or job list refreshes, so a focused term
  keeps its definition open while jobs run
  ([#2381](https://github.com/WGSExtract/wgsextract-cli/issues/2381)).
- Re-check resource readiness before resending an uncertain job submission in
  Tools, DNA-test export, guided Convert, and alternate-output recovery,
  blocking replay with the normal readiness message and install/repair action
  while keeping the original job ID, settings, and job lookup available
  ([#2238](https://github.com/WGSExtract/wgsextract-cli/issues/2238)).
- The genome viewer now reads only the online-only files it named and you
  approved. Approving one file no longer lets reference discovery read, and on
  Windows download, other references' online-only files. When the viewer needs
  another online-only file, such as the chosen reference or its index, it asks
  for that file by name, and continues once you approve it
  ([#2368](https://github.com/WGSExtract/wgsextract-cli/issues/2368)).
- Confirming a job's online-only files now covers only the files the dialog
  listed. If the job's online-only files change before it starts, for example
  because another file became online-only, the app shows the dialog again
  with the new list and says what changed, instead of starting the job. The
  dialog also names the reference FASTA the job couldn't confirm, which
  continuing approves too
  ([#2375](https://github.com/WGSExtract/wgsextract-cli/issues/2375),
  [#2411](https://github.com/WGSExtract/wgsextract-cli/issues/2411)).
- In Tools, starting a job after recovering an uncertain dry run now runs a
  fresh readiness check and submits the real operation with your settings
  instead of repeating another dry run
  ([#2376](https://github.com/WGSExtract/wgsextract-cli/issues/2376)).
- Signing out one remote device after the remote sessions file failed to load
  no longer signs out every other device. A sessions file that can't be read or
  is damaged is no longer treated as empty: signing out one device and remote
  sign-in now fail with an error and leave the file unchanged, and the next
  request reads it again. Settings says when the file can't be read, and Sign
  out all devices, turning remote access on or off, and changing its password
  replace the file with an empty list, which signs out every device in it
  ([#2377](https://github.com/WGSExtract/wgsextract-cli/issues/2377)).
- When Sign out all devices can neither read the remote sessions file nor
  replace it, the devices in that file stay signed out once it can be read
  again. The app keeps the sign-out until the file is replaced, and, when it
  can write a small marker file beside the sessions file, keeps it across a
  restart too. Settings shows the sign-out as waiting to be saved, and
  selecting Sign out all devices again retries it
  ([#2398](https://github.com/WGSExtract/wgsextract-cli/issues/2398)).
- Genome viewer online-only approval retries now pass approved paths through a
  private temporary file (`--approved-online-only-file`) instead of inline
  command-line arguments, preventing retries with many long paths from hitting
  the Windows 32,767-character command-line limit
  ([#2404](https://github.com/WGSExtract/wgsextract-cli/issues/2404)).

### Security
- Restricted pages and endpoints that embed or serve the desktop API token to trusted local desktop requests, and limited signed-in remote sessions to browsing the Library and viewing or downloading results within allowed folders while refusing job submission, settings changes, and removals.
- Signing a device out, **Sign out all devices**, and signing out on the
  device itself now report success only once the sign-out is saved, so
  restarting the app can't sign that device back in after a failed save
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- If turning on remote access or changing its password fails and the previous
  settings can't be restored, remote access is turned off instead of staying
  on with the remote listener stopped. If even that can't be saved, or the
  settings file changed in the meantime, the remote listener stays stopped
  and remote devices can't sign in or use a session on any address the app
  listens on, including the main address of a `--host 0.0.0.0` launch,
  until you change remote access in Settings. Settings says that
  config.toml may still have remote access on with the password you just
  entered
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- The remote listener now updates at launch, after loading a bundle, and after
  moving the workspace in turn with **Settings → Remote access** changes, so
  it can't reopen just after you turn remote access off
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- Signed-in remote devices can no longer pass extra query parameters through
  the person photo route
  ([#2273](https://github.com/WGSExtract/wgsextract-cli/issues/2273)).
- A device you signed out can no longer sign back in when the app switches
  workspace or bundle away and back while it retries saving that sign-out
  ([#2334](https://github.com/WGSExtract/wgsextract-cli/issues/2334)).
- Expiring remote sessions are now written back only to the store file they
  were loaded from, so an expiry sweep or response check after switching
  workspace or bundle can no longer copy one workspace's remote sessions into
  another's store file
  ([#2342](https://github.com/WGSExtract/wgsextract-cli/issues/2342)).
- Signing out a remote device after switching workspace or bundle now revokes
  its session in the store file it signed in against, so switching back no
  longer makes the signed-out session work again. A sign-out whose write fails
  stays pending for that file until a retry saves it, and Sign out all,
  changing the password or turning remote access off now also revoke sessions
  in other store files this app session has opened
  ([#2358](https://github.com/WGSExtract/wgsextract-cli/issues/2358)).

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
