# Data sources

A control, config setting or section can fill itself from a `dataSource`: a bundle script the app runs when it shows the page. The script prints a JSON payload: `options` for a dropdown, `items` or `rows` for a library list, `values` for a section, and `rowActions`/`actions` to replace the declared ones.

```jsonc
"dataSource": {
  "path": "scripts/list-genomes.sh",          // a bundle script, resolved per platform as for actions
  "arguments": ["--list"],
  "optionalArguments": [["--ref", "{{ref_path}}"]], // optional; a group is left out when a placeholder in it is empty
  "environment": { "LIBRARY": "{{ref_path}}" }, // optional
  "workingDirectory": "data",                   // optional, in the bundle; the bundle root by default
  "timeoutSeconds": 120                         // optional; 15 by default (60 on Windows)
}
```

It must exit 0 within 15 seconds (60 on Windows, where starting a bundle script through PowerShell takes longer), or the `timeoutSeconds` it declares. It runs with `WGSEXTRACT_GUI_DATA_SOURCE=1`, and each field and config value as `WGSEXTRACT_GUI_FIELD_<ID>` and `WGSEXTRACT_GUI_CONFIG_<ID>`.

## Transforms

When the command prints JSON of its own, such as a CLI's `--json` output, `transform` selects a built-in Go transform that maps it to the payload instead of a wrapper script:

```jsonc
"dataSource": {
  "path": "scripts/run-tool.sh",
  "arguments": ["--json", "list"],
  "transform": { "module": "transforms/reference-genomes.mjs", "export": "options" }
}
```

- **`module`** and **`export`** identify a registered Go implementation in `daemon/internal/classic/registry.go`. The module name retains the `.mjs` spelling, but the app does not load that file or start a Node process. Only the pairs listed by `BuiltinTransforms()` are supported; arbitrary JavaScript transforms are not executed.
- The command must print valid JSON. An unsupported module/export pair or a transform error fails the data source with that message, as a failing script does.
- Editing an example `.mjs` file does not change the app's behavior. A runtime transform change belongs in Go and requires rebuilding the daemon.
- Bundle test plans' `dataSource` steps run the same Go transforms, and their output checks (`requiredOutput`, `forbiddenOutput`) see the payload returned as indented JSON rather than the command's output.

WGSExtract's reference genome dropdowns and Reference Genomes table run `wgsextract --json ref list` through the Go implementation registered as `transforms/reference-genomes.mjs`.

The Node modules under `gui/examples/WGSExtract/transforms/` are example and test code, not the app's transform runtime. Their disk-usage helper uses bigint 64-bit inodes; the shipped Go walker uses full native identities, including 128-bit ReFS IDs. See [disk-usage identities](disk-usage.md).
