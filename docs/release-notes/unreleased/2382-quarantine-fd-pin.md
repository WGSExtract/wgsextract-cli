## Fixes

- Deleting a person's generated outputs now holds each reviewed file open on
  Linux and macOS until it is deleted. On local filesystems, a file deleted
  and recreated with the same size and modification time during the
  deletion, as `rsync -t` can do, can no longer take over the reviewed
  file's inode and be deleted in its place; it is kept and the deletion
  reports that the file changed. An output that can't be opened for this
  check is no longer deleted: the deletion fails and asks you to delete it
  yourself. Putting back files left by an interrupted deletion can now be
  run again safely: a file already back under its name is no longer kept a
  second time in the `.wgse-delete-quarantine` folder, where it could have
  come back after you deleted it
  ([#2382, quarantine inode pin and repeatable restore](https://github.com/WGSExtract/wgsextract-cli/issues/2382)).
