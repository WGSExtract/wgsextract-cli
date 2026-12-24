## Fixed

- On ReFS drives, including Dev Drives, saved reports, variant tables and
  coverage results open again instead of saying that the file changed, and
  the library shows sex checks that already finished. Results saved by earlier
  versions work too
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- Saved result readers now check the recorded fingerprint when one is available,
  even if a replacement file has the same length and date
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, Library folder scans and disk usage checks
  distinguish files that share the same older Windows file index
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, person photos and Library file versions use the complete
  Windows file ID, so different files with the same older index no longer share
  a cache version ([#2995](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
