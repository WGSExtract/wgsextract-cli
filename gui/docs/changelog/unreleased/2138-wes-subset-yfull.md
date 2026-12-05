## Added

- A new **yFull** task makes the Y chromosome and mtDNA BAM on T2T CHM13 that yFull asks for, from any BAM or CRAM.
- BAM / CRAM: Analyze & Report's Breadth of Coverage has a **Detailed WES Coverage** button: the depth over each exome region, as in WGS Extract v4.
- Subset BAM/CRAM has a **WES Regions** checkbox: BAM Subset then keeps the reads in the exome regions, or a fraction of them.

## Changed

- Subset BAM/CRAM's **Unmapped** button sits beside MT only and Y only, in Basic mode too, and always writes FASTQ files with the unmapped BAM.

## Removed

- Subset BAM/CRAM's **Autosomes and X** button, offered by mistake. `wgsextract extract region --target autox` still works.
