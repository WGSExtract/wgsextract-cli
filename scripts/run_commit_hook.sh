#!/bin/sh
# Keep pre-commit's marker so its install/uninstall recognises this hook.
# ID: 138fd403232d2ddd5efb44317e38bf03
set -eu

if ! command -v pixi >/dev/null 2>&1; then
    bin="${HOME:-${USERPROFILE:-}}/.pixi/bin"
    if [ ! -x "$bin/pixi" ] && [ ! -x "$bin/pixi.exe" ]; then
        printf '%s\n' 'Commit checks need Pixi. Install it or put pixi on PATH.' >&2
        exit 1
    fi
    PATH="$bin:$PATH"
    export PATH
fi

# Git starts these hooks at the root of the worktree being committed.
hook_dir="$(CDPATH='' cd "$(dirname "$0")" && pwd)"
if [ ! -d .pixi/envs/dev/conda-meta ]; then
    printf '%s\n' 'Commit checks need the dev environment in this worktree. Run: pixi install --locked -e dev' >&2
    exit 1
fi
exec pixi run --manifest-path pixi.toml --locked --no-install -e dev \
    pre-commit hook-impl --config=.pre-commit-config.yaml --hook-type="${0##*/}" \
    --hook-dir "$hook_dir" -- "$@"
