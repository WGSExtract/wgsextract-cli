## Changed

- **Classic UI & Next UI parity (References & Tools)**:
  - Reference Data in both UIs now uses a per-row build selector for dbSNP
    (GRCh38, GRCh37, T2T), splits multi-build/release datasets when install
    states differ, and replaces installed rows' Install buttons with Remove
    (with Required shown for core Library Bootstrap).
  - Classic UI Reference Genomes, Reference Data, and Tools now show live
    inline row progress bars with Stop buttons without expanding the bottom
    terminal pane, grouped multi-tool Pixi environments on Tools, expandable
    provenance details, and toggleable optional columns.
  - Classic UI My Genomes now highlights the selected genome library entry with
    a tinted row, accent bar, `Selected` badge, and filled select button.
  - Updated Classic UI and desktop icons to match the Next UI logo.

## Fixed

- Restored the app release version display under `WGS Extract` in the sidebar
  header and browser title in `wgsextractd`.
