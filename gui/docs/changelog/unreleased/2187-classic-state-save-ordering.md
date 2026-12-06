## Fixed

- Classic UI state saves now commit in order per bundle, reject stale requests after switching bundles instead of overwriting the newly loaded bundle's saved state, and preserve pending edits if loading a replacement bundle fails.
