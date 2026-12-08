## Fixes

- The local HTTP server now closes person photo file handles before generating
  thumbnails or completing photo responses, preventing Windows "file in use"
  errors when deleting or renaming a person's folder right after viewing their
  photo ([#2405, Windows photo handle lock](https://github.com/WGSExtract/wgsextract-cli/issues/2405)).
