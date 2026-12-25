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
- On ReFS drives, person-photo cache tags, per-file Library cache versions and
  tokens for adding browsed files use the complete Windows file ID. This does
  not change the whole-Library version or deletion confirmations.
- When a drive does not provide a file ID needed to verify a photo or folder,
  the daemon reports the missing ID. Writes at the top of FAT32 and exFAT drives
  still work when Windows can verify the volume instead
  ([#2995, Windows file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
