## Fixed

- Setup preserves existing relative reference-library paths written with TOML literal strings.
- The alignment viewer no longer treats an unavailable reference slice as gap-free.
- On Windows, command wrappers preserve explicit exit codes and forward empty input arguments to CLI validation.
- Windows setup retries partial archive responses instead of attempting to extract them. Uninstall retries owned Start Menu cleanup when the MSYS2 directory has already been removed.
