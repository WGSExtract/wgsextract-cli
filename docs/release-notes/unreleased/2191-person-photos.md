## New

- Detect person avatar photos in the root of each My Genomes person folder (`person_photo.*`, person/folder name, or common avatar names) with magic-byte sniffing, 20 MiB cap, and SVG rejection, expose photo metadata in `GET /v1/library` and `wgsextract mygenomes show`, and add guarded read, upload, and remove photo endpoints ([#2191, person photos](https://github.com/WGSExtract/wgsextract-cli/issues/2191)).
