## Fixes

- Deleting a person's generated outputs from the library no longer deletes
  a file that was swapped in after the review. Each output is moved into a
  `.wgse-delete-quarantine` folder beside it and checked there first; only
  the reviewed file is deleted, and any other file is put back under its
  name without replacing a newer one. Files left there by an interrupted
  deletion are put back by the next deletion in that folder, unless another
  user owns or can change the quarantine folder. On a drive that can't
  restrict folder access, outputs are checked once more and deleted in place
  ([#2252, replaced file deleted unreviewed](https://github.com/WGSExtract/wgsextract-cli/issues/2252)).
