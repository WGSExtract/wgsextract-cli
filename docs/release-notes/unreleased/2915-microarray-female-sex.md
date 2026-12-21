## Fixes

- The quick check for sample sex and the VCF export’s `inferred_sex` can now
  report Female (XX) for a microarray file even when a few Y probes have calls.
  Previously, one Y call could prevent that result. The quick check,
  `microarray identify` and `microarray compare` now use the same rules
  ([#2915, sex detection in microarray files](https://github.com/WGSExtract/wgsextract-cli/issues/2915)).
  They leave sex undetermined if fewer than 50 X markers outside the
  pseudoautosomal regions have calls, if 5% to under 10% of those calls are
  heterozygous, or if X and Y evidence conflicts. With at least 10 Y probes,
  a Y call rate of 15% to under 35% is also inconclusive. With fewer probes
  or no Y rows, X alone can support Female (XX) if at least 10% of the
  X calls are heterozygous and at least half are diploid; this is new for the
  quick check. `identify` and `compare` no longer report Male (XY) from X
  alone. For files without Y rows, such as FamilyTreeDNA Family Finder
  V2–V4 autosomal files (Y data ships separately), homozygous X now gives
  no sex result (`None`) instead of Male (XY). Male (XY) requires at least
  10 Y calls. The quick check still needs the genome build in the file header.
  Previously saved sample-sex detections are recomputed with these rules,
  even when the input file has not changed; declared sex overrides are kept.
