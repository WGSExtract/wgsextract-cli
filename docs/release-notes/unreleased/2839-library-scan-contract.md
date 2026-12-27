## Changed

- The server's folder scan and import responses now have closed schemas:
  `LibraryScanFile`, `LibraryScanProposal`, `LibraryScanLimited`,
  `LibraryScanResult`, `LibraryQuickScan`, `LibraryScanProgress` and
  `LibraryImportItem`. The responses themselves are unchanged. An incomplete
  reply from the scan helper now fails the scan instead of leaving files out
  ([#2839, generated Go response models](https://github.com/WGSExtract/wgsextract-cli/issues/2839)).
