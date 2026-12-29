## Fixed

- Windows disk-usage totals now use the daemon's complete file identities, so distinct ReFS files with the same legacy index are counted separately. If the offline native query fails, the display keeps working with the previous bigint scan and logs a warning that hardlink totals may be inaccurate.
