## Added

- Persist the native Go daemon's library scan cache (`library-scan-cache.v1.json`, mode `0600`) inside the local state directory so unchanged BAM/CRAM/VCF headers, `wgse-fp1` fingerprints, and VCF checks are reused across restarts without writing into genome folders (#2738).
- Add `?stale_ok=1` stale-while-revalidate loading with `X-WGSE-Library-Stale: 1`, coalesced concurrent scans, and bounded parallel sibling directory walking for faster Library startup (#2738).

## Changed

- Paint the New UI Library and Person pages immediately from the daemon's cached snapshot and refresh in place in the background instead of blanking to a loading screen during initial reload or library refresh (#2738).
