## Fixed

- The library now names folders whose metadata cannot be read, without slowing
  lookups of healthy files. It checks denied entries again to detect restored
  access. Protected system folders at a drive's top level and irrelevant files
  such as Windows page files are skipped without a warning.
