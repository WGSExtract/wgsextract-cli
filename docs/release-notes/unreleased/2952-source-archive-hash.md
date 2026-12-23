## Fixes

- Source archive verification in the Windows installer no longer depends on the
  PowerShell hash module being available. The same SHA-256 digest is checked,
  including when Windows PowerShell inherits PowerShell 7's module path.
