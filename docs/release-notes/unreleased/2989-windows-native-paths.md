## Fixes

- Windows native-tool builds now declare UTF-8 filenames and long-path support, and check file operations and record parity on accented, non-Latin and long paths. Until rebuilt packages are installed, the CLI identifies unsupported paths before launching known legacy native tools and suggests a short, plain path.
- These recipe changes do not replace the currently locked packages. A new Windows Tools release and lock update are still required. Remaining limits: CRAM reference FASTA paths over 300 characters can still fail in HTSlib's index-name handling (#3005), and very long tool installation paths need a separate launcher fix (#3004).
