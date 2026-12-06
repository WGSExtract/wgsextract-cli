## Added

- Added an off-by-default **Allow confirmed removals** opt-in in Next Settings
  (saved as `server.allow_removals` in `config.toml`, local desktop only) that
  launches the bundled loopback job server with `--allow-destructive` after
  restarting WGS Extract so confirmed removal of alignment and VCF indexes,
  sample overrides, installed reference genomes, reference data, VEP caches,
  and the test genome can run, and added an explicit confirmation dialog in the
  Next Tools form before running destructive operations ([#2195](https://github.com/WGSExtract/wgsextract-cli/issues/2195)).
