## Fixed

- Localization checks report invalid paths, manifests and catalogue syntax instead of silently skipping them. Hash refresh changes only explicitly selected locales and leaves malformed catalogues untouched.
- Release staging requires the requested macOS artifacts and a Windows setup executable. Cross-build prerequisite reports include missing rustup.
- Development precheck uses the launcher's application-data folder naming and reports cleanup failures without aborting the remaining checks.
