## Fixes

- On macOS, browsing the Library and migrating legacy Library entries at startup
  no longer trigger iCloud downloads. Startup migration keeps a person's files
  and edits together until all their files are available offline. Files that
  become online-only during browsing, assignment lookup, or VCF and dFASTA
  readiness checks stay visible as online-only. dFASTA files that become
  online-only during header reads are left unselected in My Genomes scans and
  refused on import
  ([#2491](https://github.com/WGSExtract/wgsextract-cli/issues/2491)).
