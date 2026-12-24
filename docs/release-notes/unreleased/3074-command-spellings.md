## Changed

- Downloads and removals now use one spelling in every command group: `get NAME`
  fetches, `remove NAME` removes and `list` lists
  ([#3074](https://github.com/WGSExtract/wgsextract-cli/issues/3074)). The old
  spellings are gone. Using one is a usage error that names the new command.
  Update scripts that use them:

  | Old | New |
  | --- | --- |
  | `tools install TOOL` | `tools get TOOL` |
  | `library facts` | `library facts show` |
  | `library examples` | `library examples list` |
  | `library examples --download ID` | `library examples get ID` |
  | `library examples --download` | `library examples get --starter` |
  | `library examples --download --all` or `--tag TAG` | `library examples get --all` or `--tag TAG` |
  | `library examples --test-genome` | `library examples list --test-genome` |
  | `library examples --test-genome --install` | `library examples get --test-genome` |
  | `library examples --test-genome --delete` | `library examples remove --test-genome` |
  | `ref index --dense-sa --list` | `ref list --dense-sa` |
  | `ref index --dense-sa --delete` | `ref remove --dense-sa` |
  | `library remove --delete-outputs` | `library remove --remove-outputs` |

- `library examples get` needs to be told what to download, so on its own it no
  longer fetches the starter set. A command group on its own, such as
  `wgsextract tools`, now lists its subcommands in the usage error.
- HTTP operations, MCP tools and `wgsextract_cli.api` follow the new names:
  `library/facts/show`, `library/examples/list`, `library/examples/get` and
  `library/examples/remove`; `api.tools.get`, `api.library.facts_show`,
  `examples_list`, `examples_get` and `examples_remove`. `ref/list` and
  `ref/remove` take `dense_sa`, and `library/remove` takes `remove_outputs`.
  Saved jobs and results are updated on disk on first use after the upgrade.
- If a later WGS Extract release has already updated your saved jobs and
  results, this one now stops with "This data was written by a newer WGS
  Extract" before it writes anything, instead of continuing.
  It also stops if the record that says which release last updated them
  (`command-migration.json`) is damaged or can't be read; the message says how
  to recover. This applies to every command, including `sign verify`.
