## Fixed

- Setup works when started from another activated Pixi environment. If an older
  Setup saved the wrong environment, the app asks you to run Setup again instead
  of using it. Setup replaces the saved activation only after capturing the
  default successfully. When a saved activation is still present, Setup reports
  which environment it replaced. Source upgrades capture a fresh activation.
- Developer choices through the daemon's `--python` option or
  `WGSEXTRACT_APP_DIR`, developer checkouts, and separately managed Python
  environments remain unchanged.
