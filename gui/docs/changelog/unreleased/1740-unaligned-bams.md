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
- **Variant Table** and its options move from **VCF Management** to a section
  of their own, last on **Extract: VCF**.

## Added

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
