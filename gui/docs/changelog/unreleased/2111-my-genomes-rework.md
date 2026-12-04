## Changed

- My Genomes lists each entry's file types under its sample ID, with Select
  before the name. Entry Files and Proposed Entries have a checkbox on each
  row and buttons below the list: Remove, Mark Generated, Mark Lab and Close
  for files; Add Selected, Select All, Deselect All and Remove from Proposed
  for proposals ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- My Genomes shows builds as 37, 38, T1, T2 or T3 with the full name on
  hover, file kinds as BAM, CRAM, SAM or Report, and the entry details at the
  top of Entry Files. Add Results is now Add Library Entry ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The My Genomes Files tooltip explains that the keyword filter matches part
  of a name, a file extension, or a tag such as "missing" ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).

## Fixed

- Open App Data Folder, and other buttons that open a folder or file, now show
  the window on native Windows installs ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- Storage sizes no longer count the reference genomes folder in the reference
  library's size ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
