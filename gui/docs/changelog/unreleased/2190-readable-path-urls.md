## Changed

- Replaced hash-based New UI URLs (`#…`) with History API path routes under
  `/next/` (such as `/next/people/<slug>`, `/next/ancestry/<slug>`,
  `/next/jobs/<short-id>`, `/next/tools/<tool>`, and `/next/references/genomes`)
  using readable display-name slugs with a stable short ID suffix so bookmarks
  survive renames and deep links reload cleanly across the desktop server,
  Tauri shell, phone access, and dev server.

## Added

- Added a **Use names in links** privacy switch (on by default) in
  **Settings → Display** to omit person and file names from local page URLs
  when sharing screens or links.
