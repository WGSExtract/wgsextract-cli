## Changed

- The default reference genomes folder is now `genomes/` beside the
  reference library `reference/`, not inside it. A `reference/genomes` that
  already holds genomes is still used ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- `mygenomes remove --file`, `mygenomes set --lab/--generated` and
  `mygenomes add --only` take several values after one flag, and
  `mygenomes set` marks files as lab originals or generated
  ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).

## New

- My Genomes gives Y-only and mtDNA-only files, and mtDNA FASTAs, a build
  from their chrY or mitochondrion length ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
