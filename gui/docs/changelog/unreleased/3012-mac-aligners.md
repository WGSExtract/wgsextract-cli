## Changed

- On Apple silicon, alignment and realignment can use faster builds of bwa, bwa-mem3 and minimap2 from the app's command-line environment. A copy you put on `PATH` still takes priority ([#3012, Mac aligners](https://github.com/WGSExtract/wgsextract-cli/issues/3012)).
