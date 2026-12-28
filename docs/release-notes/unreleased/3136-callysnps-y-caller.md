## New

- Native Python `callYsnps` Y-DNA haplogroup caller (`wgsextract lineage y --engine callysnps`), ported from `tedkandell/callYsnps` (GPL-3.0). Recommended for ancient DNA (aDNA) and low-pass (<5x) WGS, with C>T/G>A deamination heuristics, YFull TMRCA gap penalties, terminal-split tolerance, and optional `--sample-age` and `--tmrca-file` flags. Works across all supported Y trees (`yfull`, `theytree`, `ftdna`, `isogg`, and custom trees), with TMRCA gap penalties and `--sample-age` active on `yfull` or when `--tmrca-file` is supplied (#3136).
