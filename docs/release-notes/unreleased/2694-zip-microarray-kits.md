## Changed

- `microarray` zips each vendor file, as WGS Extract v4 did:
  `sample_23andMe_V5.zip` holds `sample_23andMe_V5.txt`, and the plain copy is
  no longer kept. `sample_CombinedKit.txt` stays plain text. My Genomes lists
  the zipped files, and `scripts/benchmark_microarray_chip.py` reads them
  ([#2694, zip microarray vendor kits](https://github.com/WGSExtract/wgsextract-cli/pull/2694)).
