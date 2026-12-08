## Fixes

- On macOS, deleting a person's generated outputs now removes the ACL entries
  that the `.wgse-delete-quarantine` folder and its per-deletion folders
  inherit from the output folder, so other users can't change files there
  even when the folder's mode is owner-only. A quarantine folder left from
  an earlier deletion that an ACL entry lets another user change is refused,
  and nothing is put back from it
  ([#2374, quarantine checks macOS ACLs](https://github.com/WGSExtract/wgsextract-cli/issues/2374)).
