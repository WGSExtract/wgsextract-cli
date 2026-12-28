## Fixed

- Keep actions visible after inline checkbox groups and in expanded section headers, and ignore malformed library facts instead of stopping page rendering.
- Report library browsing and file-selection setup errors instead of returning an empty success.
- Recognize dot-delimited FASTQ pairs and preserve complete UTF-8 characters in new genome folder names.
- Allow ordinary files whose names start with two dots inside an allowed folder, while retaining folder and symbolic-link checks.
- Keep access-only inventories separate from discovery caches, discard oversized optional cache headers, and distinguish non-Btrfs disks mounted beneath Btrfs volumes. Existing inventory caches are rebuilt once.
- Return committed ownership-transfer receipts when cancellation occurs during the final inventory scan, and reject catalog sizes outside the signed 64-bit range.
