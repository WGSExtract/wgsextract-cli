## Changed

- `call phase --haplotag` now writes the haplotagged BAM or CRAM directly to a private staging folder beside the destination, with WhatsHap and LongPhase. This avoids copying the complete alignment from a separate temporary volume; the final filenames and indexes are unchanged. A CRAM header rewrite, when needed, also stays on the destination volume. An uncatchable interruption can leave a hidden staging folder there ([#1125, intermediate disk usage](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
