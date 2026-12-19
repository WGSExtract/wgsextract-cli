## Changed

- `call phase --haplotag` now writes the haplotagged BAM or CRAM directly to a private staging folder beside the destination, with WhatsHap and LongPhase. This avoids copying the complete alignment from a separate temporary volume; the final filenames and indexes are unchanged. A CRAM header rewrite, when needed, also stays on the destination volume and can briefly need space for two copies of the new alignment. If WGS Extract is force-killed, a hidden staging folder can remain there ([#1125, intermediate disk usage](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
