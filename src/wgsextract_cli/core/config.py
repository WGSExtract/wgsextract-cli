from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast, overload

from wgsextract_cli.core._context_state import (
    PROCESS_CONFIG,
    ConfigState,
)
from wgsextract_cli.core._context_state import (
    active_config_state as _state,
)
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.workspace_activity import relocated_config_path, workspace_use

if TYPE_CHECKING:
    from wgsextract_cli.core.settings_schema import Settings

APP_NAME = "wgsextract"
APP_AUTHOR = "theontho"
T = TypeVar("T")
_warned_unknown_keys: set[tuple[str, str]] = set()


def _normalize_path_setting(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value.expanduser())
    if isinstance(value, str):
        from wgsextract_cli.core.paths import expand_path

        return expand_path(value)
    return value


def normalize_config_paths(config: dict[str, Any]) -> dict[str, Any]:
    from wgsextract_cli.core.settings_schema import (
        DEV_PATH_SETTINGS,
        DEV_TABLE,
        PATH_SETTINGS,
        STORAGE_PATH_SETTINGS,
    )

    for key in PATH_SETTINGS:
        if key in config:
            config[key] = _normalize_path_setting(config[key])
    dev = config.get(DEV_TABLE)
    if isinstance(dev, dict):
        for key in DEV_PATH_SETTINGS & dev.keys():
            dev[key] = _normalize_path_setting(dev[key])
    storage = config.get("storage")
    if isinstance(storage, dict):
        for key in STORAGE_PATH_SETTINGS & storage.keys():
            storage[key] = _normalize_path_setting(storage[key])
    return config


CONFIG_ALIASES = {
    "input": "input_path",
    "outdir": "output_directory",
    "ref": "reference_fasta",
    "reflib": "reference_library",
    "dataset_library": "mygenomes_library",
    "genome_library": "mygenomes_library",
    "genomes": "mygenomes_library",
    "threads": "cpu_threads",
    "memory": "memory_limit",
    "haplogrep_path": "haplogrep_executable",
    "haplocheck_path": "haplocheck_executable",
    "jar_dir": "jar_directory",
    "vep_cache": "vep_cache_directory",
    "input_vcf": "default_input_vcf",
    "mother_vcf": "mother_vcf_path",
    "father_vcf": "father_vcf_path",
}


# Removed Windows runtimes and external Yleaf settings from older installers.
# Tools now run from Pixi; Y-DNA analysis is native. Drop these on config reads.
LEGACY_SETTINGS = {
    "tool_runtime",
    "runtime",
    "runtime_directory",
    "runtime_dir",
    "pacman_ucrt64_bin",
    "pacman_bin",
    "yleaf_path",
    "yleaf_executable",
}


def _validate_config_types(
    config: Mapping[str, Any],
    config_path: Path,
    *,
    allow_invalid_threads: bool = False,
) -> None:
    from wgsextract_cli.core.settings_schema import (
        DEV_SETTINGS,
        DEV_TABLE,
        MOVED_TO_DEV,
        REMOTE_ACCESS_SETTINGS,
        SERVER_SETTINGS,
        SETTINGS,
        STORAGE_SETTINGS,
        InvalidSetting,
        check_values,
    )

    for table, schema in (
        ("server", SERVER_SETTINGS),
        ("storage", STORAGE_SETTINGS),
        ("remote_access", REMOTE_ACCESS_SETTINGS),
    ):
        values = config.get(table, {})
        if not isinstance(values, Mapping):
            raise WGSExtractError(f"Invalid [{table}] table in {config_path}.")
        try:
            list(check_values(values, schema))
        except InvalidSetting as error:
            raise WGSExtractError(
                f"Invalid setting '{table}.{error.key}' in {config_path}: {error}"
            ) from None
    for key, new_key in MOVED_TO_DEV.items():
        if key in config:
            raise WGSExtractError(
                f"Setting {key!r} in {config_path} moved to the [{DEV_TABLE}] "
                f"table: write it as {new_key} = ... under a [{DEV_TABLE}] line "
                "at the end of the file."
            )
    try:
        for _ in check_values(
            config,
            SETTINGS,
            _canonical,
            strict_threads=not allow_invalid_threads,
        ):
            pass
    except InvalidSetting as error:
        canonical = _canonical(error.key)
        alias = f" ({canonical})" if canonical != error.key else ""
        raise WGSExtractError(
            f"Invalid setting {error.key!r}{alias} in {config_path}: {error}"
        ) from None
    dev = config.get(DEV_TABLE)
    if dev is None:
        return
    if not isinstance(dev, Mapping):
        raise WGSExtractError(
            f"Invalid setting {DEV_TABLE!r} in {config_path}: expected a "
            f"[{DEV_TABLE}] table; got {type(dev).__name__}."
        )
    try:
        for _ in check_values(dev, DEV_SETTINGS):
            pass
    except InvalidSetting as error:
        raise WGSExtractError(
            f"Invalid setting '{DEV_TABLE}.{error.key}' in {config_path}: {error}"
        ) from None


def _canonical(key: str) -> str:
    return CONFIG_ALIASES.get(key, key)


def _warn_unknown(keys: Iterable[str], known: Iterable[str], where: str) -> None:
    keys = sorted(keys)
    if not keys:
        return
    import logging
    from difflib import get_close_matches

    candidates = list(known)
    for key in keys:
        identity = (where, key)
        if identity in _warned_unknown_keys:
            continue
        _warned_unknown_keys.add(identity)
        matches = get_close_matches(key, candidates, n=1)
        hint = f" Did you mean {matches[0]!r}?" if matches else ""
        logging.warning(f"Unknown setting {key!r} in {where}.{hint}")


def get_config_dir() -> Path:
    """Get the standard user configuration directory for this app."""
    from wgsextract_cli.core.paths import windows_local_app_dir

    if directory := windows_local_app_dir(APP_NAME, APP_AUTHOR):
        return directory
    from platformdirs import user_config_dir

    return Path(user_config_dir(APP_NAME, APP_AUTHOR))


# The process's configuration: what the CLI's --config selects and library
# calls use unless they run inside ``scoped_config``.
_PROCESS_CONFIG = PROCESS_CONFIG
# Held while a configuration's path is chosen or its settings are loaded, so a
# load publishes the settings of the path it read, never another's.
_load_lock = threading.RLock()


def _resolve(path: str | os.PathLike[str] | None) -> Path | None:
    return relocated_config_path(Path(path).expanduser().resolve()) if path else None


def _resolve_workspace_dir(
    workspace_dir: str | os.PathLike[str] | None,
) -> Path | None:
    return Path(workspace_dir).expanduser().resolve() if workspace_dir else None


def set_config_path(
    path: str | os.PathLike[str] | None,
    *,
    workspace_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Use this config.toml instead of the per-user one (None restores default
    layered discovery, optionally anchored at ``workspace_dir``)."""
    with _load_lock:
        resolved = _resolve(path)
        state = _state()
        state.path = resolved
        state.workspace_dir = (
            None if resolved is not None else _resolve_workspace_dir(workspace_dir)
        )


def config_args(*, keep_awake: bool | None = None) -> list[str]:
    """What a wgsextract subprocess inherits: the config file, the sleep
    override, temporary and working-copy options, and the folders it may read
    (a server job's), without changing default argv."""
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.execution_context import current

    selected = _state().path
    args = ["--config", str(selected)] if selected else []
    context = current()
    if context.network_mode is not None:
        args += ["--network", context.network_mode]
    if context.allow_large_download:
        args.append("--allow-large-download")
    if not context.accession_names:
        args.append("--no-accession-names")
    if keep_awake or (keep_awake is False and settings.get("keep_awake", False)):
        args.append("--keep-awake" if keep_awake else "--no-keep-awake")
    # An internal step's card would describe the step; its caller writes its own.
    if settings.get("result_card", False):
        args.append("--no-card")
    wc_mod = sys.modules.get(f"{__package__}.working_copies")
    patched_wc_args = getattr(wc_mod, "working_copy_args", None)
    if callable(patched_wc_args):
        wc_args: list[str] = list(patched_wc_args())
    else:
        from wgsextract_cli.core.working_copy_options import working_copy_args

        wc_args = working_copy_args()

    temp_mod = sys.modules.get(f"{__package__}.temp_directory")
    configured_tmp_fn = getattr(temp_mod, "configured_temp_directory", None)
    if callable(configured_tmp_fn):
        raw_temporary = configured_tmp_fn()
        temporary = str(raw_temporary) if raw_temporary else None
    else:
        from wgsextract_cli.core.paths import absolute_path, expand_path

        configured = settings.get("temp_directory")
        temporary = (
            str(absolute_path(expand_path(str(configured)))) if configured else None
        )
    if temporary:
        args += ["--tmp-dir", temporary]
    return args + wc_args + read_scope.child_args()


def legacy_config_paths() -> list[Path]:
    """Where config.toml was kept before it moved to the users workspace."""
    paths = [get_config_dir() / "config.toml"]
    if sys.platform == "darwin":
        paths.insert(0, Path.home() / ".config" / APP_NAME / "config.toml")
    return paths


def active_legacy_config_path() -> Path | None:
    """Return the single active legacy config file, if one exists.

    On platforms with multiple legacy candidates (macOS checks
    ``~/.config/wgsextract/config.toml`` before Application Support), only the
    highest-precedence existing candidate is active; an inactive fallback file
    is never loaded.
    """
    for legacy in legacy_config_paths():
        if legacy.is_file():
            return legacy
    return None


def workspace_config_path() -> Path:
    """config.toml in the active users workspace (or scoped workspace_dir)."""
    ws_override = _state().workspace_dir
    if ws_override is not None:
        return ws_override / "config.toml"
    from wgsextract_cli.core.users_workspace import users_workspace

    return users_workspace() / "config.toml"


def default_config_path() -> Path:
    """Primary config.toml path (and where ``save_config`` writes by default):
    the users workspace config when it exists or when no legacy config exists,
    otherwise the active legacy config for an older install."""
    workspace_config = workspace_config_path()
    if workspace_config.is_file():
        return workspace_config
    if legacy := active_legacy_config_path():
        return legacy
    return workspace_config


def explicit_config_path() -> Path | None:
    """Return the explicitly selected ``--config`` path, or None when using
    default layered discovery."""
    return _state().path


def get_config_path() -> Path:
    """Get the path to the config.toml file."""
    selected = _state().path
    return selected if selected is not None else default_config_path()


def _machine_config_path() -> Path | None:
    """Path to a machine-wide install's config.toml, if one is installed."""
    # Not core.runtime: this runs on every start, even --version (#1506).
    from wgsextract_cli.core.install_record import machine_install

    install = machine_install()
    return install.config_path if install else None


def config_layer_paths() -> list[Path]:
    """Ordered config files from lowest to highest precedence.

    When an explicit ``--config`` path is selected, only that file is read.
    Otherwise, machine-wide defaults (when installed) sit beneath the single
    active legacy per-user config file (if any), which sits beneath the
    users-workspace config.
    """
    selected = _state().path
    if selected is not None:
        return [selected]

    primary = get_config_path()
    layers: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            layers.append(path)

    machine_path = _machine_config_path()
    if machine_path is not None and machine_path.is_file():
        _add(machine_path)

    workspace_config = workspace_config_path()
    legacy_paths = legacy_config_paths()
    standard_targets = {
        workspace_config.resolve(),
        *(path.resolve() for path in legacy_paths),
    }
    if primary.resolve() in standard_targets:
        legacy = active_legacy_config_path()
        if legacy is not None and legacy.resolve() != primary.resolve():
            _add(legacy)

    if primary.is_file() or not layers:
        _add(primary)
    return layers


def read_toml(path: Path) -> dict[str, Any]:
    """Parse a TOML file, accepting the UTF-8 byte-order mark Windows editors add."""
    return _read_toml(path, settings_errors=False)


def _read_toml(path: Path, *, settings_errors: bool) -> dict[str, Any]:
    data = path.read_bytes()
    if not data:
        return {}
    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    try:
        return tomllib.loads(data.decode("utf-8-sig"))
    except tomllib.TOMLDecodeError as e:
        if not settings_errors:
            raise
        raise WGSExtractError(f"Invalid TOML in {path}: {e}") from e
    except UnicodeDecodeError as e:
        if not settings_errors:
            raise
        raise WGSExtractError(f"Invalid UTF-8 in {path} at byte {e.start + 1}") from e


def _record_origins(
    origins: dict[str, Path],
    mapping: Mapping[str, Any],
    layer_path: Path,
    prefix: str = "",
) -> None:
    """Record ``layer_path`` for each key and nested mapping key in ``mapping``."""
    for key, value in mapping.items():
        dotted = f"{prefix}.{key}" if prefix else key
        origins[dotted] = layer_path
        if isinstance(value, Mapping):
            _record_origins(origins, value, layer_path, dotted)


def load_config_with_origins() -> tuple[dict[str, Any], dict[str, Path]]:
    """Load effective settings along with the config file that supplied each key.

    Nested mapping entries are keyed by their dotted path (e.g.
    ``"storage.working_copies"``, ``"y_trees.mytree.tree"``). Later layers
    override earlier layers recursively key-by-key.
    """
    merged: dict[str, Any] = {}
    origins: dict[str, Path] = {}
    for layer_path in config_layer_paths():
        layer = _settings_file(layer_path)
        if not layer:
            continue
        merged = _layered(merged, layer)
        _record_origins(origins, layer, layer_path)
    return merged, origins


def load_config() -> dict[str, Any]:
    """Load effective configuration across active config layers."""
    return load_config_with_origins()[0]


def setting_origins() -> dict[str, Path]:
    """Return the config file that supplied each effective setting."""
    with _load_lock:
        state = _state()
        if state.loaded:
            return dict(state.origins)
    return load_config_with_origins()[1]


def _machine_defaults() -> dict[str, Any]:
    """A machine-wide install's config.toml (in its shared data folder): the
    defaults every user's own config.toml overrides. ``save_config`` never
    writes it; the install does."""
    machine_path = _machine_config_path()
    return _settings_file(machine_path) if machine_path else {}


def _layered(defaults: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """``config`` over ``defaults``, recursively merging nested tables."""
    if not defaults:
        return dict(config)
    merged = {**defaults, **config}
    for key, value in defaults.items():
        overlay = config.get(key)
        if isinstance(value, dict) and isinstance(overlay, dict):
            merged[key] = _layered(value, overlay)
    return merged


def _settings_file(config_path: Path) -> dict[str, Any]:
    """One config.toml's settings, checked, with old names mapped to new."""
    config = {}
    if config_path.exists():
        try:
            config = _read_toml(config_path, settings_errors=True)
        except OSError as e:
            import logging

            logging.warning(f"Ignoring unreadable config {config_path}: {e}")
    if not config:
        return config

    from wgsextract_cli.core.settings_schema import (
        DEV_SETTINGS,
        DEV_TABLE,
        MOVED_TO_DEV,
        REMOTE_ACCESS_SETTINGS,
        SERVER_SETTINGS,
        SETTINGS,
        STORAGE_SETTINGS,
    )

    for legacy_key in LEGACY_SETTINGS & config.keys():
        import logging

        logging.debug(f"Ignoring obsolete setting {legacy_key!r} in {config_path}")
        del config[legacy_key]

    for old_key, new_key in CONFIG_ALIASES.items():
        if old_key in config and new_key not in config:
            config[new_key] = config[old_key]

    _warn_unknown(
        config.keys()
        - SETTINGS.keys()
        - CONFIG_ALIASES.keys()
        - MOVED_TO_DEV.keys()
        - {DEV_TABLE, "server", "storage", "remote_access"},
        [*SETTINGS, *CONFIG_ALIASES],
        str(config_path),
    )
    dev = config.get(DEV_TABLE)
    for table, schema in (
        ("server", SERVER_SETTINGS),
        ("storage", STORAGE_SETTINGS),
        ("remote_access", REMOTE_ACCESS_SETTINGS),
    ):
        values = config.get(table)
        if isinstance(values, dict):
            _warn_unknown(
                values.keys() - schema.keys(),
                schema,
                f"the [{table}] table of {config_path}",
            )
    if isinstance(dev, dict):
        _warn_unknown(
            dev.keys() - DEV_SETTINGS.keys(),
            DEV_SETTINGS,
            f"the [{DEV_TABLE}] table of {config_path}",
        )

    _validate_config_types(config, config_path, allow_invalid_threads=True)
    return normalize_config_paths(config)


class _Settings(MutableMapping[str, Any]):
    """The running operation's settings (config.toml's top level): those of
    its ``scoped_config``, else the process's."""

    def __getitem__(self, key: str) -> Any:
        return _state().values[key]

    def __setitem__(self, key: str, value: Any) -> None:
        _state().values[key] = value

    def __delitem__(self, key: str) -> None:
        del _state().values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(_state().values)

    def __len__(self) -> int:
        return len(_state().values)

    def copy(self) -> dict[str, Any]:
        return dict(_state().values)

    def __repr__(self) -> str:
        return repr(_state().values)


# main selects --config before loading; importers share this stable view.
settings: MutableMapping[str, Any] = _Settings()


def reload_settings() -> None:
    """Re-load configuration from disk and drop results derived from it."""
    _load()
    # There is nothing to invalidate in a subsystem we haven't used yet.
    # Guard against partial import of core.dependencies (clear_tool_caches is
    # defined above _cached_host_fallback) and still invalidate an already
    # loaded core.remote_input whenever clear_tool_caches did not run.
    cleared_via_dependencies = False
    if (deps_mod := sys.modules.get(f"{__package__}.dependencies")) is not None:
        clear_tool_caches = getattr(deps_mod, "clear_tool_caches", None)
        if callable(clear_tool_caches) and hasattr(deps_mod, "_cached_host_fallback"):
            clear_tool_caches()
            cleared_via_dependencies = True
    if (
        not cleared_via_dependencies
        and (remote_mod := sys.modules.get(f"{__package__}.remote_input")) is not None
    ):
        clear_remote_input = getattr(remote_mod, "clear_remote_input_cache", None)
        if callable(clear_remote_input):
            clear_remote_input()


def _load() -> None:
    """Load the running operation's config.toml into its settings."""
    with _load_lock:
        state = _state()
        values, origins = load_config_with_origins()
        state.values = values
        state.origins = origins
        state.loaded = True


def ensure_settings_loaded() -> None:
    """Load config.toml for library use, unless the host application already
    loaded settings or filled them itself."""
    with _load_lock:
        state = _state()
        if not state.loaded and not state.values:
            reload_settings()


def snapshot_config() -> ConfigState:
    """A copy of the running operation's configuration, loaded first if
    nothing was, that later changes to it (``use_config``,
    ``reload_settings``) leave alone."""
    with _load_lock:
        ensure_settings_loaded()
        state = _state()
        return ConfigState(
            path=state.path,
            values=dict(state.values),
            loaded=True,
            origins=dict(state.origins),
            workspace_dir=state.workspace_dir,
        )


def select_process_config(
    path: str | os.PathLike[str] | None,
    *,
    workspace_dir: str | os.PathLike[str] | None = None,
) -> None:
    """Select and load the process's config.toml (the user's when None,
    optionally using ``workspace_dir`` as the top discovery workspace), even
    from inside a ``scoped_config`` or a call running on its own snapshot."""
    from wgsextract_cli.core.execution_context import bound

    with _load_lock, bound(config=None):
        set_config_path(path, workspace_dir=workspace_dir)
        reload_settings()


@contextmanager
def scoped_config(
    path: str | os.PathLike[str] | None = None,
    *,
    workspace_dir: str | os.PathLike[str] | None = None,
) -> Iterator[None]:
    """Run the block, and the worker threads it starts, with settings read
    from ``path`` (default layered discovery when None, optionally anchored at
    ``workspace_dir``), leaving the process's and other threads' settings
    alone. Raises ``WGSExtractError`` for an invalid file."""
    from wgsextract_cli.core.execution_context import bound

    resolved = _resolve(path)
    resolved_ws = (
        None if resolved is not None else _resolve_workspace_dir(workspace_dir)
    )
    with bound(config=ConfigState(path=resolved, workspace_dir=resolved_ws)):
        _load()
        yield


def typed_settings() -> Settings:
    """The loaded settings, checked, with defaults for those not set: typed
    attribute access (``typed_settings().cpu_threads``)."""
    return settings_from(settings)


def settings_from(values: Mapping[str, object]) -> Settings:
    """``values`` (config.toml's top level) as Settings. An alias counts only
    when its setting isn't given; an invalid cpu_threads reads as auto, which
    the parser warns about."""
    from wgsextract_cli.core.settings_schema import (
        DEV_SETTINGS,
        DEV_TABLE,
        REMOTE_ACCESS_SETTINGS,
        SERVER_SETTINGS,
        SETTINGS,
        STORAGE_SETTINGS,
        DevSettings,
        RemoteAccessSettings,
        ServerSettings,
        Settings,
        StorageSettings,
        check_values,
    )

    source = get_config_path()
    _validate_config_types(values, source, allow_invalid_threads=True)
    given = {
        name: value
        for key, name, value in check_values(
            values, SETTINGS, _canonical, strict_threads=False
        )
        if key == name or name not in values
    }
    dev = values.get(DEV_TABLE)
    dev_values = (
        {name: value for _, name, value in check_values(dev, DEV_SETTINGS)}
        if isinstance(dev, Mapping)
        else {}
    )
    return Settings(
        **cast(dict[str, Any], given),
        dev=DevSettings(**cast(dict[str, Any], dev_values)),
        server=ServerSettings(
            **cast(
                dict[str, Any],
                {
                    name: value
                    for _, name, value in check_values(
                        cast(Mapping[str, object], values.get("server", {})),
                        SERVER_SETTINGS,
                    )
                },
            )
        ),
        storage=StorageSettings(
            **cast(
                dict[str, Any],
                {
                    name: value
                    for _, name, value in check_values(
                        cast(Mapping[str, object], values.get("storage", {})),
                        STORAGE_SETTINGS,
                    )
                },
            )
        ),
        remote_access=RemoteAccessSettings(
            **cast(
                dict[str, Any],
                {
                    name: value
                    for _, name, value in check_values(
                        cast(Mapping[str, object], values.get("remote_access", {})),
                        REMOTE_ACCESS_SETTINGS,
                    )
                },
            )
        ),
    )


@contextmanager
def settings_suspended() -> Iterator[None]:
    """Run with no settings, so code sees only its built-in defaults; the
    loaded settings come back afterwards."""
    from wgsextract_cli.core.execution_context import bound

    # Loaded, so ensure_settings_loaded doesn't refill them.
    with bound(config=ConfigState(path=_state().path, loaded=True)):
        yield


def _update_table(
    config: dict[str, Any], updates: object, table_name: str, paths: frozenset[str]
) -> None:
    """Merge ``updates`` into a settings table the way save_config merges
    top-level settings: None or "" clears a key, and None clears the table."""
    if updates is None:
        config.pop(table_name, None)
        return
    if not isinstance(updates, Mapping):
        config[table_name] = updates  # rejected by _validate_config_types
        return
    current = config.get(table_name)
    dev = dict(current) if isinstance(current, Mapping) else {}
    for key, value in updates.items():
        if value is None or value == "":
            dev.pop(key, None)
        elif key in paths:
            dev[key] = _normalize_path_setting(value)
        else:
            dev[key] = value
    if dev:
        config[table_name] = dev
    else:
        config.pop(table_name, None)


def _normalize_config_updates(updates: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve legacy aliases in an update batch so an explicitly supplied
    canonical key always wins over a stale alias regardless of dict order."""
    normalized: dict[str, Any] = {
        key: value for key, value in updates.items() if key not in CONFIG_ALIASES
    }
    for alias, canonical in CONFIG_ALIASES.items():
        if alias in updates and canonical not in normalized:
            normalized[canonical] = updates[alias]
    return normalized


def _apply_config_updates(config: dict[str, Any], updates: dict[str, Any]) -> None:
    """Merge save_config's ``updates`` into the settings read from config.toml."""
    from wgsextract_cli.core.settings_schema import (
        DEV_PATH_SETTINGS,
        DEV_TABLE,
        MOVED_TO_DEV,
        PATH_SETTINGS,
        SETTINGS,
        STORAGE_PATH_SETTINGS,
    )

    for legacy_key in LEGACY_SETTINGS:
        config.pop(legacy_key, None)
    for key, value in _normalize_config_updates(updates).items():
        if key in (DEV_TABLE, "server", "storage", "remote_access"):
            _update_table(
                config,
                value,
                key,
                {DEV_TABLE: DEV_PATH_SETTINGS, "storage": STORAGE_PATH_SETTINGS}.get(
                    key, frozenset()
                ),
            )
            continue
        if key in MOVED_TO_DEV:
            if value is None or value == "":
                config.pop(key, None)
            else:
                config[key] = value  # rejected below, naming its [dev] key
            continue
        if key in LEGACY_SETTINGS:
            config.pop(key, None)
            continue
        canonical_key = _canonical(key)
        if canonical_key in SETTINGS:
            key = canonical_key
            # Aliases are mapped onto the canonical key on load, so a stale alias
            # would resurrect a cleared value or shadow nothing but confuse users.
            for alias, canonical in CONFIG_ALIASES.items():
                if canonical == key:
                    config.pop(alias, None)
            if value is None or value == "":
                config.pop(key, None)
            elif key in PATH_SETTINGS:
                config[key] = _normalize_path_setting(value)
            elif isinstance(value, Path):
                # A caller can disambiguate a name-or-path setting with a Path.
                config[key] = str(value.expanduser())
            else:
                config[key] = value
            continue
        # Preserve unknown keys cleanly instead of silently dropping them.
        if value is None or value == "":
            config.pop(key, None)
        elif isinstance(value, Path):
            config[key] = str(value.expanduser())
        else:
            config[key] = value


@workspace_use()
def save_config(updates: dict[str, Any]) -> None:
    """Save configuration updates to the config.toml file."""
    import tomli_w

    from wgsextract_cli.core._atomic_write import atomic_write
    from wgsextract_cli.core.file_lock import shared_file_lock_at
    from wgsextract_cli.core.users_workspace import claim_users_workspace

    with _load_lock:
        state = _state()
        selected = state.path
        config_path = get_config_path()
    config_path = relocated_config_path(config_path)
    if config_path == workspace_config_path():
        claim_users_workspace(config_path.parent)
    # The app and other commands save this file too: merge into what is there
    # now. Take the workspace lease before the file lock so the target cannot
    # move between resolution and publication, and confirm the lock is still
    # held right before replacing config.toml so a lost lock never publishes
    # stale settings over a concurrent save.
    target = config_path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with shared_file_lock_at(target) as confirm_held:
        current_config = {}
        if target.exists():
            # Refuse to overwrite a config we cannot parse; that would drop the
            # user's other settings.
            current_config = _read_toml(target, settings_errors=True)

        _apply_config_updates(current_config, updates)
        _validate_config_types(current_config, config_path)
        atomic_write(
            target,
            tomli_w.dumps(current_config).encode("utf-8"),
            before_replace=confirm_held,
        )
    with _load_lock:
        if selected is not None and state.path == selected:
            state.path = config_path
        reload_settings()


@overload
def get(key: str) -> object | None: ...


@overload
def get(key: str, default: T) -> object | T: ...


def get(key: str, default: object | None = None) -> object | None:
    """Get a configuration value with an optional default."""
    value: object | None = settings.get(key, default)
    return value


def configured_paths() -> list[object]:
    """Every path setting's value, including [dev] and [storage] (for redaction)."""
    from wgsextract_cli.core.settings_schema import (
        DEV_PATH_SETTINGS,
        DEV_TABLE,
        PATH_SETTINGS,
        STORAGE_PATH_SETTINGS,
    )

    values = [settings.get(key) for key in sorted(PATH_SETTINGS)]
    for table, keys in (
        (DEV_TABLE, DEV_PATH_SETTINGS),
        ("storage", STORAGE_PATH_SETTINGS),
    ):
        section = settings.get(table)
        if isinstance(section, Mapping):
            values.extend(section.get(key) for key in sorted(keys))
    return values


def configured_mygenomes_library() -> str | None:
    """The mygenomes_library setting (one folder per person or sample), also
    read from its older names when a host fills settings itself."""
    for key in ("mygenomes_library", *_aliases_of("mygenomes_library")):
        if key in settings:
            value = settings[key]
            return str(value) if value else None
    return None


def mygenomes_library() -> str:
    """The My Genomes library: config mygenomes_library, else the one an older
    install kept beside its default reference library, else mygenomes/ in the
    users workspace. Lookup never moves a folder containing selected inputs."""
    configured = configured_mygenomes_library()
    if configured:
        return configured
    from wgsextract_cli.core.runtime import repo_root
    from wgsextract_cli.core.users_workspace import (
        default_mygenomes_library,
        existing_mygenomes_library,
    )

    existing = existing_mygenomes_library(repo_root())
    return str(existing or default_mygenomes_library())


def output_directory(inputs: Iterable[object] = ()) -> str | None:
    """config output_directory, else the WGSEv6/ folder beside the primary
    input among ``inputs`` (core/output_location.py); None when neither."""
    configured = settings.get("output_directory")
    if configured:
        return str(configured)
    from wgsextract_cli.core.output_location import default_output_directory

    default = default_output_directory(inputs)
    return str(default) if default else None


def setting_or_default(key: str, inputs: Iterable[object] = ()) -> object | None:
    """``key``'s setting, with the defaults that depend on where things are
    when unset: the output folder (beside the primary input among ``inputs``)
    and the My Genomes library."""
    if key == "output_directory":
        return output_directory(inputs)
    if key == "mygenomes_library":
        return mygenomes_library()
    return settings.get(key)


def _aliases_of(key: str) -> list[str]:
    return [alias for alias, canonical in CONFIG_ALIASES.items() if canonical == key]
