## Added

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

## For bundle authors

- A page can use `"sidebarPlacement": "top"` to be listed first.
- An action can set fields instead of running a command (`setFields`, with
  an optional `openPage`), and a `hidden` control keeps such a value without
  showing it.
- A manifest `selection` shows a field's value above **Basic / Advanced**,
  with a button that clears it.
