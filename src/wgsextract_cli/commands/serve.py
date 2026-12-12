"""``wgsextract serve``: the typed API as a local HTTP/JSON server, or as an MCP
server on stdio or streamable HTTP (``--mcp``). See docs/server.md."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.cli.registration.serve import SERVE_ENGINES as SERVE_ENGINES
from wgsextract_cli.cli.registration.serve import register as register
from wgsextract_cli.core.config import (
    get_config_path,
    mygenomes_library,
    settings,
    typed_settings,
)
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.results import json_mode
from wgsextract_cli.core.users_workspace import users_workspace
from wgsextract_cli.core.utils import UsageError, WGSExtractError

if TYPE_CHECKING:
    from wgsextract_cli.server.jobs import JobManager
    from wgsextract_cli.server.operations import PathGuard


MCP_TRANSPORTS = ("stdio", "http")
# Brief retry for state/server/jobs/owner.guard so startup tolerates a
# concurrent CLI migration finishing its short jobs-folder pass.
_OWNER_LOCK_RETRY_SECONDS = 2.0
_GO_STARTUP_TIMEOUT_SECONDS = 15.0


def _is_usable_daemon_binary(candidate: Path, *, is_windows: bool) -> bool:
    if not candidate.is_file():
        return False
    return True if is_windows else os.access(candidate, os.X_OK)


def find_wgsextractd(python_executable: str | Path | None = None) -> Path | None:
    """Locate ``wgsextractd`` in the active Python environment, then explicit PATH dirs."""
    is_windows = sys.platform == "win32"
    binary_name = "wgsextractd.exe" if is_windows else "wgsextractd"
    exe = Path(python_executable or sys.executable)
    base_dirs: list[Path] = [exe.parent]
    with contextlib.suppress(OSError, RuntimeError):
        resolved_parent = exe.resolve().parent
        if resolved_parent not in base_dirs:
            base_dirs.append(resolved_parent)

    candidate_dirs: list[Path] = []
    for base in base_dirs:
        for directory in (
            base,
            base / "Scripts",
            base / "scripts",
            base / "bin",
            base.parent / "Scripts",
            base.parent / "scripts",
            base.parent / "bin",
        ):
            if directory not in candidate_dirs:
                candidate_dirs.append(directory)

    for directory in candidate_dirs:
        candidate = directory / binary_name
        if _is_usable_daemon_binary(candidate, is_windows=is_windows):
            return candidate

    # Search explicit absolute PATH directories for the exact executable name,
    # avoiding shutil.which's implicit CWD lookup and PATHEXT script matching on Windows.
    for raw_dir in os.get_exec_path():
        entry = raw_dir.strip('"') if is_windows else raw_dir
        if not entry or entry == ".":
            continue
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        candidate = directory / binary_name
        if _is_usable_daemon_binary(candidate, is_windows=is_windows):
            return candidate
    return None


def build_go_daemon_command(
    binary: Path,
    *,
    host: str,
    port: int,
    jobs_dir: Path | None,
    library_registry: Path | None,
    config_path: Path,
    allowed_roots: Sequence[Path],
    python_executable: str,
    browse_roots: Sequence[Path] = (),
    mygenomes_root: Path | None = None,
    workspace_dir: Path | None = None,
    max_jobs: int | None = None,
    max_downloads: int | None = None,
    history_min_jobs: int | None = None,
    history_max_bytes: int | None = None,
    allow_destructive: bool = False,
    viewer_files: bool = False,
    mcp: bool = False,
    mcp_allow_jobs: bool = False,
    mcp_discovery_file: Path | None = None,
) -> list[str]:
    """Construct the ``wgsextractd`` argv for ``wgsextract serve --engine go``."""
    cmd = [
        str(binary),
        "--cli-only",
        "--watch-parent-stdin",
        "--host",
        host,
        "--port",
        str(port),
        "--python",
        python_executable,
        "--config-file",
        str(config_path),
    ]
    if workspace_dir is not None:
        cmd.extend(["--workspace-dir", str(workspace_dir)])
    if max_jobs is not None:
        cmd.extend(["--max-jobs", str(max_jobs)])
    if max_downloads is not None:
        cmd.extend(["--max-downloads", str(max_downloads)])
    seen_roots: set[str] = set()
    for root in allowed_roots:
        root_str = str(root)
        if root_str not in seen_roots:
            seen_roots.add(root_str)
            cmd.extend(["--allow", root_str])
    if allow_destructive:
        cmd.append("--allow-destructive")
    if mcp:
        cmd.append("--mcp")
        if mcp_allow_jobs:
            cmd.append("--mcp-allow-jobs")
        if mcp_discovery_file is not None:
            cmd.extend(["--mcp-discovery-file", str(mcp_discovery_file)])
        return cmd

    if jobs_dir is None or library_registry is None:
        raise ValueError("HTTP mode requires jobs_dir and library_registry.")
    cmd.extend(
        [
            "--native-jobs",
            "--jobs-dir",
            str(jobs_dir),
            "--native-library",
            "--library-registry",
            str(library_registry),
        ]
    )
    if history_min_jobs is not None:
        cmd.extend(["--job-history-min-jobs", str(history_min_jobs)])
    if history_max_bytes is not None:
        cmd.extend(["--job-history-max-bytes", str(history_max_bytes)])
    if mygenomes_root is not None:
        cmd.extend(["--mygenomes-dir", str(mygenomes_root)])
    seen_browse: set[str] = set()
    for root in browse_roots:
        root_str = str(root)
        if root_str not in seen_browse:
            seen_browse.add(root_str)
            cmd.extend(["--browse-allow", root_str])
    if viewer_files:
        cmd.append("--viewer-files")
    return cmd


def _explicit_roots(extra: Iterable[str]) -> list[Path]:
    configured = settings.get("server_allowed_paths") or []
    if isinstance(configured, str):
        configured = [configured]
    roots = [Path(os.path.expanduser(root)) for root in (*extra, *configured)]
    for root in roots:
        if is_network_path(str(root)):
            raise UsageError(
                "Allowed folders must be local paths, not network or device paths."
            )
        if not root.is_dir():
            raise UsageError(f"Allowed folder {root} doesn't exist.")
    return roots


def _configured_mygenomes_root() -> Path | None:
    """The configured My Genomes folder when it is a valid local workspace root."""
    value = mygenomes_library()
    if not value:
        return None
    root = Path(os.path.expanduser(str(value)))
    if is_network_path(str(root)):
        return None
    workspace = users_workspace()
    if root.is_dir() or (workspace and _uncreated_workspace_root(root, workspace)):
        return root
    return None


def _configured_roots() -> list[Path]:
    """Data folders that operations can use, but that clients can't browse."""
    configured_roots = {
        "mygenomes_library": mygenomes_library(),
        "reference_library": settings.get("reference_library"),
        "reference_genome_library": settings.get("reference_genome_library"),
        "output_directory": settings.get("output_directory"),
    }
    roots: list[Path] = []
    for key, value in configured_roots.items():
        if not value:
            continue
        root = Path(os.path.expanduser(str(value)))
        if is_network_path(str(root)):
            continue
        workspace = None
        if key == "mygenomes_library":
            workspace = users_workspace()
        elif key in {"reference_library", "reference_genome_library"}:
            workspace = get_config_path().parent
        if root.is_dir() or (workspace and _uncreated_workspace_root(root, workspace)):
            roots.append(root)
        else:
            logging.warning(f"Not allowing {key} {root}: it doesn't exist.")
    return roots


def _uncreated_workspace_root(root: Path, workspace: Path) -> bool:
    # A fresh workspace can create these explicitly without restarting the server.
    # Don't authorize a missing external mount or allow the whole workspace.
    if not root.is_absolute() or not root.is_relative_to(workspace):
        return False
    try:
        workspace = workspace.resolve(strict=True)
        name = root.resolve()
        return (
            name != workspace and name.is_relative_to(workspace) and not root.exists()
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _option_int(
    value: int | None, configured: int, flag: str, low: int, high: int | None = None
) -> int:
    """``flag``'s value, else the setting, whose range config loading checked."""
    if value is None:
        return configured
    if value < low or (high is not None and value > high):
        raise UsageError(f"{flag} is out of range: {value}.")
    return value


def run(args: argparse.Namespace) -> None:
    try:
        _run(args)
    except WGSExtractError as e:
        # The program waiting for the ready line learns why it won't come.
        if args.ready_json and not json_mode():
            print(json.dumps({"error": {"message": str(e)}}), flush=True)
        raise


def _run(args: argparse.Namespace) -> None:
    from wgsextract_cli.core.last_run import state_directory
    from wgsextract_cli.core.settings_schema import MAX_JOB_HISTORY_VALUE
    from wgsextract_cli.core.workspace_activity import bound_workspace_release
    from wgsextract_cli.server.job_history import JobHistoryPolicy
    from wgsextract_cli.server.jobs import JobManager

    engine = str(getattr(args, "engine", "python") or "python")
    if engine not in SERVE_ENGINES:
        raise UsageError(f"Unknown --engine: {engine!r}. Choose python or go.")
    if args.openapi:
        from wgsextract_cli.server.http_api import openapi_document

        sys.stdout.write(json.dumps(openapi_document(), indent=1) + "\n")
        return
    transport = _mcp_transport(args)
    if args.allow_jobs and not transport:
        raise UsageError("--allow-jobs is for --mcp; HTTP clients may run any job.")
    if transport == "stdio" and (json_mode() or args.ready_json):
        flag = "--json" if json_mode() else "--ready-json"
        raise UsageError(f"--mcp uses stdout for the protocol; drop {flag}.")
    if args.ready_json and json_mode():
        raise UsageError("--ready-json and --json both use stdout; pick one.")
    if engine == "go" and transport == "stdio":
        raise UsageError(
            "--engine go supports MCP over streamable HTTP (--mcp-transport http), "
            "not stdio. Pass --mcp-transport http or use --engine python."
        )
    if transport == "http" and engine == "python":
        from wgsextract_cli.server.mcp_http import require_sdk

        require_sdk()
    configured = typed_settings()
    if transport and (args.listen or args.public_url):
        raise UsageError(
            "--listen and --public-url are for the HTTP/JSON API, not MCP."
        )
    port = _option_int(
        args.port,
        configured.server_mcp_port if transport == "http" else configured.server_port,
        "--port",
        0,
        65535,
    )
    max_jobs = _option_int(args.max_jobs, configured.server_max_jobs, "--max-jobs", 1)
    max_downloads = _option_int(
        args.max_downloads, configured.server_max_downloads, "--max-downloads", 1
    )
    if transport and (
        args.job_history_min_jobs is not None or args.job_history_max_bytes is not None
    ):
        raise UsageError(
            "Job history overrides are for the persistent HTTP/JSON API, not MCP."
        )
    history_policy = JobHistoryPolicy(
        min_jobs=_option_int(
            args.job_history_min_jobs,
            configured.server_job_history_min_jobs,
            "--job-history-min-jobs",
            0,
            MAX_JOB_HISTORY_VALUE,
        ),
        max_bytes=_option_int(
            args.job_history_max_bytes,
            configured.server_job_history_max_bytes,
            "--job-history-max-bytes",
            0,
            MAX_JOB_HISTORY_VALUE,
        ),
    )

    from wgsextract_cli.server.operations import PathGuard

    explicit_roots = _explicit_roots(args.allow)
    mygenomes_root = _configured_mygenomes_root()
    roots = explicit_roots + _configured_roots()
    guard = PathGuard(
        roots,
        allow_destructive=args.allow_destructive,
        catalog_root=mygenomes_root,
    )
    if not guard.roots:
        logging.warning(
            "No folders are allowed, so requests can't name any file. Pass "
            "--allow DIR or set server_allowed_paths in config.toml."
        )
    state = state_directory() / "server"
    discovery = state / ("mcp.json" if transport == "http" else "server.json")
    binary: Path | None = None
    if engine == "go":
        binary = find_wgsextractd()
        if binary is None:
            raise UsageError(
                "wgsextractd binary was not found on PATH or next to this Python "
                "environment. Build or install the daemon wheel with "
                "`python scripts/build_daemon_wheels.py`, or run with "
                "`--engine python`."
            )

    from wgsextract_cli.core.command_migration import ensure_migrated
    from wgsextract_cli.core.execution_context import current
    from wgsextract_cli.core.network_policy import network_mode

    # Read-only MCP sessions must not write to disk (see docs/server.md).
    if not (transport and not args.allow_jobs):
        try:
            ensure_migrated(extra_roots=explicit_roots)
        except Exception as exc:
            logging.warning(
                "Command-name migration failed; continuing startup "
                "(run 'wgsextract mygenomes migrate' to retry): %s",
                exc,
            )

    if engine == "go":
        assert binary is not None
        if transport == "http":
            host = "127.0.0.1"
            listen_port = port
        else:
            from wgsextract_cli.server.listener import Listener, parse_listener

            listen_spec = args.listen or configured.server.listen
            try:
                listener = parse_listener(listen_spec, port)
            except ValueError as e:
                raise UsageError(str(e)) from None
            if args.port is not None:
                listener = Listener(listener.address, port)
            ignore_saved_public_url = (
                args.listen is not None and args.public_url is None
            )
            public_url = (
                args.public_url
                if args.public_url is not None
                else configured.server.public_url
            )
            if listener.loopback and ignore_saved_public_url:
                public_url = None
            if not listener.loopback:
                raise UsageError(
                    "--engine go currently supports loopback listeners only "
                    "(127.0.0.1 or ::1). Use --engine python for non-loopback binds."
                )
            if public_url:
                raise UsageError(
                    "--public-url / server.public_url is not supported on a loopback "
                    "listener or with --engine go. Omit it or use --engine python."
                )
            host = listener.address
            listen_port = listener.port
        _serve_go(
            binary,
            host=host,
            port=listen_port,
            state=_made(state),
            discovery=discovery,
            guard=guard,
            roots=roots,
            browse_roots=explicit_roots,
            mygenomes_root=mygenomes_root,
            max_jobs=max_jobs,
            max_downloads=max_downloads,
            history_min_jobs=history_policy.min_jobs,
            history_max_bytes=history_policy.max_bytes,
            transport=transport,
            allow_jobs=args.allow_jobs,
            allow_destructive=args.allow_destructive,
            viewer_files=configured.server.viewer_files,
            ready_json=args.ready_json,
        )
        return

    # The HTTP server keeps its jobs across restarts. Each MCP session (one per
    # agent conversation, several may run at once) has its own, removed when
    # it ends: the outputs and their manifests stay where the jobs saved them.
    jobs = (
        Path(tempfile.mkdtemp(prefix="mcp-", dir=_made(state)))
        if transport
        else state / "jobs"
    )
    default_outdir = configured.output_directory
    # Resolve the local config default before it becomes a job path field.
    if (
        default_outdir
        and "\0" not in default_outdir
        and not is_network_path(default_outdir)
        and os.path.isabs(default_outdir)
    ):
        default_outdir = os.path.realpath(default_outdir)
    manager = JobManager(
        jobs,
        config_path=get_config_path(),
        max_jobs=max_jobs,
        max_downloads=max_downloads,
        history_policy=history_policy,
        debug=bool(getattr(args, "debug", False)),
        # A read-only MCP session saves nothing, whatever config.toml says.
        card=False
        if transport and not args.allow_jobs
        else getattr(args, "card", None),
        default_outdir=default_outdir,
        # As given: a worker allows a symlinked root as written, as here.
        allowed=roots,
        catalog_root=mygenomes_root,
        network=network_mode(),
        allow_large_download=current().allow_large_download,
        ephemeral=bool(transport),
        remove_discovery=partial(_remove_discovery, discovery)
        if transport != "stdio"
        else None,
        owner_lock_timeout=0.0 if transport else _OWNER_LOCK_RETRY_SECONDS,
    )
    try:
        if transport == "stdio":
            _serve_mcp(manager, guard, allow_jobs=args.allow_jobs)
        elif transport == "http":
            _serve_mcp_http(
                manager,
                guard,
                port,
                discovery,
                allow_jobs=args.allow_jobs,
                ready_json=args.ready_json,
            )
        else:
            _serve_http(
                manager,
                guard,
                port,
                discovery,
                ready_json=args.ready_json,
                browse_guard=PathGuard(explicit_roots),
                mygenomes_root=mygenomes_root,
                listen=args.listen or configured.server.listen,
                explicit_port=args.port is not None,
                public_url=args.public_url
                if args.public_url is not None
                else configured.server.public_url,
                ignore_saved_public_url=args.listen is not None
                and args.public_url is None,
            )
    finally:
        bound_workspace_release(manager.begin_shutdown())
        manager.shutdown()


def _mcp_transport(args: argparse.Namespace) -> str | None:
    """stdio or http for MCP, or None for the HTTP/JSON API."""
    if not (args.mcp or args.mcp_transport):
        return None
    return str(args.mcp_transport or typed_settings().server_mcp_transport)


def _made(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _serve_mcp(manager: JobManager, guard: PathGuard, *, allow_jobs: bool) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.mcp_server import McpServer

    logging.info(
        "WGS Extract MCP server on stdio"
        + (" (jobs allowed)" if allow_jobs else " (read-only queries)")
    )
    server = McpServer(manager, guard, allow_jobs=allow_jobs)

    def serve() -> None:
        # A blocked transport must not hold CPython's global stdin buffer.
        with os.fdopen(os.dup(sys.stdin.fileno()), "rb") as stdin:
            server.serve(stdin)

    try:
        stop.wait_for_io(serve)
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the MCP server.")
        server.shutdown()


def _serve_mcp_http(
    manager: JobManager,
    guard: PathGuard,
    port: int,
    discovery: Path,
    *,
    allow_jobs: bool,
    ready_json: bool,
) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.mcp_http import PATH, listen, serve
    from wgsextract_cli.server.mcp_server import McpTools

    token = secrets.token_urlsafe(32)
    try:
        sock = listen(port)
    except OSError as e:
        raise UsageError(f"Can't listen on 127.0.0.1:{port}: {e}") from None
    url = f"http://127.0.0.1:{sock.getsockname()[1]}{PATH}"
    mode = " (jobs allowed)" if allow_jobs else " (read-only queries)"
    try:
        # Discovery precedes HTTP startup, so protect it from early Ctrl-C too.
        _announce(
            f"WGS Extract MCP server (streamable HTTP) on {url}{mode}",
            url,
            token,
            discovery,
            guard,
            f"Clients send it as 'Authorization: Bearer {token}'.",
            ready_json=ready_json,
        )
        stop.checkpoint()
        serve(McpTools(manager, guard, allow_jobs=allow_jobs), token, sock)
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the MCP server.")
    finally:
        sock.close()


def _serve_http(
    manager: JobManager,
    guard: PathGuard,
    port: int,
    discovery: Path,
    *,
    ready_json: bool,
    browse_guard: PathGuard,
    mygenomes_root: Path | None = None,
    listen: str = "127.0.0.1",
    explicit_port: bool = False,
    public_url: str | None = None,
    ignore_saved_public_url: bool = False,
) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.http_api import Server
    from wgsextract_cli.server.listener import exact_headers, parse_listener

    class SignalAwareServer(Server):
        def service_actions(self) -> None:
            stop.checkpoint()

    token = secrets.token_urlsafe(32)
    try:
        options = typed_settings().server
        listener = parse_listener(listen, port)
        guard.allow_reference_removal = (
            listener.loopback and options.allow_reference_removal
        )
        if listener.loopback and ignore_saved_public_url:
            public_url = None
        if explicit_port:
            from wgsextract_cli.server.listener import Listener

            listener = Listener(listener.address, port)
        server = SignalAwareServer(
            listener.port,
            token,
            manager,
            guard,
            browse_guard=browse_guard,
            mygenomes_root=mygenomes_root,
            listen=listener.address,
            allowed_hosts=exact_headers(options.allowed_hosts, origins=False),
            allowed_origins=exact_headers(options.allowed_origins, origins=True),
            viewer_files=options.viewer_files,
            public_url=public_url,
            max_connections=options.max_connections,
            header_timeout_seconds=options.header_timeout_seconds,
        )
    except ValueError as e:
        raise UsageError(str(e)) from None
    except OSError as e:
        raise UsageError(f"Can't listen on {listen}: {e}") from None
    url = server.url + "/v1"
    try:
        if not server.loopback:
            logging.warning(
                "Listening on %s: exposes the entire authenticated HTTP/JSON API "
                "(jobs, cancellation, logs, lookups%s) to this interface. "
                "HTTP is unencrypted; protect tokens and genome data with an "
                "operator-configured TLS reverse proxy and firewall.",
                server.bind_url,
                ", viewer file bytes" if server.viewer_files else "",
            )
        _announce(
            f"WGS Extract server on {url}",
            url,
            token,
            discovery,
            guard,
            f"Try: curl -H 'Authorization: Bearer {token}' {url}/ops",
            ready_json=ready_json,
            bind_url=server.bind_url if not server.loopback else None,
            client_job_ids=True,
            offline_job_rerun=True,
            guarded_job_rerun=True,
            guarded_public_download=True,
            reference_removal=guard.allow_destructive or guard.allow_reference_removal,
            destructive_allowed=guard.allow_destructive,
            concurrent_job_events=options.max_connections > 1,
        )
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        logging.info("Stopping the server.")
    finally:
        server.server_close()


def _announce(
    title: str,
    url: str,
    token: str,
    discovery: Path,
    guard: PathGuard,
    hint: str,
    *,
    ready_json: bool,
    bind_url: str | None = None,
    client_job_ids: bool = False,
    offline_job_rerun: bool = False,
    guarded_job_rerun: bool = False,
    guarded_public_download: bool = False,
    reference_removal: bool = False,
    destructive_allowed: bool = False,
    concurrent_job_events: bool = False,
) -> None:
    """Save the private discovery file and tell the user (on stderr) and, with
    --ready-json, the program that started the server (on stdout) where the
    server is."""
    from wgsextract_cli.server.jobs import write_private_json

    address: dict[str, str | int | bool] = {
        "url": url,
        "token": token,
        "pid": os.getpid(),
    }
    if client_job_ids:
        address["client_job_ids"] = True
        address["concurrent_job_events"] = concurrent_job_events
    if offline_job_rerun:
        address["offline_job_rerun"] = True
    if guarded_job_rerun:
        address["guarded_job_rerun"] = True
    if guarded_public_download:
        address["guarded_public_download"] = True
    if reference_removal:
        address["reference_removal"] = True
    if destructive_allowed:
        address["destructive_allowed"] = True
    if bind_url is not None:
        address["bind_url"] = bind_url
    write_private_json(discovery, address)
    listen_line = f"Listen interface: {bind_url}\n" if bind_url else ""
    print(
        f"{title}\n"
        f"{listen_line}"
        f"Token: {token}\n"
        f"  (also in {discovery}, readable by you only)\n"
        f"Allowed folders: {', '.join(map(str, guard.roots)) or 'none'}\n"
        f"{hint}\n"
        "Stop with Ctrl-C.",
        file=sys.stderr,
        flush=True,
    )
    if ready_json:
        print(json.dumps(address), flush=True)


def _remove_discovery(discovery: Path, *, expected_pid: int | None = None) -> None:
    """Remove the discovery file unless a newer server has replaced it."""
    target_pid = os.getpid() if expected_pid is None else expected_pid
    try:
        if json.loads(discovery.read_text(encoding="utf-8")).get("pid") == target_pid:
            discovery.unlink()
    except (OSError, ValueError):
        pass


def _attach_windows_kill_on_close_job(
    proc: subprocess.Popen[bytes],
) -> Callable[[], None]:
    """Attach ``proc`` to a Windows KILL_ON_JOB_CLOSE Job Object so forced parent death
    terminates the daemon and any descendants immediately."""
    if sys.platform != "win32":
        return lambda: None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64) for name in ("r", "w", "o", "rt", "wt", "ot")
        ]

    class _BASIC_LIMIT(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMIT(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMIT),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job_handle = kernel32.CreateJobObjectW(None, None)
    if not job_handle:
        return lambda: None
    info = _EXTENDED_LIMIT()
    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000), JobObjectExtendedLimitInformation (9)
    info.BasicLimitInformation.LimitFlags = 0x2000
    ok = kernel32.SetInformationJobObject(
        wintypes.HANDLE(job_handle),
        9,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    proc_handle = getattr(proc, "_handle", None)
    if (
        not ok
        or proc_handle is None
        or not kernel32.AssignProcessToJobObject(
            wintypes.HANDLE(job_handle), wintypes.HANDLE(int(proc_handle))
        )
    ):
        kernel32.CloseHandle(wintypes.HANDLE(job_handle))
        return lambda: None

    closed = False

    def close() -> None:
        nonlocal closed
        if not closed:
            closed = True
            kernel32.CloseHandle(wintypes.HANDLE(job_handle))

    return close


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None:
        with contextlib.suppress(OSError):
            proc.stdin.close()
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)


def _wait_for_port_file(
    port_file: Path,
    proc: subprocess.Popen[bytes],
    *,
    timeout: float = _GO_STARTUP_TIMEOUT_SECONDS,
) -> int:
    from wgsextract_cli.core import stop

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stop.checkpoint()
        rc = proc.poll()
        if rc is not None:
            raise UsageError(f"wgsextractd exited during startup (status {rc}).")
        with contextlib.suppress(OSError, ValueError):
            parsed = int(port_file.read_text(encoding="utf-8").strip())
            if 0 < parsed <= 65535:
                return parsed
        time.sleep(0.025)
    raise UsageError("Timed out waiting for wgsextractd to report its listen port.")


def _read_validated_mcp_discovery(
    private_discovery: Path, *, expected_pid: int, expected_port: int
) -> tuple[str, str]:
    try:
        raw = json.loads(private_discovery.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(
            f"wgsextractd did not write MCP discovery file {private_discovery}: {exc}"
        ) from None
    expected_url = f"http://127.0.0.1:{expected_port}/mcp"
    if (
        not isinstance(raw, dict)
        or raw.get("pid") != expected_pid
        or raw.get("url") != expected_url
        or not isinstance(raw.get("token"), str)
        or len(raw["token"]) < 32
    ):
        raise UsageError(
            "wgsextractd wrote an invalid or mismatched MCP discovery record."
        )
    return expected_url, raw["token"]


def _serve_go(
    binary: Path,
    *,
    host: str,
    port: int,
    state: Path,
    discovery: Path,
    guard: PathGuard,
    roots: list[Path],
    browse_roots: list[Path],
    mygenomes_root: Path | None,
    max_jobs: int,
    max_downloads: int,
    history_min_jobs: int,
    history_max_bytes: int,
    transport: str | None,
    allow_jobs: bool,
    allow_destructive: bool,
    viewer_files: bool,
    ready_json: bool,
) -> None:
    from wgsextract_cli.core import stop
    from wgsextract_cli.server.jobs import write_private_json

    token = secrets.token_urlsafe(32)
    is_mcp = transport == "http"
    with tempfile.TemporaryDirectory(prefix="wgsextractd-port-", dir=state) as tmpdir:
        port_file = Path(tmpdir) / "backend.port"
        private_mcp_discovery = Path(tmpdir) / "mcp.json" if is_mcp else None
        cmd = build_go_daemon_command(
            binary,
            host=host,
            port=port,
            jobs_dir=None if is_mcp else state / "jobs",
            library_registry=None if is_mcp else state / "library.json",
            config_path=get_config_path(),
            allowed_roots=roots,
            browse_roots=browse_roots,
            python_executable=sys.executable,
            mygenomes_root=None if is_mcp else mygenomes_root,
            workspace_dir=users_workspace(),
            max_jobs=max_jobs,
            max_downloads=max_downloads,
            history_min_jobs=None if is_mcp else history_min_jobs,
            history_max_bytes=None if is_mcp else history_max_bytes,
            allow_destructive=allow_destructive,
            viewer_files=False if is_mcp else viewer_files,
            mcp=is_mcp,
            mcp_allow_jobs=allow_jobs,
            mcp_discovery_file=private_mcp_discovery,
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL if ready_json else None,
                env={
                    **os.environ,
                    "GFC_API_TOKEN": token,
                    "GFC_PORT_FILE": str(port_file),
                },
            )
        except OSError as exc:
            raise UsageError(f"Could not start {binary}: {exc}") from None

        close_job_object = _attach_windows_kill_on_close_job(proc)
        owns_discovery = False
        try:
            bound_port = _wait_for_port_file(port_file, proc)
            if is_mcp:
                assert private_mcp_discovery is not None
                mcp_url, mcp_token = _read_validated_mcp_discovery(
                    private_mcp_discovery,
                    expected_pid=proc.pid,
                    expected_port=bound_port,
                )
                published: dict[str, str | int] = {
                    "url": mcp_url,
                    "token": mcp_token,
                    "pid": os.getpid(),
                }
                owns_discovery = True
                write_private_json(discovery, published)
                mode = " (jobs allowed)" if allow_jobs else " (read-only queries)"
                print(
                    f"WGS Extract MCP server (streamable HTTP, Go engine) on {mcp_url}{mode}\n"
                    f"Token: {mcp_token}\n"
                    f"  (also in {discovery}, readable by you only)\n"
                    f"Allowed folders: {', '.join(map(str, guard.roots)) or 'none'}\n"
                    f"Clients send it as 'Authorization: Bearer {mcp_token}'.\n"
                    "Stop with Ctrl-C.",
                    file=sys.stderr,
                    flush=True,
                )
                if ready_json:
                    print(json.dumps(published), flush=True)
            else:
                host_url = f"[{host}]" if ":" in host else host
                url = f"http://{host_url}:{bound_port}/v1"
                owns_discovery = True
                _announce(
                    f"WGS Extract server (Go engine) on {url}",
                    url,
                    token,
                    discovery,
                    guard,
                    f"Try: curl -H 'Authorization: Bearer {token}' {url}/ops",
                    ready_json=ready_json,
                    client_job_ids=True,
                    offline_job_rerun=False,
                    guarded_job_rerun=False,
                    guarded_public_download=False,
                    reference_removal=False,
                    destructive_allowed=allow_destructive,
                    concurrent_job_events=True,
                )

            while True:
                try:
                    rc = proc.wait(timeout=0.05)
                    break
                except subprocess.TimeoutExpired:
                    stop.checkpoint()
        except (KeyboardInterrupt, SystemExit):
            logging.info(
                "Stopping the MCP server." if is_mcp else "Stopping the server."
            )
            _terminate_process(proc)
            return
        finally:
            _terminate_process(proc)
            close_job_object()
            if owns_discovery:
                _remove_discovery(discovery)

        if rc != 0:
            raise SystemExit(rc)
