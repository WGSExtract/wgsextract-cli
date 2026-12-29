## Changed

- Pinned reference and tool downloads now reuse a verified SHA-256 within a run when the file's identity and write checks still match. This avoids repeated full reads, including on local exFAT drives on macOS 26 and later. Network drives and other filesystems without reliable change detection still receive a full checksum check. Resumed downloads checked through an open staging file still receive a full check before publication.
