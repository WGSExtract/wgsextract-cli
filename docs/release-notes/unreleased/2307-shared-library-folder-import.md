## New

- `mygenomes scan` and `mygenomes add` now accept `--layout` (`auto`,
  `single-tester`, `subfolders-per-tester`, `multi-tester`) and `--origin-mode`
  (`auto`, `top-lab-subfolders-generated`, `mixed`) to qualify how folders map
  to testers and distinguish immutable lab originals from generated outputs
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Added local server endpoints (`POST /v1/library/scan`, `POST /v1/library/import`,
  `POST /v1/library/files/{id}/origin`, and `POST /v1/library/files/{id}/person`)
  backed by the shared My Genomes catalog (`genome-config.toml`)
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).

## Changed

- The local server library (`/v1/library`) and `mygenomes` now share
  `<mygenomes_library>/*/genome-config.toml` so switching between New UI and
  Classic retains entries and edits
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Library readiness now validates immutable original lab files (flagging
  uncompressed FASTQs, non-BGZF VCFs, unsorted aligned BAM/CRAMs, and indexes
  older than the indexed file, while allowing unaligned uBAMs and adjacent
  index creation/refresh), skips fix errors on generated files, and reports
  missing reference genomes only as non-blocking warnings
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
- Updated ancestry documentation to use "Ancestral Roots" / mixture terminology
  in place of "Proportions"
  ([#2307](https://github.com/WGSExtract/wgsextract-cli/pull/2307)).
