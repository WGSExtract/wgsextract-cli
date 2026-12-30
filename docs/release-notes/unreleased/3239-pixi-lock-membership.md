## Fixes

- Tool availability checks now notice changed Pixi lockfile contents even when the file size and timestamps stay the same, including on Windows. Unchanged contents still reuse the parsed lockfile.
