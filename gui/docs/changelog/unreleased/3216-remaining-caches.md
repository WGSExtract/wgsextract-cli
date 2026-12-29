## Fixed

- Microarray marker lookups refresh when an installed ID table changes without a size or timestamp change. If the table cannot be read, the lookup reports that search is unavailable rather than that the marker was not found.
- Preflight checks refresh after the Python executable is replaced, even when its size and timestamp stay the same.
