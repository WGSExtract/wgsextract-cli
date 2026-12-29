## Fixed

- Settings changes, including those affecting tool lists, are detected even when file timestamps stay unchanged.
- The viewer detects more same-size file changes on Windows, including on ReFS drives.
  Without an active Windows change journal, checks cover the first and last 64 KiB
  of large files; interior-only edits with unchanged timestamps can still be missed.
