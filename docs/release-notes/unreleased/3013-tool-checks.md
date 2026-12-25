## Fixes

- If a tool can't read a header, reference or index, WGS Extract now shows
  the file and the tool's error instead of saying the references don't match
  or the index needs rebuilding. `inspect` still shows the rest of the report
  when it can't count records ([#3013, failed file checks](https://github.com/WGSExtract/wgsextract-cli/issues/3013)).
