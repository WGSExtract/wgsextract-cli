## Fixes

- `extract hirisplex-s` now preserves palindromic pigmentation SNPs
  (`rs1805009`, `rs16891982`, `rs6119471`, `rs1545397`) for recognised
  forward-strand commercial microarray exports (such as 23andMe, AncestryDNA,
  FamilyTreeDNA and MyHeritage) instead of blanking them to `NA` unless a
  synthetic `# strand: forward` header was added, while still marking them `NA`
  with an unknown-strand warning for unidentified or non-forward generic files
  ([#2651, HIrisPlex-S palindromic SNP strand handling](https://github.com/WGSExtract/wgsextract-cli/issues/2651)).
