# Output location rules

These rules apply to the CLI, Python API, server and both desktop views.

1. **Keep results beside the lab originals.** With no output folder chosen,
   put results in `WGSEv6/` inside the folder holding the primary input.
   Adding a file to the Library does not move its output folder. Do not
   overwrite lab originals. Required sidecar indexes may sit beside their
   input. If the input is already in `WGSEv6/` or the older `wgse/`, reuse it.
2. **Respect a chosen folder.** The folder chosen for a run wins over the
   Settings `output_directory`. Leave both blank unless the user chooses
   them. If a task needs an isolated run folder, create it inside the chosen
   location, not instead of it. Reruns keep the saved destination unless the user chooses another.
3. **Fall back visibly.** If the default lab location is not writable or is
   outside the server's allowed folders, use the workspace `output/` folder.
   Name the reason and the destination. Offer the existing Allow Folder flow
   when permission is missing; never grant access automatically. Do not
   silently redirect a folder the user explicitly chose.
4. **Make results findable.** Show saved output paths and a local **Open
   output folder** action. Link results to the original files in the Library
   even when the files are stored elsewhere.

Commands that do not process a primary lab file retain their documented
locations. Use the shared resolver; do not calculate a default in the app.
