## Changed

- On Apple silicon, `reads align` and `reads realign` now look for packaged builds of bwa, bwa-mem3 and minimap2 after checking `PATH`. Use `--native-aligners off` for one run or `native_aligners = "off"` in `config.toml` to use the upstream tools. The automatic choice between bwa and bwa-mem2 stays the same ([#3012, Mac aligners](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
