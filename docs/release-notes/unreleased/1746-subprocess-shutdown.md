## Fixes

- Ctrl-C now stops running tools and their child processes before the CLI exits
  with code 130. BCF reference detection also works through Pixi wrappers and
  with filenames that begin with a dash.
