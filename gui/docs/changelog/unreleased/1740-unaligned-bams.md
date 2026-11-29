## Changed

- **To Unaligned BAM** and **To FASTQ** are available in Basic mode, under the
  section renamed **Realign/Unalign BAM/CRAM**. **More BAM Tools** is now
  **Merge BAM/CRAMs**.
- An unaligned BAM (uBAM) is recognised when it is loaded: **Sort** and
  **Index** stay disabled for it in both modes, with a tooltip saying why, and
  never turn into **Unsort** or **Unindex**; **To Unaligned BAM** is hidden.
  The **Basic Info** and **Detailed Info** cards label it an unaligned BAM.
- **Unsort** writes a copy sorted by read name, each read beside its mate,
  instead of only marking the header unsorted.
