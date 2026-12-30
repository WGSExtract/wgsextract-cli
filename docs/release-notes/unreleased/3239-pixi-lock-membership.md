## Fixes

- Tool availability checks now notice changed package membership in version 7 Pixi lockfiles parsed by WGS Extract even when the file size and timestamps stay the same, including on Windows. Unchanged contents still reuse the parsed lockfile.
