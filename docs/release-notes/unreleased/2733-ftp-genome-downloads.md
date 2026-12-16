## New

- Catalog reference genomes hosted over passive FTP (such as JHU's T2T PR1
  `THG1243v3` assembly) can now be downloaded with `ref library --install` and
  `ref download`, with binary transfer mode, resumable `.partial` transfers via
  `REST`, live transfer-rate progress, cancellation, and offline transfer-size
  disclosure ([#2733, passive FTP reference genome downloads](https://github.com/WGSExtract/wgsextract-cli/issues/2733)).
