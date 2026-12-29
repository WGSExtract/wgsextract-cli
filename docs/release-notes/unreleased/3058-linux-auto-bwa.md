## Changed

- If you installed bwa-mem3, automatic BWA alignment on Linux now uses wgse-bwa instead, which is slower than bwa-mem3 in the measured comparisons. Use `--aligner bwa` to keep the faster bwa-mem3 substitution when it is installed and fits in memory.
- Auto alignment on Linux x86-64 and ARM64 now uses wgse-bwa when BWA is selected and wgse-bwa is installed and usable, ahead of automatic BWA-MEM3 substitution. The default environment includes the published wgse-bwa package with long-path fixes. Explicit aligner choices, `--native-aligners off`, and resumed compact BWA-MEM3 work keep their existing behavior ([#3058, Linux BWA selection](https://github.com/WGSExtract/wgsextract-cli/issues/3058)).
