## Fixes

- VCF index refreshes can replace an existing index with write-only or no file permissions, preserving those permissions on the refreshed index ([#2937, concurrent index replacement](https://github.com/WGSExtract/wgsextract-cli/issues/2937)).

- VCF index refreshes keep each published index open until cleanup has checked it, protecting another program's replacement index if the VCF changes during indexing. This protection is limited on FAT/exFAT drives, which can reuse file IDs even while a file is open ([#2937, concurrent index replacement](https://github.com/WGSExtract/wgsextract-cli/issues/2937)).
