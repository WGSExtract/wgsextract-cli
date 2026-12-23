## Fixed

- On ReFS drives, including Dev Drives, saved reports, variant tables and
  coverage results open again instead of saying that the file changed, and
  the library shows sex checks that already finished. Results saved by earlier
  versions work too
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- A saved report, table or other result file that was replaced after its job
  finished is no longer shown as that job's result when the replacement has the
  same length and date
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- On ReFS drives, deleting generated files checks the complete file ID, so an
  original lab file or a file that replaced the one you confirmed is never
  taken for it
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
- Deleting generated files stops before it deletes anything if the library list
  or the person's genome settings changed and can't be updated afterwards
  ([#2995, ReFS file identities](https://github.com/WGSExtract/wgsextract-cli/issues/2995)).
