## Fixed

- Genome viewer online-only approval retries now pass approved paths through a
  private temporary file (`--approved-online-only-file`) instead of inline
  command-line arguments, preventing retries with many long paths from hitting
  the Windows 32,767-character command-line limit
  ([#2404](https://github.com/WGSExtract/wgsextract-cli/issues/2404)).
