## Fixes

- Restore standard output after a failed JSON flush, allow run logging in directories that cannot be listed, and close subprocess pipes after interrupted launches or malformed SV catalogue rows.
- Report malformed population-frequency rows with their line number and rebuild incomplete ROH frequency caches. Report comparisons no longer flag reordered findings or repeated equivalent PharmCAT alternatives as changed.
- Report sample facts and override disagreements separately for each command and workspace. Retry recording facts after temporary lock contention, and use the selected temporary directory for low-pass sex sampling.
- Serialize concurrent Somalier installations and yBrowse snapshot publication. Workflow previews leave existing journals and missing output directories untouched; interrupted steps discard partial work when a declared input is removed.
- Handle nonfinite SV coordinates and tied catalogue coordinates with missing lengths. Parse contig IDs independently of quoted descriptions and ignore empty embedded alignment signatures.
- Count malformed VCF body rows toward the existing reference-identification scan limit. Evidence beyond that limit is no longer used; files without enough evidence remain undetermined. Valid files within the limit are unchanged.
