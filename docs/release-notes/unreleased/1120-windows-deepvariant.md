## New

- `call small --caller deepvariant` runs DeepVariant's WGS model natively on
  the CPU of a Windows x64 computer when the optional `wgse-deepvariant`
  package is installed, without Docker or WSL. The package isn't released yet;
  [the Windows guide](../../windows.md#deepvariant-on-windows-x64) has the setup
  ([#1120, native Windows callers](https://github.com/WGSExtract/wgsextract-cli/issues/1120)).
- `tools model deepvariant` converts Google's downloaded DeepVariant 1.10.0 WGS
  model on your computer in seconds, offline, and checks every file against
  pinned SHA-256 digests.

## Fixes

- `call small --caller deepvariant` with the native `wgse-deepvariant` build no
  longer fails when it calls selected regions into an output folder whose path
  has a space.
- `call small --caller deepvariant` with the native `wgse-deepvariant` build
  (Mac, Linux or Windows) now refuses reads detected as PacBio HiFi or CLR when
  no option chooses a model. It called them with the short-read WGS model.
