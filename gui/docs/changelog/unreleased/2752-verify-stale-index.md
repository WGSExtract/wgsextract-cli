## Added

- Files flagged with an older index (`Index is older than file`) now offer
  **Verify index** alongside **Rebuild index** both inline on file rows and in
  **Review fix**, testing the existing index in roughly a second and clearing
  the warning when valid, or surfacing the diagnostic error and highlighting
  **Rebuild index** when verification fails.
