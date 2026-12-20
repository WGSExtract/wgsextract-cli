## New

- Added `wgsextract consensus hfasta` (`api.consensus.hfasta`) to build
  indexed single-contig haploid consensus FASTA files
  (`.hfna` / `.hfna.gz` + `.fai` / `.gzi`) for `chrM` (`--target mt`) and
  `chrY` (`--target y`) from BAM/CRAM alignments, gVCF/VCF/BCF, or `.dfna`
  inputs, preserving insertions and deletions without diploid IUPAC ambiguity
  overhead and warning when `chrY` is requested on a female sample
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
- The experimental server response contract adds `hFASTA` to
  `wgsextract.server.responses/1:BrowseEntry.kind`,
  `wgsextract.server.responses/1:Library.people[].files[].kind`,
  `wgsextract.server.responses/1:Library.unassigned[].kind`,
  `wgsextract.server.responses/1:Library.unlisted[].kind`,
  `wgsextract.server.responses/1:LibraryBrowse.entries[].kind`,
  `wgsextract.server.responses/1:LibraryFile.kind`, and
  `wgsextract.server.responses/1:LibraryPerson.files[].kind`
  ([#2779](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
- Extended `wgsextract inspect` and the library scanner to recognize `.hfna` /
  `.hfna.gz` / `.hfna.bgz` files as `hFASTA` and read haploid consensus
  metadata. Detailed inspection (`wgsextract inspect --detailed`) additionally
  reports contig(s), build, length, N-count / callability, and `.fai`/`.gzi`
  index readiness; the initial library scan does not compute sequence counts.
  Detailed inspection reports insertion contigs containing characters other
  than uppercase `ACGT` in `wgse-haploid-fasta/1` files. Plain and compressed
  inputs are checked without changing phased hFASTA or dFASTA encoding
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
- Added a [haploid consensus FASTA guide](../../haploid-consensus-fasta.md) with
  generation and inspection examples, reference-coordinate and insertion
  encoding, and compatibility notes
  ([#2779, hFASTA format for mtDNA and chrY](https://github.com/WGSExtract/wgsextract-cli/issues/2779)).
