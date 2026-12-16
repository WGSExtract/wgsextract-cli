#!/usr/bin/env python3
"""Local reverse proxy for browser element annotations and multi-agent delivery.

Proxies a local dev server (for example ``wgsextractd`` on ``127.0.0.1:8780``),
injects ``/__dev/annotate.js`` into HTML pages, stores annotations atomically
in a JSONL queue, and delivers prompts to Pi, Claude Code, Codex, or custom
commands. Uses only the Python 3.13 standard library.
"""

from __future__ import annotations

import argparse
import gzip
import http.client
import http.server
import ipaddress
import json
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit, urlunsplit

import tomllib

DEFAULT_LISTEN = "127.0.0.1:8781"
DEFAULT_UPSTREAM = "http://127.0.0.1:8780"
DEFAULT_SINK = "auto"
DEFAULT_CLAUDE_BIN = "claude"
INJECT_TAG = b'<script defer src="/__dev/annotate.js"></script>'
INJECT_MARKER = b"/__dev/annotate.js"
MAX_ANNOTATION_BODY_BYTES = 256 * 1024
MAX_PATCH_BODY_BYTES = 16 * 1024
UPSTREAM_CONNECT_TIMEOUT_SECONDS = 30.0

SINK_CHOICES = (
    "auto",
    "pi-intercom",
    "claude-tmux",
    "claude-print",
    "command",
    "queue",
)

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

VALID_CONFIG_KEYS = frozenset(
    {
        "listen",
        "allow_non_loopback",
        "upstream",
        "repo",
        "queue",
        "sink",
        "pi_intercom_cli",
        "tmux_target",
        "claude_bin",
        "claude_flags",
        "sink_command",
        "ui_script",
    }
)


@dataclass(frozen=True)
class ListenAddress:
    host: str
    port: int
    is_ipv6: bool = False


@dataclass(frozen=True)
class UpstreamTarget:
    scheme: str
    host: str
    port: int
    netloc: str
    origin: str


@dataclass(frozen=True)
class ProxyConfig:
    listen: str = DEFAULT_LISTEN
    allow_non_loopback: bool = False
    upstream: str = DEFAULT_UPSTREAM
    repo: Path = Path(".")
    queue: Path | None = None
    sink: str = DEFAULT_SINK
    pi_intercom_cli: str | None = None
    tmux_target: str | None = None
    claude_bin: str = DEFAULT_CLAUDE_BIN
    claude_flags: str = ""
    sink_command: str = ""
    ui_script: Path | None = None

    @property
    def resolved_repo(self) -> Path:
        return self.repo.expanduser().resolve()

    @property
    def resolved_queue(self) -> Path:
        if self.queue is not None:
            return self.queue.expanduser().resolve()
        return self.resolved_repo / "out" / "dev-annotations" / "queue.jsonl"

    @property
    def resolved_ui_script(self) -> Path:
        if self.ui_script is not None:
            return self.ui_script.expanduser().resolve()
        return Path(__file__).resolve().with_name("dev_annotate_ui.js")


@dataclass(frozen=True)
class AgentTarget:
    id: str
    name: str
    kind: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DeliveryResult:
    delivered: bool
    target: AgentTarget | None = None
    error: str = ""


class DeliverySink(Protocol):
    name: str

    def discover(self) -> AgentTarget | None: ...

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult: ...


def is_loopback_host(host: str) -> bool:
    """Return True only for localhost or loopback IP addresses."""
    normalized = host.strip().lower()
    if not normalized:
        return False
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def parse_listen_address(
    value: str, *, allow_non_loopback: bool = False
) -> ListenAddress:
    """Parse ``host:port`` or ``[ipv6]:port`` and enforce loopback by default."""
    raw = value.strip()
    if not raw:
        raise ValueError("listen address must not be empty")
    is_ipv6 = False
    if raw.startswith("["):
        closing = raw.find("]")
        if closing == -1 or closing + 2 > len(raw) or raw[closing + 1] != ":":
            raise ValueError(f"invalid IPv6 listen address {value!r}")
        host = raw[1:closing]
        port_text = raw[closing + 2 :]
        is_ipv6 = True
    else:
        host, sep, port_text = raw.rpartition(":")
        if not sep:
            raise ValueError(f"listen address must be host:port, got {value!r}")
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ValueError(f"invalid listen port in {value!r}") from exc
    if not (0 <= port <= 65535):
        raise ValueError(f"listen port out of range: {port}")
    if not is_ipv6:
        try:
            is_ipv6 = ipaddress.ip_address(host).version == 6
        except ValueError:
            is_ipv6 = False
    if not is_loopback_host(host) and not allow_non_loopback:
        raise ValueError(
            f"refusing to bind non-loopback address {value!r}; "
            "pass --allow-non-loopback to override"
        )
    return ListenAddress(host=host, port=port, is_ipv6=is_ipv6)


def parse_upstream_url(value: str) -> UpstreamTarget:
    """Parse and validate an upstream HTTP(S) base URL."""
    parsed = urlsplit(value.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"upstream URL must use http or https: {value!r}")
    if not parsed.hostname:
        raise ValueError(f"upstream URL missing hostname: {value!r}")
    port = parsed.port or (443 if scheme == "https" else 80)
    netloc = parsed.netloc
    return UpstreamTarget(
        scheme=scheme,
        host=parsed.hostname,
        port=port,
        netloc=netloc,
        origin=f"{scheme}://{netloc}",
    )


def paths_match(candidate: str, repo: Path) -> bool:
    """Compare two filesystem paths after resolving symlinks when possible."""
    text = candidate.strip()
    if not text:
        return False
    try:
        left = Path(text).expanduser().resolve()
    except OSError:
        left = Path(os.path.normpath(text))
    try:
        right = repo.expanduser().resolve()
    except OSError:
        right = Path(os.path.normpath(str(repo)))
    return left == right


def load_toml_config(path: Path) -> dict[str, Any]:
    """Load optional proxy settings from a TOML file."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    section = raw.get("dev_annotate")
    table: Mapping[str, Any] = section if isinstance(section, Mapping) else raw
    unknown = sorted(set(table) - VALID_CONFIG_KEYS)
    if unknown:
        raise ValueError(f"unknown config key(s) in {path}: {', '.join(unknown)}")
    return dict(table)


def _new_annotation_id() -> str:
    return f"ann-{secrets.token_hex(4)}"


def _utc_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_annotation_prompt(item: Mapping[str, Any]) -> str:
    """Format a structured annotation record into a clear agent prompt."""
    item_id = str(item.get("id") or "")
    build = str(item.get("build") or "").strip()
    header = f"UI Annotation [{item_id}] from live dev server"
    if build:
        header += f" ({build})"
    lines = [
        header,
        "",
        "Requested change:",
        str(item.get("note") or "").strip(),
        "",
        f"Page URL: {item.get('url', '')}",
        f"Route: {item.get('pathname', '')}",
        f"Element selector: `{item.get('selector', '')}`",
    ]
    tag = str(item.get("tagName") or "")
    classes = str(item.get("classes") or "")
    role = str(item.get("role") or "")
    aria_label = str(item.get("ariaLabel") or "")
    if tag or classes or role or aria_label:
        lines.append(
            f"Element: <{tag} class={classes!r} role={role!r} "
            f"aria-label={aria_label!r}>"
        )
    text_excerpt = str(item.get("textExcerpt") or "")
    if text_excerpt:
        lines.append(f"Element text: {text_excerpt!r}")
    bbox = item.get("boundingBox")
    viewport = item.get("viewport")
    color_scheme = str(item.get("colorScheme") or "")
    if bbox or viewport:
        lines.append(
            f"Geometry: bbox={json.dumps(bbox or {}, separators=(',', ':'))} "
            f"viewport={json.dumps(viewport or {}, separators=(',', ':'))} "
            f"theme={color_scheme}"
        )
    html_excerpt = str(item.get("htmlExcerpt") or "")
    if html_excerpt:
        lines.append(f"HTML excerpt: `{html_excerpt}`")
    lines.extend(
        [
            "",
            "Please inspect this element/component, implement the requested "
            f"change with tests, and mark annotation `{item_id}` done "
            f"(for example: `python scripts/dev_annotate_proxy.py queue done {item_id}`).",
        ]
    )
    return "\n".join(lines)


class AnnotationStore:
    """Thread-safe JSONL annotation store with atomic temp-file replacement."""

    def __init__(self, queue_path: Path) -> None:
        self.queue_path = queue_path
        self._lock = threading.Lock()

    def _load_unlocked(self) -> list[dict[str, Any]]:
        if not self.queue_path.exists():
            return []
        items: list[dict[str, Any]] = []
        with self.queue_path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    items.append(parsed)
        return items

    def _save_unlocked(self, items: Sequence[Mapping[str, Any]]) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.queue_path.parent,
                prefix=".queue.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                for item in items:
                    tmp_file.write(json.dumps(item, ensure_ascii=False))
                    tmp_file.write("\n")
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, self.queue_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._load_unlocked()

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            for item in self._load_unlocked():
                if item.get("id") == item_id:
                    return dict(item)
        return None

    def add_item(self, item: Mapping[str, Any]) -> dict[str, Any]:
        record = dict(item)
        with self._lock:
            items = self._load_unlocked()
            items.append(record)
            self._save_unlocked(items)
        return record

    def update_item(
        self,
        item_id: str,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        with self._lock:
            items = self._load_unlocked()
            for index, existing in enumerate(items):
                if existing.get("id") == item_id:
                    updated = updater(dict(existing))
                    items[index] = updated
                    self._save_unlocked(items)
                    return dict(updated)
        return None

    def delete_item(self, item_id: str) -> bool:
        with self._lock:
            items = self._load_unlocked()
            remaining = [item for item in items if item.get("id") != item_id]
            if len(remaining) == len(items):
                return False
            self._save_unlocked(remaining)
            return True


def _run_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float = 10.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv),
        cwd=str(cwd) if cwd is not None else None,
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


class PiIntercomSink:
    """Deliver annotations to a live non-worker Pi session via pi-intercom."""

    name = "pi-intercom"

    def __init__(
        self,
        repo: Path,
        *,
        cli_path: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        home_dir: Callable[[], Path] = Path.home,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
    ) -> None:
        self.repo = repo
        self.cli_path = cli_path
        self._which = which
        self._home_dir = home_dir
        self._runner = runner

    def resolve_command(self) -> list[str] | None:
        node_bin = self._which("node") or "node"
        if self.cli_path:
            configured = Path(self.cli_path).expanduser()
            if configured.suffix in {".mjs", ".js"}:
                return [node_bin, str(configured)]
            return [str(configured)]
        on_path = self._which("pi-intercom")
        if on_path:
            return [on_path]
        default_mjs = (
            self._home_dir()
            / ".pi"
            / "agent"
            / "npm"
            / "node_modules"
            / "pi-intercom"
            / "cli.mjs"
        )
        if default_mjs.is_file():
            return [node_bin, str(default_mjs)]
        return None

    def discover(self) -> AgentTarget | None:
        cmd = self.resolve_command()
        if not cmd:
            return None
        try:
            proc = self._runner([*cmd, "list", "--json"], timeout=5.0)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or not payload.get("ok"):
            return None
        sessions = payload.get("sessions")
        if not isinstance(sessions, list):
            return None
        for entry in sessions:
            if not isinstance(entry, dict):
                continue
            session_id = str(entry.get("id") or "")
            session_name = str(entry.get("name") or session_id)
            model = str(entry.get("model") or "")
            status = str(entry.get("status") or "").lower()
            cwd = str(entry.get("cwd") or "")
            if not session_id or not paths_match(cwd, self.repo):
                continue
            if status in {"closed", "dead", "exited", "stopped"}:
                continue
            if model == "pi-intercom-cli":
                continue
            if session_id.startswith(("subagent-worker-", "subagent-reviewer-")):
                continue
            if session_name.startswith("worker:"):
                continue
            return AgentTarget(
                id=session_id,
                name=session_name,
                kind=self.name,
                detail=model or "pi",
            )
        return None

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        cmd = self.resolve_command()
        if not cmd:
            return DeliveryResult(delivered=False, error="pi-intercom CLI not found")
        resolved = target or self.discover()
        if resolved is None:
            return DeliveryResult(
                delivered=False,
                error="No live non-worker Pi session matching repository",
            )
        try:
            proc = self._runner(
                [
                    *cmd,
                    "send",
                    "--to",
                    resolved.id,
                    "--name",
                    "wgsextract-dev-annotate",
                    "--text",
                    prompt,
                    "--json",
                ],
                timeout=10.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return DeliveryResult(
                delivered=False, error=f"pi-intercom send failed: {exc}"
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            return DeliveryResult(
                delivered=False,
                error=f"pi-intercom send exited {proc.returncode}: {detail}".strip(
                    ": "
                ),
            )
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            return DeliveryResult(
                delivered=False,
                error=str(parsed.get("error") or "pi-intercom rejected message"),
            )
        return DeliveryResult(delivered=True, target=resolved)


class ClaudeTmuxSink:
    """Deliver annotations to a live Claude Code tmux pane via load/paste-buffer."""

    name = "claude-tmux"

    def __init__(
        self,
        repo: Path,
        *,
        tmux_target: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
    ) -> None:
        self.repo = repo
        self.tmux_target = tmux_target
        self._which = which
        self._runner = runner

    def discover(self) -> AgentTarget | None:
        tmux_bin = self._which("tmux")
        if not tmux_bin:
            return None
        fmt = (
            "#{pane_id}\t#{session_name}:#{window_index}.#{pane_index}\t"
            "#{pane_current_command}\t#{pane_current_path}\t#{pane_title}"
        )
        if self.tmux_target:
            argv = [tmux_bin, "display-message", "-p", "-t", self.tmux_target, fmt]
        else:
            argv = [tmux_bin, "list-panes", "-a", "-F", fmt]
        try:
            proc = self._runner(argv, timeout=5.0)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        fallback: AgentTarget | None = None
        for raw_line in proc.stdout.splitlines():
            parts = raw_line.split("\t")
            if len(parts) < 4:
                continue
            pane_id = parts[0].strip()
            pane_label = parts[1].strip() or pane_id
            pane_cmd = parts[2].strip()
            pane_path = parts[3].strip()
            pane_title = parts[4].strip() if len(parts) >= 5 else ""
            if not pane_id:
                continue
            if self.tmux_target:
                return AgentTarget(
                    id=pane_id,
                    name=pane_label,
                    kind=self.name,
                    detail=pane_cmd or self.tmux_target,
                )
            if not paths_match(pane_path, self.repo):
                continue
            if "claude" in pane_cmd.lower():
                return AgentTarget(
                    id=pane_id,
                    name=pane_label,
                    kind=self.name,
                    detail=pane_cmd,
                )
            if fallback is None and "claude" in pane_title.lower():
                fallback = AgentTarget(
                    id=pane_id,
                    name=pane_label,
                    kind=self.name,
                    detail=f"{pane_cmd} ({pane_title})".strip(),
                )
        return fallback

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        tmux_bin = self._which("tmux")
        if not tmux_bin:
            return DeliveryResult(delivered=False, error="tmux not found")
        resolved = target or self.discover()
        if resolved is None:
            return DeliveryResult(
                delivered=False,
                error="No live Claude tmux pane matching repository",
            )
        buffer_name = f"wgse-ann-{item.get('id', secrets.token_hex(4))}"
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="wgse-ann-",
                suffix=".txt",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(prompt)
                tmp_file.flush()
            steps = [
                [tmux_bin, "load-buffer", "-b", buffer_name, str(tmp_path)],
                [
                    tmux_bin,
                    "paste-buffer",
                    "-d",
                    "-p",
                    "-b",
                    buffer_name,
                    "-t",
                    resolved.id,
                ],
                [tmux_bin, "send-keys", "-t", resolved.id, "Enter"],
            ]
            for step in steps:
                proc = self._runner(step, timeout=10.0)
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "").strip()
                    return DeliveryResult(
                        delivered=False,
                        error=f"tmux {step[1]} failed: {detail}".strip(": "),
                    )
            return DeliveryResult(delivered=True, target=resolved)
        except (OSError, subprocess.SubprocessError) as exc:
            return DeliveryResult(delivered=False, error=f"tmux delivery failed: {exc}")
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


class ClaudePrintSink:
    """Spawn ``claude -p <prompt>`` asynchronously in the background."""

    name = "claude-print"

    def __init__(
        self,
        repo: Path,
        *,
        claude_bin: str = DEFAULT_CLAUDE_BIN,
        claude_flags: str = "",
        which: Callable[[str], str | None] = shutil.which,
        spawner: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.repo = repo
        self.claude_bin = claude_bin
        self.claude_flags = claude_flags
        self._which = which
        self._spawner = spawner

    def _resolve_binary(self) -> str | None:
        candidate = Path(self.claude_bin).expanduser()
        if candidate.is_file():
            return str(candidate)
        return self._which(self.claude_bin)

    def discover(self) -> AgentTarget | None:
        resolved_bin = self._resolve_binary()
        if not resolved_bin:
            return None
        return AgentTarget(
            id="claude-print",
            name=Path(resolved_bin).name,
            kind=self.name,
            detail=f"background -p in {self.repo.name}",
        )

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        resolved_bin = self._resolve_binary()
        if not resolved_bin:
            return DeliveryResult(
                delivered=False,
                error=f"Claude binary not found: {self.claude_bin}",
            )
        extra_flags = (
            shlex.split(self.claude_flags) if self.claude_flags.strip() else []
        )
        argv = [resolved_bin, *extra_flags, "-p", prompt]
        try:
            proc = self._spawner(
                argv,
                cwd=str(self.repo),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return DeliveryResult(
                delivered=False,
                error=f"failed to launch claude -p: {exc}",
            )
        pid = getattr(proc, "pid", None)
        delivered_target = AgentTarget(
            id=f"pid:{pid}" if pid is not None else "claude-print",
            name=Path(resolved_bin).name,
            kind=self.name,
            detail=f"background -p in {self.repo.name}",
        )
        return DeliveryResult(delivered=True, target=delivered_target)


class CommandSink:
    """Deliver structured JSON + formatted prompt to a custom command on stdin."""

    name = "command"

    def __init__(
        self,
        repo: Path,
        queue_path: Path,
        *,
        sink_command: str,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_subprocess,
    ) -> None:
        self.repo = repo
        self.queue_path = queue_path
        self.sink_command = sink_command
        self._which = which
        self._runner = runner

    def _parse_argv(self) -> list[str]:
        if not self.sink_command.strip():
            return []
        return shlex.split(self.sink_command)

    def discover(self) -> AgentTarget | None:
        argv = self._parse_argv()
        if not argv:
            return None
        executable = argv[0]
        if not Path(executable).expanduser().is_file() and not self._which(executable):
            return None
        return AgentTarget(
            id="command",
            name=Path(executable).name,
            kind=self.name,
            detail=" ".join(argv),
        )

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        argv = self._parse_argv()
        if not argv:
            return DeliveryResult(
                delivered=False,
                error="--sink-command is required when using --sink command",
            )
        payload = json.dumps(
            {
                "item": dict(item),
                "prompt": prompt,
                "repo": str(self.repo),
                "queue": str(self.queue_path),
            },
            ensure_ascii=False,
        )
        try:
            proc = self._runner(
                argv,
                cwd=self.repo,
                input_text=payload,
                timeout=30.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return DeliveryResult(
                delivered=False,
                error=f"sink command failed: {exc}",
            )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            return DeliveryResult(
                delivered=False,
                error=f"sink command exited {proc.returncode}: {detail}".strip(": "),
            )
        resolved = target or AgentTarget(
            id="command",
            name=Path(argv[0]).name,
            kind=self.name,
            detail=" ".join(argv),
        )
        return DeliveryResult(delivered=True, target=resolved)


class QueueSink:
    """Queue-only sink that persists annotations without live delivery."""

    name = "queue"

    def discover(self) -> AgentTarget | None:
        return None

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        return DeliveryResult(delivered=False, error="queue-only sink")


class AutoSink:
    """Auto-discovery sink: tries pi-intercom -> claude-tmux -> queue fallback."""

    name = "auto"

    def __init__(self, sinks: Sequence[DeliverySink]) -> None:
        self.sinks = list(sinks)

    def discover(self) -> AgentTarget | None:
        for sink in self.sinks:
            target = sink.discover()
            if target is not None:
                return target
        return None

    def deliver(
        self,
        item: Mapping[str, Any],
        prompt: str,
        target: AgentTarget | None = None,
    ) -> DeliveryResult:
        for sink in self.sinks:
            found = sink.discover()
            if found is not None:
                return sink.deliver(item, prompt, target=found)
        return DeliveryResult(
            delivered=False,
            error="No live agent target detected; saved to queue",
        )


def build_sink(config: ProxyConfig) -> DeliverySink:
    """Instantiate the configured delivery sink."""
    repo = config.resolved_repo
    if config.sink == "pi-intercom":
        return PiIntercomSink(repo, cli_path=config.pi_intercom_cli)
    if config.sink == "claude-tmux":
        return ClaudeTmuxSink(repo, tmux_target=config.tmux_target)
    if config.sink == "claude-print":
        return ClaudePrintSink(
            repo,
            claude_bin=config.claude_bin,
            claude_flags=config.claude_flags,
        )
    if config.sink == "command":
        if not config.sink_command.strip():
            raise ValueError("--sink command requires --sink-command")
        return CommandSink(
            repo,
            config.resolved_queue,
            sink_command=config.sink_command,
        )
    if config.sink == "queue":
        return QueueSink()
    if config.sink == "auto":
        return AutoSink(
            [
                PiIntercomSink(repo, cli_path=config.pi_intercom_cli),
                ClaudeTmuxSink(repo, tmux_target=config.tmux_target),
            ]
        )
    raise ValueError(f"unsupported sink: {config.sink!r}")


def inject_script_into_html(
    body: bytes, *, content_encoding: str | None = None
) -> tuple[bytes, bool]:
    """Inject the annotation UI script before ``</body>``.

    Returns ``(new_body, encoding_stripped)``. If the body is gzip-compressed,
    it is decompressed, modified, and returned uncompressed with
    ``encoding_stripped=True``. Unrecognized encodings are returned untouched.
    """
    encoding = (content_encoding or "").strip().lower()
    stripped = False
    html_bytes = body
    if encoding == "gzip":
        try:
            html_bytes = gzip.decompress(body)
            stripped = True
        except OSError:
            return body, False
    elif encoding not in {"", "identity"}:
        return body, False

    if INJECT_MARKER not in html_bytes:
        idx = html_bytes.lower().rfind(b"</body>")
        if idx >= 0:
            html_bytes = html_bytes[:idx] + INJECT_TAG + html_bytes[idx:]
    return html_bytes, stripped


def rewrite_location_header(location: str, upstream: UpstreamTarget) -> str:
    """Strip an upstream loopback origin prefix from a redirect Location header."""
    if location.startswith(upstream.origin):
        remainder = location[len(upstream.origin) :]
        if not remainder:
            return "/"
        if remainder.startswith(("/", "?", "#")):
            return remainder
    return location


def _connection_header_tokens(headers: Mapping[str, str]) -> set[str]:
    tokens: set[str] = set()
    for key, value in headers.items():
        if key.lower() == "connection":
            for part in value.split(","):
                cleaned = part.strip().lower()
                if cleaned:
                    tokens.add(cleaned)
    return tokens


def _read_chunked_request_body(rfile: Any) -> bytes:
    chunks: list[bytes] = []
    while True:
        size_line = rfile.readline()
        if not size_line:
            break
        size_text = size_line.split(b";", 1)[0].strip()
        chunk_size = int(size_text, 16)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline()
                if not trailer or trailer in {b"\r\n", b"\n"}:
                    break
            break
        chunks.append(rfile.read(chunk_size))
        rfile.readline()
    return b"".join(chunks)


class DevAnnotateServer(http.server.ThreadingHTTPServer):
    """Threaded HTTP server carrying proxy configuration, store, and sink."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        listen: ListenAddress,
        *,
        config: ProxyConfig,
        upstream: UpstreamTarget,
        store: AnnotationStore,
        sink: DeliverySink,
    ) -> None:
        self.address_family = socket.AF_INET6 if listen.is_ipv6 else socket.AF_INET
        self.config = config
        self.upstream = upstream
        self.store = store
        self.sink = sink
        self.ui_script_path = config.resolved_ui_script
        super().__init__((listen.host, listen.port), DevAnnotateHandler)


class DevAnnotateHandler(http.server.BaseHTTPRequestHandler):
    """Reverse proxy handler with ``/__dev/`` annotation endpoints."""

    protocol_version = "HTTP/1.1"
    server: DevAnnotateServer

    def log_message(self, format: str, *args: object) -> None:
        # Keep proxy output concise and out of stdout (which CLI scripts parse).
        sys.stderr.write(f"[dev-annotate-proxy] {format % args}\n")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str) -> None:
        path = urlsplit(self.path).path
        if path == "/__dev/annotate.js":
            self._handle_ui_script(method)
            return
        if path == "/__dev/annotations":
            self._handle_annotations_collection(method)
            return
        if path.startswith("/__dev/annotations/"):
            item_id = unquote(path[len("/__dev/annotations/") :])
            if not item_id or "/" in item_id:
                self._send_json(404, {"error": "annotation not found"})
                return
            self._handle_annotation_item(method, item_id)
            return
        self._proxy_request(method)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        extra_headers: Sequence[tuple[str, str]] = (),
        send_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)
            self.wfile.flush()

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            encoded,
            content_type="application/json; charset=utf-8",
            extra_headers=(("Cache-Control", "no-store"),),
        )

    def _read_json_body(self, max_bytes: int) -> dict[str, Any] | None:
        length_header = self.headers.get("Content-Length")
        if length_header is not None:
            try:
                length = int(length_header)
            except ValueError:
                return None
            if length < 0 or length > max_bytes:
                return None
            raw = self.rfile.read(length)
        elif "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            raw = _read_chunked_request_body(self.rfile)
            if len(raw) > max_bytes:
                return None
        else:
            raw = b""
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _handle_ui_script(self, method: str) -> None:
        if method not in {"GET", "HEAD"}:
            self._send_json(405, {"error": "method not allowed"})
            return
        try:
            script_bytes = self.server.ui_script_path.read_bytes()
        except OSError:
            self._send_json(500, {"error": "dev_annotate_ui.js unavailable"})
            return
        self._send_bytes(
            200,
            script_bytes,
            content_type="application/javascript; charset=utf-8",
            extra_headers=(("Cache-Control", "no-store"),),
            send_body=(method != "HEAD"),
        )

    def _handle_annotations_collection(self, method: str) -> None:
        if method == "GET":
            items = self.server.store.list_items()
            target = self.server.sink.discover()
            self._send_json(
                200,
                {
                    "sink": self.server.sink.name,
                    "target": target.to_dict() if target is not None else None,
                    "items": items,
                },
            )
            return
        if method == "POST":
            body = self._read_json_body(MAX_ANNOTATION_BODY_BYTES)
            if body is None:
                self._send_json(400, {"error": "invalid JSON payload"})
                return
            note = str(body.get("note") or "").strip()
            if not note:
                self._send_json(400, {"error": "note is required"})
                return
            mode = "todo" if body.get("mode") == "todo" else "execute"
            item: dict[str, Any] = {
                "id": _new_annotation_id(),
                "created_at": _utc_timestamp(),
                "status": "queued",
                "mode": mode,
                "url": str(body.get("url") or ""),
                "pathname": str(body.get("pathname") or ""),
                "pageTitle": str(body.get("pageTitle") or ""),
                "selector": str(body.get("selector") or ""),
                "tagName": str(body.get("tagName") or ""),
                "id_attr": str(body.get("id") or body.get("id_attr") or ""),
                "classes": str(body.get("classes") or ""),
                "role": str(body.get("role") or ""),
                "ariaLabel": str(body.get("ariaLabel") or ""),
                "textExcerpt": str(body.get("textExcerpt") or ""),
                "htmlExcerpt": str(body.get("htmlExcerpt") or ""),
                "boundingBox": body.get("boundingBox")
                if isinstance(body.get("boundingBox"), dict)
                else {},
                "computed": body.get("computed")
                if isinstance(body.get("computed"), dict)
                else {},
                "viewport": body.get("viewport")
                if isinstance(body.get("viewport"), dict)
                else {},
                "colorScheme": str(body.get("colorScheme") or ""),
                "build": str(body.get("build") or ""),
                "note": note,
            }
            persisted = self.server.store.add_item(item)
            delivery_error = ""
            if mode == "execute":
                prompt = format_annotation_prompt(persisted)
                result = self.server.sink.deliver(persisted, prompt)
                if result.delivered and result.target is not None:
                    delivered_target = result.target

                    def _mark_sent(record: dict[str, Any]) -> dict[str, Any]:
                        record["status"] = "sent"
                        record["delivered_to"] = delivered_target.id
                        record["delivered_to_name"] = delivered_target.name
                        record["delivered_sink"] = delivered_target.kind
                        return record

                    updated = self.server.store.update_item(persisted["id"], _mark_sent)
                    if updated is not None:
                        persisted = updated
                else:
                    delivery_error = result.error
            response: dict[str, Any] = {"ok": True, "item": persisted}
            if delivery_error:
                response["delivery_note"] = delivery_error
            self._send_json(201, response)
            return
        self._send_json(405, {"error": "method not allowed"})

    def _handle_annotation_item(self, method: str, item_id: str) -> None:
        if method == "DELETE":
            deleted = self.server.store.delete_item(item_id)
            if not deleted:
                self._send_json(404, {"error": "annotation not found"})
                return
            self._send_json(200, {"ok": True})
            return
        if method == "PATCH":
            body = self._read_json_body(MAX_PATCH_BODY_BYTES)
            if body is None:
                self._send_json(400, {"error": "invalid JSON payload"})
                return
            action = str(body.get("action") or "")
            existing = self.server.store.get_item(item_id)
            if existing is None:
                self._send_json(404, {"error": "annotation not found"})
                return
            if action == "done":
                updated = self.server.store.update_item(
                    item_id,
                    lambda rec: {**rec, "status": "done"},
                )
                self._send_json(200, {"ok": True, "item": updated or existing})
                return
            if action == "send":
                target = self.server.sink.discover()
                if target is None:
                    self._send_json(
                        503,
                        {
                            "error": (
                                f"No live agent target available for sink "
                                f"{self.server.sink.name!r}"
                            )
                        },
                    )
                    return
                prompt = format_annotation_prompt(existing)
                result = self.server.sink.deliver(existing, prompt, target=target)
                if not result.delivered or result.target is None:
                    self._send_json(
                        502,
                        {"error": result.error or "delivery failed"},
                    )
                    return
                delivered_target = result.target

                def _mark_sent(record: dict[str, Any]) -> dict[str, Any]:
                    record["status"] = "sent"
                    record["delivered_to"] = delivered_target.id
                    record["delivered_to_name"] = delivered_target.name
                    record["delivered_sink"] = delivered_target.kind
                    return record

                updated = self.server.store.update_item(item_id, _mark_sent)
                self._send_json(200, {"ok": True, "item": updated or existing})
                return
            self._send_json(400, {"error": "unknown action"})
            return
        self._send_json(405, {"error": "method not allowed"})

    def _build_upstream_headers(self) -> dict[str, str]:
        upstream = self.server.upstream
        hop_tokens = HOP_BY_HOP_HEADERS | _connection_header_tokens(
            dict(self.headers.items())
        )
        forwarded: dict[str, str] = {}
        seen_lower: set[str] = set()
        for key, value in self.headers.items():
            lower = key.lower()
            if lower in hop_tokens or lower in {
                "host",
                "origin",
                "referer",
                "x-forwarded-host",
            }:
                continue
            if lower in seen_lower:
                continue
            seen_lower.add(lower)
            forwarded[key] = value
        forwarded["Host"] = upstream.netloc
        if self.headers.get("Origin"):
            forwarded["Origin"] = upstream.origin
        referer = self.headers.get("Referer")
        if referer:
            parsed_ref = urlsplit(referer)
            if parsed_ref.scheme and parsed_ref.netloc:
                forwarded["Referer"] = urlunsplit(
                    (
                        upstream.scheme,
                        upstream.netloc,
                        parsed_ref.path,
                        parsed_ref.query,
                        parsed_ref.fragment,
                    )
                )
            else:
                forwarded["Referer"] = referer
        return forwarded

    def _read_incoming_body(self) -> bytes | None:
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            return _read_chunked_request_body(self.rfile)
        length_header = self.headers.get("Content-Length")
        if length_header is not None:
            length = int(length_header)
            if length > 0:
                return self.rfile.read(length)
            return b""
        return None

    def _proxy_request(self, method: str) -> None:
        upstream = self.server.upstream
        body = self._read_incoming_body()
        headers = self._build_upstream_headers()
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn: http.client.HTTPConnection
        if upstream.scheme == "https":
            conn = http.client.HTTPSConnection(
                upstream.host,
                upstream.port,
                timeout=UPSTREAM_CONNECT_TIMEOUT_SECONDS,
            )
        else:
            conn = http.client.HTTPConnection(
                upstream.host,
                upstream.port,
                timeout=UPSTREAM_CONNECT_TIMEOUT_SECONDS,
            )
        try:
            conn.request(method, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self._relay_upstream_response(method, conn, resp)
        except (OSError, http.client.HTTPException) as exc:
            self._send_json(502, {"error": f"upstream proxy error: {exc}"})
        finally:
            conn.close()

    def _relay_upstream_response(
        self,
        method: str,
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        upstream = self.server.upstream
        raw_headers = resp.getheaders()
        hop_tokens = HOP_BY_HOP_HEADERS | _connection_header_tokens(dict(raw_headers))
        content_type = (resp.getheader("Content-Type") or "").lower()
        content_disposition = (resp.getheader("Content-Disposition") or "").lower()
        content_encoding = resp.getheader("Content-Encoding")
        is_sse = "text/event-stream" in content_type
        is_download = "attachment" in content_disposition
        should_inject = (
            200 <= resp.status < 300
            and method != "HEAD"
            and "text/html" in content_type
            and not is_download
        )

        filtered_headers: list[tuple[str, str]] = []
        for name, value in raw_headers:
            lower = name.lower()
            if lower in hop_tokens:
                continue
            if lower == "location":
                value = rewrite_location_header(value, upstream)
            filtered_headers.append((name, value))

        if should_inject:
            raw_body = resp.read()
            modified_body, encoding_stripped = inject_script_into_html(
                raw_body, content_encoding=content_encoding
            )
            self.send_response(resp.status, resp.reason)
            for name, value in filtered_headers:
                lower = name.lower()
                if lower == "content-length":
                    continue
                if encoding_stripped and lower == "content-encoding":
                    continue
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(modified_body)))
            self.end_headers()
            self.wfile.write(modified_body)
            self.wfile.flush()
            return

        no_body = (
            method == "HEAD" or resp.status in {204, 304} or (100 <= resp.status < 200)
        )
        if no_body:
            self.send_response(resp.status, resp.reason)
            for name, value in filtered_headers:
                self.send_header(name, value)
            if not any(
                name.lower() == "content-length" for name, _ in filtered_headers
            ):
                self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if is_sse and conn.sock is not None:
            conn.sock.settimeout(None)

        upstream_length = resp.getheader("Content-Length")
        use_chunked = is_sse or upstream_length is None

        self.send_response(resp.status, resp.reason)
        for name, value in filtered_headers:
            if use_chunked and name.lower() == "content-length":
                continue
            self.send_header(name, value)
        if use_chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()

        try:
            while True:
                chunk = resp.read1(8192 if is_sse else 65536)
                if not chunk:
                    break
                if use_chunked:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if use_chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # Client disconnected cleanly (common for EventSource / SSE tabs).
            return


def create_proxy_server(
    config: ProxyConfig,
    *,
    sink: DeliverySink | None = None,
) -> DevAnnotateServer:
    """Validate configuration and construct a ready-to-serve proxy instance."""
    listen = parse_listen_address(
        config.listen,
        allow_non_loopback=config.allow_non_loopback,
    )
    if not is_loopback_host(listen.host) and config.allow_non_loopback:
        sys.stderr.write(
            f"[dev-annotate-proxy] WARNING: listening on non-loopback address "
            f"{listen.host}:{listen.port}; browser annotations can execute "
            "agent commands on this machine.\n"
        )
    upstream = parse_upstream_url(config.upstream)
    store = AnnotationStore(config.resolved_queue)
    resolved_sink = sink if sink is not None else build_sink(config)
    return DevAnnotateServer(
        listen,
        config=config,
        upstream=upstream,
        store=store,
        sink=resolved_sink,
    )


def _resolve_config(args: argparse.Namespace) -> ProxyConfig:
    file_values: dict[str, Any] = {}
    config_path = getattr(args, "config", None)
    if config_path:
        file_values = load_toml_config(Path(config_path))

    def _pick(name: str, default: Any) -> Any:
        cli_value = getattr(args, name, None)
        if cli_value is not None:
            return cli_value
        if name in file_values:
            return file_values[name]
        return default

    repo_raw = _pick("repo", ".")
    queue_raw = _pick("queue", None)
    ui_script_raw = _pick("ui_script", None)
    return ProxyConfig(
        listen=str(_pick("listen", DEFAULT_LISTEN)),
        allow_non_loopback=bool(_pick("allow_non_loopback", False)),
        upstream=str(_pick("upstream", DEFAULT_UPSTREAM)),
        repo=Path(str(repo_raw)),
        queue=Path(str(queue_raw)) if queue_raw is not None else None,
        sink=str(_pick("sink", DEFAULT_SINK)),
        pi_intercom_cli=(
            str(_pick("pi_intercom_cli", None))
            if _pick("pi_intercom_cli", None) is not None
            else None
        ),
        tmux_target=(
            str(_pick("tmux_target", None))
            if _pick("tmux_target", None) is not None
            else None
        ),
        claude_bin=str(_pick("claude_bin", DEFAULT_CLAUDE_BIN)),
        claude_flags=str(_pick("claude_flags", "")),
        sink_command=str(_pick("sink_command", "")),
        ui_script=Path(str(ui_script_raw)) if ui_script_raw is not None else None,
    )


def _add_shared_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default=None,
        help="Optional TOML config file (untracked local settings)",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository root used for agent matching and default queue location",
    )
    parser.add_argument(
        "--queue",
        default=None,
        help="Annotation JSONL queue path (default: <repo>/out/dev-annotations/queue.jsonl)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ``serve`` and ``queue`` subcommands."""
    parser = argparse.ArgumentParser(
        prog="dev_annotate_proxy.py",
        description="Local dev-server browser annotation reverse proxy and queue CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser(
        "serve",
        help="Run the HTTP reverse proxy with /__dev/annotations endpoints",
    )
    _add_shared_config_args(serve)
    serve.add_argument(
        "--listen",
        default=None,
        help=f"Listen address host:port (default: {DEFAULT_LISTEN}; loopback enforced)",
    )
    serve.add_argument(
        "--allow-non-loopback",
        action="store_true",
        default=None,
        help="Allow binding a non-loopback address (prints a security warning)",
    )
    serve.add_argument(
        "--upstream",
        default=None,
        help=f"Upstream dev server URL (default: {DEFAULT_UPSTREAM})",
    )
    serve.add_argument(
        "--sink",
        choices=SINK_CHOICES,
        default=None,
        help=f"Delivery sink (default: {DEFAULT_SINK})",
    )
    serve.add_argument(
        "--pi-intercom-cli",
        default=None,
        help="Explicit path to pi-intercom executable or cli.mjs",
    )
    serve.add_argument(
        "--tmux-target",
        default=None,
        help="Explicit tmux pane target for claude-tmux sink (e.g. session:0.0)",
    )
    serve.add_argument(
        "--claude-bin",
        default=None,
        help=f"Claude Code executable for claude-print sink (default: {DEFAULT_CLAUDE_BIN})",
    )
    serve.add_argument(
        "--claude-flags",
        default=None,
        help="Extra flags string passed to claude -p (split with shlex)",
    )
    serve.add_argument(
        "--sink-command",
        default=None,
        help="Command string for --sink command (split with shlex, receives JSON on stdin)",
    )
    serve.add_argument(
        "--ui-script",
        default=None,
        help="Override path to dev_annotate_ui.js",
    )

    queue_parser = subparsers.add_parser(
        "queue",
        help="Inspect and drain the annotation queue from shells, agents, or hooks",
    )
    queue_sub = queue_parser.add_subparsers(dest="queue_command", required=True)

    q_list = queue_sub.add_parser("list", help="List annotations in the queue")
    _add_shared_config_args(q_list)
    q_list.add_argument(
        "--status",
        choices=("queued", "sent", "done", "all"),
        default="all",
        help="Filter annotations by status (default: all)",
    )
    q_list.add_argument("--json", action="store_true", help="Emit JSON array")

    q_next = queue_sub.add_parser(
        "next",
        help="Print the oldest queued (or non-done) annotation; exits 1 if none",
    )
    _add_shared_config_args(q_next)
    q_next.add_argument("--json", action="store_true", help="Emit JSON object")
    q_next.add_argument(
        "--prompt",
        action="store_true",
        help="Emit the formatted agent prompt text",
    )

    q_done = queue_sub.add_parser("done", help="Mark an annotation done by ID")
    _add_shared_config_args(q_done)
    q_done.add_argument("id", help="Annotation ID (e.g. ann-1234abcd)")

    return parser


def _run_queue_command(args: argparse.Namespace, config: ProxyConfig) -> int:
    store = AnnotationStore(config.resolved_queue)
    if args.queue_command == "list":
        items = store.list_items()
        if args.status != "all":
            items = [item for item in items if item.get("status") == args.status]
        if args.json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("No annotations.")
            return 0
        for item in items:
            print(
                f"{item.get('id', '')}\t{item.get('status', '')}\t"
                f"{item.get('pathname', '')}\t{item.get('note', '')}"
            )
        return 0

    if args.queue_command == "next":
        items = store.list_items()
        queued = [item for item in items if item.get("status") == "queued"]
        pending = queued or [item for item in items if item.get("status") != "done"]
        if not pending:
            return 1
        chosen = pending[0]
        if args.json:
            print(json.dumps(chosen, ensure_ascii=False, indent=2))
        elif args.prompt:
            print(format_annotation_prompt(chosen))
        else:
            print(
                f"{chosen.get('id', '')}\t{chosen.get('status', '')}\t"
                f"{chosen.get('pathname', '')}\t{chosen.get('note', '')}"
            )
        return 0

    if args.queue_command == "done":
        updated = store.update_item(
            args.id,
            lambda rec: {**rec, "status": "done"},
        )
        if updated is None:
            sys.stderr.write(f"Annotation not found: {args.id}\n")
            return 1
        print(f"Marked {args.id} done.")
        return 0

    return 2


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        config = _resolve_config(args)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        sys.stderr.write(f"Configuration error: {exc}\n")
        return 2

    if args.command == "queue":
        return _run_queue_command(args, config)

    if args.command == "serve":
        try:
            server = create_proxy_server(config)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"Startup error: {exc}\n")
            return 2
        raw_host, raw_port = server.server_address[:2]
        host = (
            raw_host
            if isinstance(raw_host, str)
            else bytes(raw_host).decode("ascii", errors="replace")
        )
        port = int(raw_port)
        sys.stderr.write(
            f"[dev-annotate-proxy] listening on http://{host}:{port} -> "
            f"{server.upstream.origin} (sink={server.sink.name}, "
            f"queue={server.store.queue_path})\n"
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
