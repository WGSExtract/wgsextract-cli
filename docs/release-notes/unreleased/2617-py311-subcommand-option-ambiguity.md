## Fixes

- Subcommand options whose names are prefixes of multiple global options
  (`library examples --download --all`, `help --all`, `serve --allow`) now parse
  the same on Python 3.10 and 3.11 as on Python 3.12+ instead of failing as
  ambiguous against `--allow-large-download` and `--allow-online-only`
  ([#2617, Classic example-download '--all' parser tests fail on Python 3.11](https://github.com/WGSExtract/wgsextract-cli/issues/2617)).
