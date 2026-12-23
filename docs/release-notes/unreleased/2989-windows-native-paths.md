## Fixes

- On Windows, the CLI identifies paths that the installed WGS Extract tools cannot use and suggests a shorter path with plain ASCII names. The current packages have not changed.
- Once the rebuilt Windows Tools packages ship and the CLI uses them, accented and non-Latin names will work without changing any setting on Windows 10 version 1903 or later. Paths of 260 characters or more also need an administrator to enable Windows long paths (`LongPathsEnabled`). Keep CRAM reference paths (#3005) and tool installation paths (#3004) short.
