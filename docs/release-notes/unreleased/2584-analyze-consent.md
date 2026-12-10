## Fixes

- Server jobs for `analyze comprehensive` ask before opening online-only annotation tracks or their indexes. VCF annotation also lists possible tables when only the VCF records identify the build, accounts for paths containing `..`, and asks for review when a reference folder is too large to inspect ([#2584, annotation consent](https://github.com/WGSExtract/wgsextract-cli/issues/2584)).
