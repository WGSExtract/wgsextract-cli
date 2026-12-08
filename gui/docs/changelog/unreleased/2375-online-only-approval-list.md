## Fixed

- Confirming a job's online-only files now covers only the files the dialog
  listed. If the job's online-only files change before it starts, for example
  because another file became online-only, the app shows the dialog again
  with the new list and says what changed, instead of starting the job. The
  dialog also names the reference FASTA the job couldn't confirm, which
  continuing approves too
  ([#2375](https://github.com/WGSExtract/wgsextract-cli/issues/2375),
  [#2411](https://github.com/WGSExtract/wgsextract-cli/issues/2411)).
