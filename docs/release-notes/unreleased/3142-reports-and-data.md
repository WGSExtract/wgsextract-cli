## Fixes

- Personal reports keep ClinVar calls from different phase sets separate.
  Gene lists keep all intervals when a symbol appears with different capitalization.
- `health callability` checks limitation coordinates and stops exon flanks at the
  end of the contig. `lookup gene` counts an exon as incomplete even when its
  coverage rounds to 100%.
- FTDNA Y-STR imports report extra copies even when the expected copies are
  missing. Assembly checks now use the chromosome Y length for Y-only alignments.
- `data get acmg-data` checks the byte range when resuming a gnomAD download
  and leaves malformed manifests untouched.
- If index publication fails on a drive without hard links, staged alignments
  restore the previous file and index. New CSI and TBI indexes respect the
  source file's read permissions.
- Issue reports redact working-copy folder names. Catalog download errors omit
  signed URL queries. Publishing cached downloads no longer changes permissions
  for files created at the same time
  ([#3142, report and data fixes](https://github.com/WGSExtract/wgsextract-cli/issues/3142)).
