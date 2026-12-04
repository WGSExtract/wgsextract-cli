## Changed

- My Genomes lists each entry's file types under its sample ID, with Select
  before the name. Entry files and proposed entries have a checkbox on each
  row and buttons below the list: Remove, Mark Generated, Mark Lab and Close
  for files; Add Selected and Remove from Proposed for proposals ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- My Genomes shows builds as 37, 38, T1, T2 or T3 with the full name on
  hover, and file kinds as BAM, CRAM, SAM or Report. Entry Files is now
  Library Entry Content, starting with the entry's details (Update saves
  them) and Add a File. Add Results is now Add Library Entry ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The My Genomes Files tooltip explains that the keyword filter matches part
  of a name, a file extension, or a tag such as "missing" ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The DNA-test files page is now Generate Microarray files
  ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- The Jobs list has a checkbox on each job, one in its header to check them
  all, and a Delete button below that takes the checked jobs off the list
  (their output files are kept). The Actions column shows only while a job
  can be stopped ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).

## Fixed

- Open App Data Folder, and other buttons that open a folder or file, now show
  the window on native Windows installs ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
- Storage sizes no longer count the reference genomes folder in the reference
  library's size ([#2111](https://github.com/WGSExtract/wgsextract-cli/pull/2111)).
