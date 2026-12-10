## New

- Diploid consensus FASTA (`.dfna`, `.dfna.gz`, `.dfna.bgz`) files are now
  recognized across MyGenomes, the CLI input classifier, and the local server
  library (`"dFASTA"` in
  `wgsextract.server.responses/1:BrowseEntry.kind`,
  `wgsextract.server.responses/1:Library.people[].files[].kind`,
  `wgsextract.server.responses/1:Library.unassigned[].kind`,
  `wgsextract.server.responses/1:Library.unlisted[].kind`,
  `wgsextract.server.responses/1:LibraryBrowse.entries[].kind`,
  `wgsextract.server.responses/1:LibraryFile.kind`, and
  `wgsextract.server.responses/1:LibraryPerson.files[].kind`), with
  `.fai`/`.gzi` index readiness checks, header provenance tags (`caller`,
  `uncalled`, `min_dp`, `min_gq`), and a shared indexed reader in
  `wgsextract_cli.core.raw.reader`
  ([#2324, dFASTA analysis and operations parity](https://github.com/WGSExtract/wgsextract-cli/issues/2324)).
