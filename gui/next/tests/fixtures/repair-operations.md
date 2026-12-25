# Repair operation descriptions

`repair-operations.json` contains the real HTTP descriptions from
`wgsextract_cli.server.operations`, including both VCF input fields. The browser
and unit regressions use the same descriptions as the server, not simplified
forms that hide source-selection errors.

Regenerate from the repository root with the locked CLI environment:

```sh
pixi run -e dev python - <<'PY'
import json
from pathlib import Path
from wgsextract_cli.server.operations import operations

ops = operations()
selected = ["reads/index", "reads/sort", "vcf/index", "vcf/compress", "vcf/sort", "ref/index"]
Path("gui/next/tests/fixtures/repair-operations.json").write_text(
    json.dumps({op: ops[op].describe_http(False) for op in selected}, indent=2) + "\n"
)
PY
npm --prefix gui/next run format
```
