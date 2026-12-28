## Fixed

- The library now names folders whose metadata cannot be read and retries them on
  the next scan instead of reusing an incomplete scan. Protected system folders
  at a drive's top level are skipped without a warning.
