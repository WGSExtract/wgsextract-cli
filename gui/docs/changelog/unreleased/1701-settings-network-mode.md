## Added

- Tables on **Reference Data**, **Reference Genomes** and **Tools** sort by
  any column: click a heading for ascending, again for descending. **Default
  Sort**, beside the filter, restores the original order.
- Setup's first step checks for an app update. The desktop app's startup
  check fills it in, and **Rerun Setup** checks again, so one click shows
  whether the app itself needs an update.

## Changed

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
  **Unalign to FASTQ** is now **To FASTQ** under **More BAM Tools**.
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

## Removed

- The **Privacy mode** checkbox and the **Network & Privacy** section.
  **Check for updates at launch** became **Allow check for updates** and keeps
  its saved choice; Privacy mode on reads as unchecked.
- The **Reference Genome**, **Input VCF**, **Mother VCF**, **Father VCF** and
  **Haplogrep JAR Path** settings. Choose inputs on each command's page;
  Haplogrep is part of the installed CLI.
