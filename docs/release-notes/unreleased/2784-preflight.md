## Changed

- `wgsextractd` now starts a Python worker in the background to check job
  requirements. Idle workers stay available for reuse for up to ten minutes
  instead of one. Use `--prewarm-python=false` to skip starting a worker
  at launch ([#2784, job checks](https://github.com/WGSExtract/wgsextract-cli/issues/2784)).
