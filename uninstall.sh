#!/bin/sh
# shellcheck disable=SC1007
# SC1007: `CDPATH= cd "$dir"` intentionally clears CDPATH for one command.
set -eu

log() {
    printf '%s\n' "$*"
}

fail() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

absolute_path() {
    case "$1" in
        "~"|"~"/*)
            printf '%s%s\n' "$HOME" "${1#\~}"
            ;;
        /*)
            printf '%s\n' "$1"
            ;;
        *)
            printf '%s/%s\n' "$(pwd -P)" "$1"
            ;;
    esac
}

script_dir() {
    script_path="${0:-}"
    script_name="$(basename "$script_path")"

    case "$script_name" in
        sh|bash|dash|zsh|ksh|-*)
            pwd -P
            return
            ;;
    esac

    if [ -n "$script_path" ] && [ -f "$script_path" ]; then
        dir_name="$(dirname "$script_path")"
        (CDPATH= cd "$dir_name" && pwd -P) || pwd -P
        return
    fi

    pwd -P
}

default_install_dir() {
    dir="$(script_dir)"
    base="$(basename "$dir")"
    parent="$(dirname "$dir")"

    if [ "$base" = "app" ] && [ -f "$dir/pixi.toml" ]; then
        printf '%s\n' "$parent"
        return
    fi

    if [ -d "$dir/app" ] && [ -f "$dir/app/pixi.toml" ]; then
        printf '%s\n' "$dir"
        return
    fi

    printf '%s/wgsextract-cli\n' "$dir"
}

usage() {
    cat <<'EOF'
WGS Extract CLI uninstaller for macOS and Linux installs created by install.sh.

Usage:
  uninstall.sh [options]

Options:
  --yes, -y                 Do not prompt for confirmation.
  --install-dir PATH        Install directory to remove.
  --bin-dir PATH            Directory containing the wgsextract launcher.
  --pixi-cache-dir PATH     Pixi cache directory used by the install.
  --pixi-env-dir PATH       Pixi environment directory used by the install.
  --keep-pixi-cache         Leave the Pixi cache directory in place.
  --keep-pixi-envs          Leave the Pixi environment directory in place.
  --remove-pixi             Also remove installer-owned Pixi from ~/.pixi.
  --keep-pixi               Do not ask about removing Pixi.
  --remove-config           Also remove WGS Extract config.toml.
  --dry-run                 Print resolved paths and exit without changing anything.
  --help, -h                Show this help.

The uninstaller removes the WGS Extract install tree and launchers. Outside the
install, it removes only this install's environments from a Pixi envs folder,
a Pixi cache folder only if the installer created it, and cached models and
annotation data in ~/.cache/wgsextract that no other install uses. Interactive
runs ask whether to remove Pixi from ~/.pixi too; noninteractive --yes runs keep
Pixi unless --remove-pixi is also set.
EOF
}

need_value() {
    [ "$#" -gt 1 ] || fail "$1 requires a path argument."
}

is_within_or_same() {
    child="$1"
    parent="$2"
    case "$child" in
        "$parent"|"$parent"/*)
            return 0
            ;;
        *)
            return 1
            ;;
    esac
}

remove_file() {
    remove_file_target="$1"
    if [ ! -e "$remove_file_target" ] && [ ! -L "$remove_file_target" ]; then
        log "Not found: $remove_file_target"
        return
    fi
    log "Removing file: $remove_file_target"
    rm -f "$remove_file_target"
}

remove_launcher_file() {
    launcher_target="$1"
    if [ ! -e "$launcher_target" ] && [ ! -L "$launcher_target" ]; then
        log "Not found: $launcher_target"
        return
    fi
    if has_symlink_component "$launcher_target"; then
        fail "Refusing to remove launcher through a symlink: $launcher_target"
    fi
    validate_removal_path "$launcher_target"
    if ! grep -F "# WGS Extract CLI installer launcher" "$launcher_target" >/dev/null 2>&1; then
        fail "Refusing to remove launcher that does not look like WGS Extract CLI: $launcher_target"
    fi
    remove_file "$launcher_target"
}

remove_dir() {
    remove_dir_target="$1"
    validate_removal_path "$remove_dir_target"
    if [ ! -e "$remove_dir_target" ]; then
        log "Not found: $remove_dir_target"
        return
    fi
    if [ ! -d "$remove_dir_target" ]; then
        fail "Expected a directory but found something else: $remove_dir_target"
    fi
    log "Removing directory: $remove_dir_target"
    rm -rf "$remove_dir_target"
}

remove_pixi_home() {
    if [ ! -e "$USER_PIXI_HOME" ]; then
        log "Pixi was not found at: $USER_PIXI_HOME"
        return
    fi
    if [ "$USER_PIXI_HOME" != "$HOME/.pixi" ]; then
        fail "Refusing to remove unexpected Pixi home: $USER_PIXI_HOME"
    fi
    if has_symlink_component "$USER_PIXI_HOME"; then
        fail "Refusing to remove Pixi through a symlink: $USER_PIXI_HOME"
    fi
    if [ -f "$USER_PIXI_HOME/bin/pixi" ]; then
        remove_file "$USER_PIXI_HOME/bin/pixi"
    fi
    if [ -d "$USER_PIXI_HOME/bin" ]; then
        rmdir "$USER_PIXI_HOME/bin"
    fi
    if [ -d "$USER_PIXI_HOME/envs" ]; then
        rmdir "$USER_PIXI_HOME/envs"
    fi
    rmdir "$USER_PIXI_HOME"
    log "Removed installer-created Pixi directory: $USER_PIXI_HOME"
}

pixi_home_is_owned() {
    [ "$CREATED_USER_PIXI_HOME" = "$USER_PIXI_HOME" ] || return 1
    if has_symlink_component "$USER_PIXI_HOME/bin/pixi"; then
        fail "Refusing to remove Pixi through a symlink: $USER_PIXI_HOME"
    fi
    [ -d "$USER_PIXI_HOME" ] || return 1
    for pixi_entry in "$USER_PIXI_HOME"/* "$USER_PIXI_HOME"/.[!.]* "$USER_PIXI_HOME"/..?* \
        "$USER_PIXI_HOME/bin"/* "$USER_PIXI_HOME/bin"/.[!.]* "$USER_PIXI_HOME/bin"/..?*; do
        [ -e "$pixi_entry" ] || [ -L "$pixi_entry" ] || continue
        case "$pixi_entry" in
            "$USER_PIXI_HOME/bin") [ -d "$pixi_entry" ] || return 1 ;;
            "$USER_PIXI_HOME/envs")
                [ -d "$pixi_entry" ] && [ ! -L "$pixi_entry" ] || return 1
                pixi_env_entries="$(ls -A "$pixi_entry")" && [ -z "$pixi_env_entries" ] || return 1
                ;;
            "$USER_PIXI_HOME/bin/pixi") [ -f "$pixi_entry" ] || return 1 ;;
            *) return 1 ;;
        esac
    done
    return 0
}

remove_empty_pixi_scaffolding() {
    [ "$CREATED_EMPTY_USER_PIXI_HOME" = "$USER_PIXI_HOME" ] || return 0
    for pixi_scaffold in "$USER_PIXI_HOME/envs" "$USER_PIXI_HOME/bin" "$USER_PIXI_HOME"; do
        if [ -d "$pixi_scaffold" ] && ! has_symlink_component "$pixi_scaffold"; then
            remove_empty_dir "$pixi_scaffold"
        fi
    done
}

remove_empty_dir() {
    remove_empty_dir_target="$1"
    rmdir "$remove_empty_dir_target" 2>/dev/null || true
}

trim_trailing_slashes() {
    trim_path_input="$1"
    while [ "$trim_path_input" != "/" ] && [ "${trim_path_input%/}" != "$trim_path_input" ]; do
        trim_path_input="${trim_path_input%/}"
    done
    printf '%s\n' "$trim_path_input"
}

has_symlink_component() {
    symlink_path="$(trim_trailing_slashes "$1")"
    while [ -n "$symlink_path" ] && [ "$symlink_path" != "/" ] && [ "$symlink_path" != "." ]; do
        if [ -L "$symlink_path" ]; then
            case "$OS_NAME:$symlink_path:$(readlink "$symlink_path")" in
                Darwin:/tmp:private/tmp|Darwin:/tmp:/private/tmp|Darwin:/var:private/var|Darwin:/var:/private/var) ;;
                *) return 0 ;;
            esac
        fi
        symlink_parent="$(dirname "$symlink_path")"
        [ "$symlink_parent" = "$symlink_path" ] && break
        symlink_path="$symlink_parent"
    done
    return 1
}

physical_path() {
    physical_input="$1"
    if [ -d "$physical_input" ]; then
        (CDPATH= cd "$physical_input" && pwd -P) && return
    fi

    physical_dir="$(dirname "$physical_input")"
    physical_base="$(basename "$physical_input")"
    if [ -d "$physical_dir" ]; then
        physical_resolved_dir="$(CDPATH= cd "$physical_dir" && pwd -P)" || return 1
        printf '%s/%s\n' "$physical_resolved_dir" "$physical_base"
        return
    fi

    printf '%s\n' "$physical_input"
}

lexical_absolute_path() {
    lexical_rest="${1#/}"
    lexical_result=""
    while [ -n "$lexical_rest" ]; do
        lexical_component="${lexical_rest%%/*}"
        case "$lexical_component" in
            ""|.) ;;
            ..) lexical_result="${lexical_result%/*}" ;;
            *) lexical_result="$lexical_result/$lexical_component" ;;
        esac
        [ "$lexical_rest" != "$lexical_component" ] || break
        lexical_rest="${lexical_rest#*/}"
    done
    printf '%s\n' "${lexical_result:-/}"
}

refuse_unsafe_removal_path() {
    case "$1" in
        ""|"."|".."|"/"|"$PHYSICAL_HOME"|"$PHYSICAL_HOME/.pixi"|"/Applications"|"/Library"|"/System"|"/Users"|"/bin"|"/boot"|"/dev"|"/etc"|"/home"|"/lib"|"/lib64"|"/mnt"|"/opt"|"/opt/homebrew"|"/private"|"/private/tmp"|"/private/var"|"/private/var/tmp"|"/proc"|"/root"|"/run"|"/sbin"|"/srv"|"/sys"|"/tmp"|"/usr"|"/usr/bin"|"/usr/local"|"/var"|"/var/tmp")
            fail "Refusing to remove unsafe path: $2"
            ;;
    esac
}

validate_removal_path() {
    validation_target="$(trim_trailing_slashes "$1")"
    # Reject protected names even if they are missing or symlinked on this host.
    refuse_unsafe_removal_path "$(lexical_absolute_path "$validation_target")" "$1"
    if has_symlink_component "$validation_target"; then
        fail "Refusing to remove path through a symlink: $1"
    fi
    validation_physical_target="$(physical_path "$validation_target")"
    refuse_unsafe_removal_path "$validation_physical_target" "$1"
    workspace_path="$(physical_path "$HOME/wgs-extract")"
    if is_within_or_same "$workspace_path" "$validation_physical_target" ||
        is_within_or_same "$validation_physical_target" "$workspace_path"; then
        fail "Refusing to remove a users workspace directory: $1"
    fi
}

validate_install_marker() {
    [ -e "$INSTALL_DIR" ] || return 0
    if [ ! -f "$INSTALL_DIR/app/pixi.toml" ] || [ ! -f "$INSTALL_DIR/uninstall.sh" ] ||
        has_symlink_component "$INSTALL_DIR/app/pixi.toml" ||
        has_symlink_component "$INSTALL_DIR/uninstall.sh"; then
        fail "$INSTALL_DIR does not look like a WGS Extract CLI install created by install.sh."
    fi
    for install_entry in "$INSTALL_DIR"/* "$INSTALL_DIR"/.[!.]* "$INSTALL_DIR"/..?*; do
        [ -e "$install_entry" ] || [ -L "$install_entry" ] || continue
        if [ -L "$install_entry" ]; then
            fail "Refusing to remove an unexpected link in the install: $install_entry"
        fi
        case "${install_entry##*/}" in
            app|.pixi|wgsextract|uninstall.sh|install-layout.txt|install-manifest.json|created-dirs.txt|created-profiles.txt) ;;
            .DS_Store)
                [ "$OS_NAME" = "Darwin" ] && [ -f "$install_entry" ] ||
                    fail "Refusing to remove unexpected Finder metadata path: $install_entry"
                ;;
            bin)
                [ -d "$install_entry" ] || fail "Expected an installer launcher directory: $install_entry"
                for bin_entry in "$install_entry"/* "$install_entry"/.[!.]* "$install_entry"/..?*; do
                    [ -e "$bin_entry" ] || [ -L "$bin_entry" ] || continue
                    if [ "$bin_entry" != "$install_entry/wgsextract" ] || [ -L "$bin_entry" ] ||
                        [ ! -f "$bin_entry" ] || ! grep -Fq '# WGS Extract CLI installer launcher' "$bin_entry"; then
                        fail "Refusing to remove an unexpected launcher path: $bin_entry"
                    fi
                done
                ;;
            *) fail "Refusing to remove an unexpected path in the install: $install_entry" ;;
        esac
    done
    for data_dir in "$INSTALL_DIR/app/reference" "$INSTALL_DIR/app/genomes" "$INSTALL_DIR/app/jartools"; do
        if [ -L "$data_dir" ]; then
            fail "Refusing to remove a linked data directory: $data_dir"
        fi
        [ -e "$data_dir" ] || continue
        if [ ! -d "$data_dir" ] || [ -n "$(ls -A "$data_dir")" ]; then
            fail "Move your data out of $data_dir before uninstalling."
        fi
    done
}

# Pixi keeps a project's detached environments in <env dir>/<name>-<hash>/envs
# and links app/.pixi/envs there. Other projects may share the env dir, so only
# this install's folder is ever removed from it.
project_env_dir() {
    env_link="$INSTALL_DIR/app/.pixi/envs"
    [ -L "$env_link" ] || return 0
    env_target="$(CDPATH= cd -P "$env_link" 2>/dev/null && pwd -P)" || return 0
    [ "$(basename "$env_target")" = "envs" ] || return 0
    env_project="$(dirname "$env_target")"
    [ "$(dirname "$env_project")" = "$(physical_path "$PIXI_ENV_DIR")" ] || return 0
    owned_by_install "$env_project" || return 0
    printf '%s/%s\n' "$(trim_trailing_slashes "$PIXI_ENV_DIR")" "$(basename "$env_project")"
}

# Pixi records each environment's manifest in conda-meta/pixi. A copied install
# can link to another install's folder, so require every environment there to
# name this install's manifest.
owned_by_install() {
    owned=1
    for env_folder in "$1"/envs/* "$1"/envs/.[!.]* "$1"/envs/..?*; do
        [ -d "$env_folder" ] || continue
        env_meta="$env_folder/conda-meta/pixi"
        [ -f "$env_meta" ] || return 1
        if grep -Fq "\"manifest_path\": \"$(physical_path "$INSTALL_DIR")/app/pixi.toml\"" "$env_meta" ||
            grep -Fq "\"manifest_path\": \"$(trim_trailing_slashes "$INSTALL_DIR")/app/pixi.toml\"" "$env_meta"; then
            owned=0
        else
            return 1
        fi
    done
    return "$owned"
}

# Whether cache $1 holds a Pixi or conda environment (a conda-meta folder)
# outside $2. Pixi's own cached environments ($1/cached-envs-v0) are the cache's.
holds_environments() {
    [ -d "$1" ] || return 1
    escaped_env="$(printf '%s\n' "$2" | sed 's/[][?*\\]/\\&/g')"
    escaped_cache="$(printf '%s\n' "$1/cached-envs-v0" | sed 's/[][?*\\]/\\&/g')"
    if ! cache_envs="$(find "$1" \( -path "$escaped_env" -o -path "$escaped_cache" \) -prune -o -type d -name conda-meta -print)"; then
        return 0
    fi
    [ -n "$cache_envs" ]
}

holds_unexpected_cache_entry() {
    for cache_entry in "$1"/* "$1"/.[!.]* "$1"/..?*; do
        [ -e "$cache_entry" ] || [ -L "$cache_entry" ] || continue
        [ "$cache_entry" = "$ENV_REMOVAL" ] && continue
        case "${cache_entry##*/}" in
            cached-envs-v0|conda-pypi-mapping|pkgs|rattler|repodata|uv-cache)
                [ -d "$cache_entry" ] && [ ! -L "$cache_entry" ] || return 0
                ;;
            *) return 0 ;;
        esac
    done
    return 1
}

# Whether cache $1 holds the named or recorded Pixi envs folder.
holds_env_dir() {
    for held_env_dir in "$PIXI_ENV_DIR" "$DEFAULT_PIXI_ENV_DIR"; do
        held_env_dir="$(trim_trailing_slashes "$held_env_dir")"
        if is_within_or_same "$held_env_dir" "$1" ||
            is_within_or_same "$(physical_path "$held_env_dir")" "$(physical_path "$1")"; then
            return 0
        fi
    done
    return 1
}

# Installs share the large entries of the CLI's cache folder. Each keeps a record
# there of those it uses (src/wgsextract_cli/core/cache_records.py describes the
# layout), so this install's can go without taking another install's.
find_cache_record() {
    CACHE_RECORD=""
    [ -d "$CACHE_ROOT/installs" ] || return 0
    if has_symlink_component "$CACHE_ROOT/installs"; then
        log "Keeping cached data, which is reached through a link: $CACHE_ROOT"
        return 0
    fi
    for cache_record in "$CACHE_ROOT/installs"/*; do
        [ -d "$cache_record" ] && [ ! -L "$cache_record" ] || continue
        [ -f "$cache_record/install-root" ] && [ ! -L "$cache_record/install-root" ] || continue
        if [ "$(cat "$cache_record/install-root")" = "$(physical_path "$INSTALL_DIR")/app" ]; then
            CACHE_RECORD="$cache_record"
            return 0
        fi
    done
}

# Whether another install has recorded entry $1 (<area>/<name>), or is running
# something that may use any entry of that area.
used_by_another_install() {
    for other_record in "$CACHE_ROOT/installs"/*; do
        [ "$other_record" != "$CACHE_RECORD" ] || continue
        for other_use in "$other_record/$1" "$other_record/running/${1%%/*}"/*; do
            if [ -e "$other_use" ] || [ -L "$other_use" ]; then
                return 0
            fi
        done
    done
    return 1
}

# "list" or "remove" the cache entries only this install uses, or give "notes" on
# those it keeps. Each is <cache>/<area>/<name>, named by a file in the record.
own_cache_entries() {
    [ -n "$CACHE_RECORD" ] || return 0
    cache_status=0
    for cache_use_file in "$CACHE_RECORD"/*/* "$CACHE_RECORD"/*/.[!.]* "$CACHE_RECORD"/*/..?*; do
        [ -f "$cache_use_file" ] && [ ! -L "$cache_use_file" ] || continue
        cache_use="${cache_use_file#"$CACHE_RECORD"/}"
        cache_entry="$CACHE_ROOT/$cache_use"
        [ -e "$cache_entry" ] || [ -L "$cache_entry" ] || continue
        cache_kept=""
        if [ -s "$cache_use_file" ]; then
            cache_kept="Keeping cached data no install recorded saving: $cache_entry"
        elif used_by_another_install "$cache_use"; then
            cache_kept="Keeping cached data another install uses: $cache_entry"
        elif ! (validate_removal_path "$cache_entry") 2>/dev/null; then
            cache_kept="Keeping cached data reached through a link: $cache_entry"
        fi
        if [ -n "$cache_kept" ]; then
            [ "$1" = "list" ] || log "$cache_kept"
        elif [ "$1" = "remove" ]; then
            log "Removing cached data: $cache_entry"
            rm -rf "$cache_entry" || cache_status=1
        elif [ "$1" = "list" ]; then
            log "  $cache_entry (cached data only this install uses)"
        fi
    done
    return "$cache_status"
}

# Lock file descriptor 9, as Python's fcntl.flock does. macOS has no flock
# command, and its older versions no lockf that takes a descriptor.
lock_descriptor_9() {
    for locker in flock lockf perl; do
        command -v "$locker" >/dev/null 2>&1 || continue
        case "$locker" in
            flock) flock -w "$1" 9 ;;
            lockf) lockf -s -t "$1" 9 ;;
            perl)
                perl -e 'use Fcntl ":flock"; open(F, "+<&=9") or exit 2;
                    for (0 .. shift) { flock(F, LOCK_EX | LOCK_NB) and exit 0; sleep 1 } exit 1' "$1"
                ;;
        esac 2>/dev/null && return 0
    done
    return 1
}

# Runs in a subshell: a failure here keeps the record, and must not stop the rest
# of the uninstall. The lock keeps other installs from recording an entry between
# the check for their records and its removal.
remove_own_cache_entries() (
    cache_guard="$CACHE_ROOT/installs/records.guard"
    [ ! -L "$cache_guard" ] || exit 1
    exec 9<>"$cache_guard" || exit 1
    lock_descriptor_9 30 || exit 1
    own_cache_entries remove || exit 1
    created_cache_home=0
    [ ! -f "$CACHE_RECORD/created-cache-home" ] || created_cache_home=1
    remove_dir "$CACHE_RECORD" || exit 1
    other_records=0
    for cache_record in "$CACHE_ROOT/installs"/*; do
        [ ! -d "$cache_record" ] || other_records=1
    done
    [ "$other_records" = 1 ] || rm -f "$cache_guard"
    for cache_area in "$CACHE_ROOT"/*; do
        [ ! -d "$cache_area" ] || remove_empty_dir "$cache_area"
    done
    remove_empty_dir "$CACHE_ROOT"
    [ "$created_cache_home" = 0 ] || remove_empty_dir "$(dirname "$CACHE_ROOT")"
)

refuse_symlinked_users_workspace() {
    if has_symlink_component "$HOME/wgs-extract"; then
        fail "Refusing to remove users workspace config through a symlink: $HOME/wgs-extract/config.toml"
    fi
}

# The users workspace config is removed only from a workspace marked as ours.
in_unmarked_users_workspace() {
    [ "$1" = "$HOME/wgs-extract/config.toml" ] || return 1
    users_marker="$HOME/wgs-extract/.users-workspace"
    [ ! -f "$users_marker" ] || [ -L "$users_marker" ] || [ "$(cat "$users_marker")" != "WGS Extract users workspace" ]
}

config_paths() {
    printf '%s\n' "$HOME/wgs-extract/config.toml"
    case "$(uname -s)" in
        Darwin)
            if [ -n "${XDG_CONFIG_HOME:-}" ]; then
                printf '%s\n' "$XDG_CONFIG_HOME/wgsextract/config.toml"
            fi
            if [ -d "$HOME/.config" ]; then
                printf '%s\n' "$HOME/.config/wgsextract/config.toml"
            fi
            printf '%s\n' "$HOME/Library/Application Support/wgsextract/config.toml"
            ;;
        Linux)
            printf '%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/wgsextract/config.toml"
            ;;
        *)
            ;;
    esac
}

remove_empty_users_workspace_marker() {
    workspace_dir="$1"
    [ "$workspace_dir" = "$HOME/wgs-extract" ] || return 0
    workspace_marker="$workspace_dir/.users-workspace"
    [ -f "$workspace_marker" ] && [ ! -L "$workspace_marker" ] || return 0
    [ "$(cat "$workspace_marker")" = "WGS Extract users workspace" ] || return 0
    for workspace_entry in "$workspace_dir"/* "$workspace_dir"/.[!.]* "$workspace_dir"/..?*; do
        [ -e "$workspace_entry" ] || [ -L "$workspace_entry" ] || continue
        [ "$workspace_entry" = "$workspace_marker" ] || return 0
    done
    remove_file "$workspace_marker"
    if ! rmdir "$workspace_dir" 2>/dev/null; then
        # A concurrent writer may have populated it: keep its ownership marker.
        (set -C; printf '%s\n' "WGS Extract users workspace" > "$workspace_marker") 2>/dev/null || true
    fi
}

is_created_profile() {
    printf '%s\n' "$created_profiles" | grep -Fx -- "$1" >/dev/null 2>&1
}

remove_pixi_shell_profile_entries() (
    profile_tmp=""
    trap '[ -z "$profile_tmp" ] || rm -f "$profile_tmp"' EXIT
    trap 'exit 1' HUP INT TERM
    for profile_path in "$HOME/.profile" "$HOME/.bash_profile" "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.config/fish/config.fish"; do
        if has_symlink_component "$profile_path"; then
            fail "Refusing to edit symlinked shell profile: $profile_path"
        fi
        if [ ! -f "$profile_path" ]; then
            continue
        fi
        profile_suffix="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
        [ "${#profile_suffix}" -eq 32 ] || fail "Could not generate a shell profile staging name."
        profile_stage="$profile_path.wgsextract-uninstall.$profile_suffix"
        (umask 077; set -C; : > "$profile_stage") ||
            fail "Could not stage shell profile: $profile_path"
        profile_tmp="$profile_stage"
        cp -p "$profile_path" "$profile_tmp" ||
            fail "Could not preserve shell profile permissions: $profile_path"
        profile_mode=""
        if [ ! -w "$profile_tmp" ]; then
            case "$OS_NAME" in
                Darwin) profile_mode="$(stat -f '%Lp' "$profile_tmp")" ;;
                *) profile_mode="$(stat -c '%a' "$profile_tmp")" ;;
            esac
            chmod u+w "$profile_tmp"
        fi
        PIXI_PROFILE_BIN="$USER_PIXI_HOME/bin" awk '
            function pixi_path(entry) {
                return entry == "$HOME/.pixi/bin" || entry == "${HOME}/.pixi/bin" ||
                    entry == "~/.pixi/bin" || entry == ENVIRON["PIXI_PROFILE_BIN"]
            }
            /^# >>> pixi initialize >>>/ {
                in_pixi_block = 1
                next
            }
            /^# <<< pixi initialize <<</ && in_pixi_block {
                in_pixi_block = 0
                next
            }
            in_pixi_block {
                next
            }
            # Only rewrite simple PATH assignments; preserve shell code we
            # cannot parse (for example command substitution or concatenation).
            /^[[:space:]]*(export[[:space:]]+)?PATH="[^"\\`]*"[[:space:]]*(#.*)?$/ {
                match($0, /"[^"]*"/)
                prefix = substr($0, 1, RSTART)
                suffix = substr($0, RSTART + RLENGTH - 1)
                assignment = substr($0, RSTART + 1, RLENGTH - 2)
                simple = assignment
                gsub(/\$(HOME|PATH)|\$\{(HOME|PATH)\}/, "", simple)
                if (simple ~ /[$(){}]/) {
                    print
                    next
                }
                count = split(assignment, entries, ":")
                kept = 0
                replacement = ""
                for (i = 1; i <= count; i++) {
                    if (!pixi_path(entries[i])) {
                        replacement = replacement (kept++ ? ":" : "") entries[i]
                    }
                }
                if (kept == count) print
                else if (kept == 1 && (replacement == "$PATH" || replacement == "${PATH}")) next
                else if (kept) print prefix replacement suffix
                next
            }
            /^[[:space:]]*(export[[:space:]]+)?PATH=/ {
                assignment = $0
                sub(/^[[:space:]]*(export[[:space:]]+)?PATH=/, "", assignment)
                sub(/[[:space:]]+#.*/, "", assignment)
                sub(/[[:space:]]+$/, "", assignment)
                if (pixi_path(assignment) || assignment == "$HOME/.pixi/bin:$PATH" ||
                    assignment == "~/.pixi/bin:$PATH" || assignment == "$PATH:$HOME/.pixi/bin" ||
                    assignment == "$PATH:~/.pixi/bin") next
            }
            /^[[:space:]]*set[[:space:]]+(-[-[:alnum:]]+[[:space:]]+)*PATH[[:space:]]+/ {
                assignment = $0
                sub(/^[[:space:]]*set[[:space:]]+(-[-[:alnum:]]+[[:space:]]+)*PATH[[:space:]]+/, "", assignment)
                sub(/[[:space:]]+#.*/, "", assignment)
                sub(/[[:space:]]+$/, "", assignment)
                if (pixi_path(assignment) || assignment == "$HOME/.pixi/bin $PATH" ||
                    assignment == "~/.pixi/bin $PATH") next
                print
                next
            }
            {
                print
            }
            END {
                if (in_pixi_block) {
                    exit 2
                }
            }
        ' "$profile_path" > "$profile_tmp" || {
            rm -f "$profile_tmp"
            fail "Could not safely update shell profile: $profile_path"
        }
        [ -z "$profile_mode" ] || chmod "$profile_mode" "$profile_tmp"
        if cmp -s "$profile_path" "$profile_tmp"; then
            rm -f "$profile_tmp"
        elif is_created_profile "$profile_path" && ! grep -q '[^[:space:]]' "$profile_tmp"; then
            # The install created this profile and nothing else was added since.
            rm -f "$profile_tmp" "$profile_path"
            log "Removed shell profile created by the install: $profile_path"
            profile_parent="$(dirname "$profile_path")"
            while [ "$profile_parent" != "$HOME" ] && rmdir "$profile_parent" 2>/dev/null; do
                profile_parent="$(dirname "$profile_parent")"
            done
        else
            profile_backup="$profile_path.wgsextract-uninstall-backup.$profile_suffix"
            cp -p "$profile_path" "$profile_backup" || {
                rm -f "$profile_tmp"
                fail "Could not back up shell profile before editing: $profile_path"
            }
            mv "$profile_tmp" "$profile_path" || {
                rm -f "$profile_tmp"
                fail "Could not update shell profile: $profile_path"
            }
            log "Removed Pixi PATH entries from: $profile_path"
            log "Backup saved as: $profile_backup"
        fi
        profile_tmp=""
    done
)

select_pixi_removal() {
    REMOVE_PIXI_SELECTED=0
    if [ "$PIXI_REMOVAL" = "keep" ]; then
        return
    fi
    if ! pixi_home_is_owned; then
        if [ -e "$USER_PIXI_HOME" ] || [ -L "$USER_PIXI_HOME" ]; then
            log "Keeping Pixi and its PATH entries because its home is shared or not owned by this installation."
        fi
        return
    fi
    if [ "$PIXI_REMOVAL" = "remove" ]; then
        REMOVE_PIXI_SELECTED=1
        return
    fi
    if [ ! -x "$USER_PIXI_HOME/bin/pixi" ]; then
        log "Pixi was not found at: $USER_PIXI_HOME"
        return
    fi
    if [ "$ASSUME_YES" = "1" ]; then
        log "Keeping Pixi. Pass --remove-pixi to remove it during a --yes uninstall."
        return
    fi

    log ""
    log "Pixi is installed at:"
    log "  $USER_PIXI_HOME"
    log "Pixi may be shared with other projects."
    printf 'Remove Pixi too? [y/N] '
    if ! read -r REMOVE_PIXI_CONFIRM; then
        log "Keeping Pixi."
        return
    fi
    case "$REMOVE_PIXI_CONFIRM" in
        y|Y)
            REMOVE_PIXI_SELECTED=1
            ;;
        *)
            log "Keeping Pixi."
            ;;
    esac
}

ASSUME_YES=0
DRY_RUN=0
KEEP_PIXI_CACHE=0
KEEP_PIXI_ENVS=0
REMOVE_CONFIG=0
PIXI_REMOVAL=ask
INSTALL_DIR_RAW="${WGSEXTRACT_INSTALL_DIR:-$(default_install_dir)}"
BIN_DIR_RAW="${WGSEXTRACT_BIN_DIR:-}"
PIXI_CACHE_DIR_RAW="${WGSEXTRACT_PIXI_CACHE_DIR:-}"
PIXI_ENV_DIR_RAW="${WGSEXTRACT_PIXI_ENV_DIR:-}"
REMOVE_PIXI_SELECTED=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --help|-h)
            usage
            exit 0
            ;;
        --yes|-y)
            ASSUME_YES=1
            ;;
        --dry-run)
            DRY_RUN=1
            ;;
        --keep-pixi-cache)
            KEEP_PIXI_CACHE=1
            ;;
        --keep-pixi-envs)
            KEEP_PIXI_ENVS=1
            ;;
        --remove-pixi)
            PIXI_REMOVAL=remove
            ;;
        --keep-pixi)
            PIXI_REMOVAL=keep
            ;;
        --remove-config)
            REMOVE_CONFIG=1
            ;;
        --install-dir)
            need_value "$@"
            shift
            INSTALL_DIR_RAW="$1"
            ;;
        --install-dir=*)
            INSTALL_DIR_RAW="${1#*=}"
            ;;
        --bin-dir)
            need_value "$@"
            shift
            BIN_DIR_RAW="$1"
            ;;
        --bin-dir=*)
            BIN_DIR_RAW="${1#*=}"
            ;;
        --pixi-cache-dir)
            need_value "$@"
            shift
            PIXI_CACHE_DIR_RAW="$1"
            ;;
        --pixi-cache-dir=*)
            PIXI_CACHE_DIR_RAW="${1#*=}"
            ;;
        --pixi-env-dir)
            need_value "$@"
            shift
            PIXI_ENV_DIR_RAW="$1"
            ;;
        --pixi-env-dir=*)
            PIXI_ENV_DIR_RAW="${1#*=}"
            ;;
        *)
            fail "Unknown option: $1. Run uninstall.sh --help for usage."
            ;;
    esac
    shift
done

HOME="$(trim_trailing_slashes "${HOME:-}")"
PHYSICAL_HOME="$(physical_path "$HOME")"
if [ -z "$HOME" ] || [ "$PHYSICAL_HOME" = "/" ]; then
    fail "HOME environment variable is not set or is unsafe."
fi
OS_NAME="$(uname -s)"

INSTALL_DIR="$(absolute_path "$INSTALL_DIR_RAW")"
validate_removal_path "$INSTALL_DIR"
validate_install_marker
DEFAULT_BIN_DIR="$INSTALL_DIR"
DEFAULT_PIXI_CACHE_DIR="$INSTALL_DIR/.pixi/cache"
DEFAULT_PIXI_ENV_DIR="$INSTALL_DIR/app/.pixi/envs"
CREATED_PIXI_CACHE_DIR=""
CREATED_PIXI_ENV_DIR=""
CREATED_USER_PIXI_HOME=""
CREATED_EMPTY_USER_PIXI_HOME=""
# install.sh records the directories it used; options and env vars still win.
if [ -f "$INSTALL_DIR/install-layout.txt" ]; then
    while IFS="$(printf '\t')" read -r layout_key layout_path; do
        case "$layout_path" in
            /*) ;;
            *) continue ;;
        esac
        case "$layout_key" in
            bin_dir) DEFAULT_BIN_DIR="$layout_path" ;;
            pixi_cache_dir) DEFAULT_PIXI_CACHE_DIR="$layout_path" ;;
            pixi_env_dir) DEFAULT_PIXI_ENV_DIR="$layout_path" ;;
            created_pixi_cache_dir) CREATED_PIXI_CACHE_DIR="$layout_path" ;;
            created_pixi_env_dir) CREATED_PIXI_ENV_DIR="$layout_path" ;;
            created_user_pixi_home) CREATED_USER_PIXI_HOME="$layout_path" ;;
            created_empty_user_pixi_home) CREATED_EMPTY_USER_PIXI_HOME="$layout_path" ;;
        esac
    done < "$INSTALL_DIR/install-layout.txt"
fi
BIN_DIR="$(absolute_path "${BIN_DIR_RAW:-$DEFAULT_BIN_DIR}")"
LAUNCHER="$BIN_DIR/wgsextract"
PIXI_CACHE_DIR="$(absolute_path "${PIXI_CACHE_DIR_RAW:-$DEFAULT_PIXI_CACHE_DIR}")"
PIXI_ENV_DIR="$(absolute_path "${PIXI_ENV_DIR_RAW:-$DEFAULT_PIXI_ENV_DIR}")"
USER_PIXI_HOME="$HOME/.pixi"
CACHE_ROOT="$(trim_trailing_slashes "$(absolute_path "${XDG_CACHE_HOME:-$HOME/.cache}")")/wgsextract"

# Decide what goes before asking, so the prompt names exactly what is deleted.
ENV_REMOVAL=""
ENV_NOTE=""
if is_within_or_same "$PIXI_ENV_DIR" "$INSTALL_DIR"; then
    if [ "$KEEP_PIXI_ENVS" = "1" ]; then
        ENV_NOTE="--keep-pixi-envs does not keep Pixi environments inside the install: $PIXI_ENV_DIR"
    fi
elif [ "$KEEP_PIXI_ENVS" = "1" ]; then
    ENV_NOTE="Keeping Pixi environments: $PIXI_ENV_DIR"
else
    ENV_REMOVAL="$(project_env_dir)"
    if [ -n "$ENV_REMOVAL" ]; then
        validate_removal_path "$ENV_REMOVAL"
        ENV_NOTE="Keeping anything else in the Pixi envs folder: $PIXI_ENV_DIR"
    else
        ENV_NOTE="Keeping the Pixi envs folder; this install's environments were not found in it: $PIXI_ENV_DIR"
    fi
fi
CACHE_REMOVAL=""
CACHE_NOTE=""
cache_dir_check="$(trim_trailing_slashes "$PIXI_CACHE_DIR")"
if is_within_or_same "$PIXI_CACHE_DIR" "$INSTALL_DIR"; then
    if [ "$KEEP_PIXI_CACHE" = "1" ]; then
        CACHE_NOTE="--keep-pixi-cache does not keep a Pixi cache inside the install: $PIXI_CACHE_DIR"
    fi
elif [ "$KEEP_PIXI_CACHE" = "1" ]; then
    CACHE_NOTE="Keeping Pixi cache: $PIXI_CACHE_DIR"
elif [ -z "$CREATED_PIXI_CACHE_DIR" ] ||
    [ "$cache_dir_check" != "$(trim_trailing_slashes "$CREATED_PIXI_CACHE_DIR")" ]; then
    CACHE_NOTE="Keeping the Pixi cache, which the installer did not create and other projects may share: $PIXI_CACHE_DIR"
else
    validate_removal_path "$PIXI_CACHE_DIR"
    if [ "$KEEP_PIXI_ENVS" = "1" ] && holds_env_dir "$cache_dir_check"; then
        CACHE_NOTE="Keeping the Pixi cache, which holds the kept Pixi envs folder: $PIXI_CACHE_DIR"
    elif holds_environments "$cache_dir_check" "$ENV_REMOVAL"; then
        # Whichever env dir was named or recorded, never delete other environments.
        CACHE_NOTE="Keeping the Pixi cache, which holds Pixi environments: $PIXI_CACHE_DIR"
    elif holds_unexpected_cache_entry "$cache_dir_check"; then
        CACHE_NOTE="Keeping the Pixi cache, which holds an unexpected path: $PIXI_CACHE_DIR"
    else
        CACHE_REMOVAL="$PIXI_CACHE_DIR"
    fi
fi
# Removing this install's environments must not take a kept cache with them.
if [ -n "$ENV_REMOVAL" ] && [ -z "$CACHE_REMOVAL" ] &&
    ! is_within_or_same "$PIXI_CACHE_DIR" "$INSTALL_DIR" &&
    { is_within_or_same "$cache_dir_check" "$ENV_REMOVAL" ||
        is_within_or_same "$(physical_path "$cache_dir_check")" "$(physical_path "$ENV_REMOVAL")"; }; then
    ENV_NOTE="Keeping this install's Pixi environments, which hold the kept Pixi cache: $ENV_REMOVAL"
    ENV_REMOVAL=""
fi
if [ "$REMOVE_CONFIG" = "1" ]; then
    refuse_symlinked_users_workspace
fi

log "--- WGS Extract CLI uninstaller ---"
find_cache_record
log "Install directory: $INSTALL_DIR"
log "Launcher:          $LAUNCHER"
log "Pixi envs:         $PIXI_ENV_DIR"
log "Pixi cache:        $PIXI_CACHE_DIR"
log "Pixi home:         $USER_PIXI_HOME"
if [ "$REMOVE_CONFIG" = "1" ]; then
    log "Config removal:    enabled"
else
    log "Config removal:    disabled"
fi
case "$PIXI_REMOVAL" in
    remove)
        log "Pixi removal:      enabled"
        ;;
    keep)
        log "Pixi removal:      disabled"
        ;;
    *)
        log "Pixi removal:      ask"
        ;;
esac
log ""
log "This removes:"
log "  $INSTALL_DIR (the WGS Extract CLI install)"
if ! is_within_or_same "$LAUNCHER" "$INSTALL_DIR"; then
    log "  $LAUNCHER (launcher)"
fi
if [ -n "$ENV_REMOVAL" ]; then
    log "  $ENV_REMOVAL (this install's Pixi environments)"
fi
if [ -n "$CACHE_REMOVAL" ]; then
    log "  $CACHE_REMOVAL (the Pixi cache the installer created)"
fi
own_cache_entries list
if [ "$REMOVE_CONFIG" = "1" ]; then
    while IFS= read -r config_path; do
        if { [ -e "$config_path" ] || [ -L "$config_path" ]; } &&
            ! in_unmarked_users_workspace "$config_path"; then
            log "  $config_path (WGS Extract config)"
        fi
    done <<EOF
$(config_paths)
EOF
fi
if [ "$PIXI_REMOVAL" = "remove" ] && pixi_home_is_owned; then
    log "  $USER_PIXI_HOME (Pixi, and its PATH lines in shell profiles)"
fi
for removal_note in "$ENV_NOTE" "$CACHE_NOTE"; do
    if [ -n "$removal_note" ]; then
        log "$removal_note"
    fi
done
own_cache_entries notes
log ""

if [ "$DRY_RUN" = "1" ]; then
    log "Dry run only; no changes were made."
    exit 0
fi

if [ "$ASSUME_YES" = "0" ]; then
    printf 'Continue? [y/N] '
    if ! read -r CONFIRM; then
        log "Uninstall cancelled."
        exit 0
    fi
    case "$CONFIRM" in
        y|Y)
            ;;
        *)
            log "Uninstall cancelled."
            exit 0
            ;;
    esac
fi

select_pixi_removal
validate_install_marker
if [ -n "$CACHE_RECORD" ] && ! remove_own_cache_entries; then
    log "Warning: Some cached data could not be removed. Once no other install uses it, delete it yourself: $CACHE_ROOT"
fi

if is_within_or_same "$LAUNCHER" "$INSTALL_DIR"; then
    log "Launcher is inside the install directory and will be removed with it."
else
    remove_launcher_file "$LAUNCHER"
fi

if [ -n "$ENV_REMOVAL" ]; then
    remove_dir "$ENV_REMOVAL"
fi
if [ "$KEEP_PIXI_ENVS" = "0" ] && [ -n "$CREATED_PIXI_ENV_DIR" ] &&
    [ "$(trim_trailing_slashes "$PIXI_ENV_DIR")" = "$(trim_trailing_slashes "$CREATED_PIXI_ENV_DIR")" ]; then
    validate_removal_path "$PIXI_ENV_DIR"
    remove_empty_dir "$PIXI_ENV_DIR"
fi
if [ -n "$CACHE_REMOVAL" ]; then
    remove_dir "$CACHE_REMOVAL"
fi

created_dirs=""
if [ -f "$INSTALL_DIR/created-dirs.txt" ]; then
    created_dirs="$(cat "$INSTALL_DIR/created-dirs.txt")"
fi
created_profiles=""
if [ -f "$INSTALL_DIR/created-profiles.txt" ]; then
    created_profiles="$(cat "$INSTALL_DIR/created-profiles.txt")"
fi

if [ "$REMOVE_CONFIG" = "1" ]; then
    # Loop in this shell, not a pipeline subshell, so `fail` exits the uninstaller.
    while IFS= read -r config_path; do
        if has_symlink_component "$config_path"; then
            fail "Refusing to remove config through a symlink: $config_path"
        fi
        if [ "$config_path" = "$HOME/wgs-extract/config.toml" ]; then
            refuse_symlinked_users_workspace
            if in_unmarked_users_workspace "$config_path"; then
                log "Keeping config in an unmarked users workspace: $config_path"
                continue
            fi
        fi
        remove_file "$config_path"
        remove_empty_users_workspace_marker "$(dirname "$config_path")"
        remove_empty_dir "$(dirname "$config_path")"
    done <<EOF
$(config_paths)
EOF
    # Config parents that only exist because of this install (recorded by install.sh).
    while IFS= read -r created_dir; do
        if [ "$OS_NAME" = "Linux" ] && [ "$created_dir" = "${XDG_CONFIG_HOME:-$HOME/.config}" ] &&
            (validate_removal_path "$created_dir") 2>/dev/null; then
            remove_empty_dir "$created_dir"
        fi
    done <<EOF
$created_dirs
EOF
else
    log "Keeping WGS Extract config.toml."
fi

if [ "$REMOVE_PIXI_SELECTED" = "1" ]; then
    remove_pixi_shell_profile_entries
    remove_pixi_home
else
    log "Keeping Pixi."
fi
if [ "$PIXI_REMOVAL" != "keep" ]; then
    remove_empty_pixi_scaffolding
fi

validate_install_marker
remove_dir "$INSTALL_DIR"

log ""
log "Uninstall complete."
