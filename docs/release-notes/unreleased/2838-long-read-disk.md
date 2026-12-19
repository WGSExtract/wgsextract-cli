## Fixes

- Long-read alignment disk estimates allow more space for final BAM/CRAM output and level-1 BAM checkpoint groups. The calibration covers measured HG002 ONT windows remapped against full hs38; it is not a whole-genome space guarantee ([#2838, long-read intermediate disk sizing](https://github.com/WGSExtract/wgsextract-cli/issues/2838)).
