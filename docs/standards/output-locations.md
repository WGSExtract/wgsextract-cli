# Output location rules

These rules apply to the CLI, Python API, server and both desktop views.

1. **Keep results beside the lab originals.** With no output folder chosen,
   put generated bioinformatic genome files (BAM/CRAM, FASTQ, VCF/gVCF,
   cFASTA, microarray RAW) in `WGSEv6/` inside the folder holding the primary
   input. Put user-readable reports and result cards (`*.card.html`, QC HTML
   reports such as VariantQC, FastQC, fastp, MultiQC, comparison reports, and
   personal reports) in `WGSEv6/reports/`, and machine-readable bookkeeping
   (`*.manifest.json`, `*.wgse_info.json`, lock guards) in `WGSEv6/manifests/`.
   Adding a file to the Library does not move its output folder. Do not
   overwrite lab originals. Required sidecar indexes may sit beside their
   input. If the input is already in `WGSEv6/` or the older `wgse/`, reuse it.
2. **Respect a chosen folder.** The folder chosen for a run wins over the
   Settings `output_directory`. Leave both blank unless the user chooses
   them. If a task needs an isolated run folder, create it inside the chosen
   location, not instead of it. Reruns keep the saved destination unless the
   user chooses another. A retry with an approved download uses the
   destination named in the review.
3. **Refuse clearly when the destination is unavailable.** If `WGSEv6/` beside
   the lab originals is not writable or is outside the server's allowed
   folders, refuse the run with a structured error or preflight diagnostic
   explaining why (for example, that the lab folder isn't in your allowed
   folders or isn't writable). Do not divert outputs into a workspace folder
   or grant folder access automatically. When permission is missing in the
   local desktop app, offer the existing **Allow this folder** consent flow
   or choosing an output folder in Settings or the run form. The server
   re-checks the admitted output destination before execution, refusing a
   destination that changed through a symlink.
4. **Make results findable.** Show saved output paths and a local **Open
   output folder** action. Link results to the original files in the Library
   even when the files are stored elsewhere.

Compressed primary inputs use the same rules, including FASTQ files ending in
`.gz`, `.bgz` or `.bgzf`.

Commands that do not process a primary lab file retain their documented
locations. Use the shared resolver; do not calculate a default in the app.
