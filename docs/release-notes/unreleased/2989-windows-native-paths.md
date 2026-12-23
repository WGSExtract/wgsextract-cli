## Fixes

- On Windows, the CLI warns before an installed WGS Extract tool runs with a path it cannot open. The command may report wrong or missing information about that file. Use a short path with plain English letters. The CLI stops the tool if Windows would substitute a different existing file. For new outputs, use full paths: the CLI cannot check a new relative name. The current packages have not changed.
- Once the rebuilt Windows Tools packages ship and the CLI uses them, accented and non-Latin names will work without changing any setting on Windows 10 version 1903 or later. Paths of 260 characters or more also need an administrator to enable Windows long paths (`LongPathsEnabled`). Keep CRAM reference paths (#3005) and tool installation paths (#3004) short.
