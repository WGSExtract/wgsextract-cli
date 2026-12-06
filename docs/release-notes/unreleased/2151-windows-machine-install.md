## New

- `install_windows.bat --scope machine`, run as an administrator, installs
  the CLI for every user of a Windows computer: the CLI and its own Pixi in
  `%ProgramFiles%\WGSExtract`, its tools and a shared reference library in
  `%ProgramData%\WGSExtract`, with `wgsextract` on every user's PATH. Each
  user keeps their own settings and run records; the default per-user install
  is unchanged. `uninstall_windows.bat --scope machine` removes it again,
  keeping the shared reference library unless asked ([#2151, machine-wide Windows install](https://github.com/WGSExtract/wgsextract-cli/pull/2151)).
