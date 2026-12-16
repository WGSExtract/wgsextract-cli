## Changed

- Compacted the Person page Lineage and Ancestral Roots cards: shortened external
  tree link chips to **YFull**, **HRAS**, and **FTDNA** so all three fit on one
  row on desktop while preserving full destination disclosures, and tucked the
  source-file, lineage evidence, and ethnicity disclaimer footnotes inside
  collapsible **Details** disclosures.
- On female samples, emphasized the Maternal line (mtDNA) first in the Person
  Lineage card and collapsed the Paternal line into a quiet muted note with
  screening details tucked inside a **Details** disclosure, and moved the
  **Y-DNA unavailable** row in the Person tasks sidebar under a collapsed
  **More tasks** disclosure.
- Tidied the Person page **Sample sex** row so provenance is shown in a
  hover/focus/tap tooltip instead of inline parenthetical text, and renamed the
  re-check action to **Redetermine sample sex** once sample sex is already known.
- Renamed the **Microarray files** task label to **Make microarray files** so it
  reads clearly as an action.
- Moved the male sex-chromosome coverage depth note out of the front-line
  Coverage card into the **chrX** / **chrY** bar chart tooltips and the
  expandable **Chromosome coverage** table.

## Added

- Added a **Reads mapped** glossary entry and wired its hover/tap definition
  tooltip onto the **Reads mapped** fact in coverage summaries.
- Added a **Why female samples can still show reads on the Y chromosome** Learn
  explainer (`#female-y-coverage`) and linked it from female `chrY` coverage bar
  tooltips and the expandable **Chromosome coverage** table when non-zero Y
  depth is present.
- Added a custom staggered-reads FASTQ icon (`fastq.svg`) for FASTQ rows in the
  New UI.
