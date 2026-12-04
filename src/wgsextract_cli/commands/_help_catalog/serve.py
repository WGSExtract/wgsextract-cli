"""Help entries for ``serve``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "serve": _h(
        "Address and token in state/server/server.json (state_directory); "
        "job logs in state/server/jobs. Jobs write their usual outputs and manifests.",
        "wgsextract serve --allow ~/wgs",
        "wgsextract serve --port 8765 --max-jobs 2",
        "wgsextract serve --mcp --allow ~/wgs",
        "wgsextract serve --openapi",
    ),
}
