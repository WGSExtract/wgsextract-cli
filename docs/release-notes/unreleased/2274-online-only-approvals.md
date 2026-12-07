## Fixes

- Allowing a job's online-only files now allows only the files the
  confirmation listed. Reference discovery during the job no longer reads, or
  on Windows downloads, other online-only files: the `.fai` index of an
  unrelated library FASTA while matching a BAM or CRAM's sequence dictionary
  (as in `vcf pharmcat`), or a candidate FASTA while sampling a VCF's
  reference bases to find its build
  ([#2274](https://github.com/WGSExtract/wgsextract-cli/issues/2274)).
- Preflight for `extract y-mt-extract` no longer downloads an online-only
  `.fai` of the `--ref` FASTA to compare it with the input
  ([#2274](https://github.com/WGSExtract/wgsextract-cli/issues/2274)).
- `vcf granite-qc` no longer reads the whole library FASTA it records as the
  result's reference to check its download checksum, so it doesn't download
  an online-only one. It no longer checks that checksum for a local FASTA
  either
  ([#2351](https://github.com/WGSExtract/wgsextract-cli/issues/2351)).
- `extract y-mt-extract --t2t` now lists an online-only T2T CHM13 v2.0 FASTA,
  index or aligner index in the online-only confirmation before the job
  starts, and preflight no longer reports an online-only T2T FASTA as
  impossible to index
  ([#2351](https://github.com/WGSExtract/wgsextract-cli/issues/2351)).
- `info chip` no longer uses an online-only FASTA, or one with an online-only
  index, to look up reference bases. It now skips a reference folder of more
  than 256 files with a warning instead of listing it all, even when every
  file in it is local, as in a large library with full aligner indexes
  ([#2351](https://github.com/WGSExtract/wgsextract-cli/issues/2351)).
- A desktop or server `reads align` or `reads realign` job whose target FASTA
  comes from a reference library folder now stops with a message, without
  downloading it to check its checksum, when that FASTA or one of its indexes
  is online-only; choose the FASTA as `ref` so the job can ask first. This
  includes long-read realignment with no `ref`. With `ref` set to a FASTA, the
  online-only confirmation now also lists its online-only aligner indexes and
  dense suffix-array files, and no longer lists a leftover partial download
  ([#2351](https://github.com/WGSExtract/wgsextract-cli/issues/2351)).
- A desktop or server job on an online-only BAM, CRAM or VCF now lists every
  online-only reference FASTA it may use in the online-only confirmation, and
  `vep run` on a VCF lists the online-only FASTA it passes to VEP. Other
  desktop or server jobs no longer download an online-only library FASTA they
  weren't allowed to read just to check its download checksum
  ([#2351](https://github.com/WGSExtract/wgsextract-cli/issues/2351)).
