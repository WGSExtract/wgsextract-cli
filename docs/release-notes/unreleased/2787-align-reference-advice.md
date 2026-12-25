## Fixes

- `reads align` tells you how to install a missing reference in the library you selected. A dry run asks you to choose a FASTA when the library holds more than one, just as an alignment does ([#2787](https://github.com/WGSExtract/wgsextract-cli/issues/2787)).
- A dry run still reports a reusable alignment after you add another genome to the library.
