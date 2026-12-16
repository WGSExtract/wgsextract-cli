## Changed

- Single-file and batch **Unlist** dialogs in the New UI now explain why WGS
  Extract hides files instead of deleting them from disk (as a safety
  precaution so irreplaceable genome and sequencing files are never deleted by
  mistake), instruct users how to delete files manually in their file manager,
  and provide a **Show in folder** shortcut inside the single-file unlist
  dialog on the local desktop.
- Promoted the development build bar into the browser Top Layer (`popover="manual"`)
  so it stays visible and interactive above open modal `<dialog>` overlays, and
  adjusted modal `<dialog>` vertical bounds to reserve space above the bar.
- Embedded calculation and inline job progress bars on person pages now stretch
  fluidly to match their parent container width instead of stopping at a narrow
  static width.

## Fixed

- Prevented Safari from vertically squashing and clipping person group cards,
  format tags, and file facts inside the **Choose a person and file** dialog
  when scrolling multiple people.
