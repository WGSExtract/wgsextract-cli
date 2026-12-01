## New

- `microarray liftover` lifts a consumer microarray RAW file (23andMe,
  AncestryDNA, FTDNA, MyHeritage, ...) to Build 37, Build 38 or T2T CHM13 v2.0,
  keeping the vendor's layout. Markers that don't map once to the same
  chromosome are dropped and counted, calls in inverted regions are
  complemented, and `--targets` lists the builds the installed liftOver chains
  reach. Missing chains download only with `--download`.
