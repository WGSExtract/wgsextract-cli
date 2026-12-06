## Changed

- Windows OneDrive and cloud Files On-Demand online-only placeholders are now
  listed with an `online_only` state instead of being hidden or read during
  default library scans, browsing, `mygenomes` classification/facts, readiness,
  sex screening, lineage verification, VCF-copy matching, and preflight checks.
  Safe extensions (`BAM`/`CRAM`/`VCF`/`FASTQ`) keep their kind without reading
  bytes, `.txt`/`.zip` files stay unknown until downloaded, and `mygenomes add`
  refuses online-only files with a prompt to make the file available on the
  device first ([#2223](https://github.com/WGSExtract/wgsextract-cli/issues/2223)).
