## Changed

- Linux caller environments (`default`, `dev`, `mcp`, `pacbio`, and `parquet`) now lock `htslib` 1.25, `samtools` 1.25, and the `htslib` 1.25-linked `bcftools` 1.25 build, and Linux `pharmcat` locks `htslib` 1.25 and `bcftools` 1.25, matching macOS. Delly (which still requires `htslib` 1.24) is now isolated in its own `delly` Pixi environment on Linux too (`pixi install --locked -e delly` or `wgsextract tools install delly`) ([#2763, upgrade Linux environments to htslib 1.25](https://github.com/WGSExtract/wgsextract-cli/issues/2763)).
