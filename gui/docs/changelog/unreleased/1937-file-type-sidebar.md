## Changed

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
