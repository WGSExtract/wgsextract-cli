## Fixed

- Classic view no longer persists the My Genomes **Results Folder** scan path
  or its transient proposal selection/removal lists in `state.json`, preventing
  stale `Not found` errors after a previously scanned folder is renamed, moved
  or disconnected. Added a **Close** button to **Proposed Entries** to clear
  the scan folder and dismiss the proposals pane.
