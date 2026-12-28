## Fixed

- Cancelled native saves no longer replace an existing destination after the input stream finishes.
- Locale choices with the same display name now have a stable order. Concurrent Classic tools-list requests with different timeouts no longer share the shorter deadline.
- Gene suggestions use the current workspace's fallback catalogue after switching workspaces. Classic server jobs release the workspace submission slot before following job events, allowing another operation to start.
