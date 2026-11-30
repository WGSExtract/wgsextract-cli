## New

- `realign --dry-run` reports disk requirements by stage and filesystem,
  including remaining space for resumable work and atomic replacements.
  Add `--json` for the structured plan. Streaming and long-read chunking
  defaults are unchanged.
