## Fixes

- Server jobs for `analyze comprehensive` ask before opening online-only annotation tracks, indexes, or download receipts. VCF annotation also lists possible tables when only the VCF records identify the build, accounts for paths containing `..`, and suggests setting `ann_vcf` when an annotation search folder cannot be listed ([#2584, annotation consent](https://github.com/WGSExtract/wgsextract-cli/issues/2584)).
