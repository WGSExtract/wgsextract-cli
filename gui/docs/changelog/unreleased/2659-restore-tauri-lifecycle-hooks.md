## Fixed

- Restored desktop installer lifecycle hooks in `wgsextractd` and the Next UI
  (`WGSEXTRACT_GUI_AUTO_RUN_SETUP`, `WGSEXTRACT_GUI_SETUP_EVENTS_LOG`,
  Windows scheduled-task admin elevation, and outdated-runtime detection on
  upgrades) so automated Windows installer lifecycle checks and upgrades run
  setup and uninstall cleanly.
- Packaged `wgsextractd` as a Tauri v2 `externalBin` sidecar instead of an
  unsigned bundle resource so macOS builds sign `wgsextractd` with the
  hardened runtime and a secure timestamp for Apple notarization.
