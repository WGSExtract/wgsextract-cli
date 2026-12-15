"""Keep CRAM reference lookups on this computer (#636).

A tool that decodes a CRAM without being given the reference looks it up by
the MD5 in the CRAM header: in ``REF_CACHE``, then in each ``REF_PATH``
location, then at the ``@SQ UR:`` path. With ``REF_PATH`` unset, htslib before
1.22 (bundled by several tools we run, and by DeepVariant's and Clair3's
builds) searches EBI's reference server, which sends the reference's MD5 over
the network and fails offline.

While a command runs, the tools it starts get a ``REF_PATH`` with only local
locations: the user's own, with any http, https or ftp entry dropped, else
htslib's default cache directory (``hts-ref`` in the user's cache folder). A
reference that isn't found fails with htslib's usual error instead. Remote
entries are dropped rather than kept after the local ones because a miss would
still reach the server. htsjdk (GATK, FastQC) downloads only when the
``samjdk.use_cram_ref_download`` Java property is set, which we never set.
"""

from __future__ import annotations

import ntpath
import os
import re
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

REF_PATH = "REF_PATH"

# How htslib's tokenise_search_path recognises a URL entry: an optional '|',
# an optional 'URL=', a scheme, then '//host[:port]' whose colons don't split.
_URL_START = re.compile(
    r"\|?(?:URL=)?[a-z][a-z0-9+.-]*:{1,2}//[^:/]*[:/]?:?", re.IGNORECASE
)
_REMOTE = re.compile(r"\|?(?:URL=|[a-z][a-z0-9+.-]*://|https?:|ftp:)", re.IGNORECASE)
_HTS_TOOLS = {
    "samtools",
    "samtools-mimalloc",
    "bcftools",
    "htsfile",
    "tabix",
    "bgzip",
    "somalier",
    "whatshap",
}


def _separator() -> str:
    return ";" if os.name == "nt" else ":"


def _entries(value: str, sep: str) -> list[str]:
    """``value``'s locations, split as htslib splits ``REF_PATH``."""
    entries: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(value):
        if sep == ":" and value.startswith("::", i):
            current.append(":")
            i += 2
            continue
        if sep == ":" and not current and (url := _URL_START.match(value, i)):
            current.append(url.group())
            i = url.end()
            continue
        if value[i] == sep:
            if current:
                entries.append("".join(current))
            current = []
        else:
            current.append(value[i])
        i += 1
    if current:
        entries.append("".join(current))
    return entries


def _default_cache() -> str:
    """htslib's own default cache location, ``hts-ref`` in the cache folder."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return str(Path(base, "hts-ref")) + "/%2s/%2s/%s"


def local_ref_path(value: str | None, sep: str | None = None) -> str:
    """``value`` (a ``REF_PATH``, split on ``sep``, the platform's by default)
    without remote locations; htslib's default cache when none is left, never
    empty (empty means EBI to older htslib)."""
    sep = sep or _separator()
    local = [entry for entry in _entries(value or "", sep) if not _REMOTE.match(entry)]
    if not local:
        local = [_default_cache()]
    if sep == ":":
        local = [entry.replace(":", "::") for entry in local]
    return sep.join(local)


def _effective_network_mode() -> str:
    """Resolve the active network mode without pulling ``core.network_policy``
    into ``core.ref_library.lookup``'s import graph."""
    core_pkg = (__package__ or "").rpartition(".")[0]
    if core_pkg:
        net_mod = sys.modules.get(f"{core_pkg}.network_policy")
        if net_mod is not None:
            network_mode_fn = getattr(net_mod, "network_mode", None)
            if callable(network_mode_fn):
                return str(network_mode_fn())
    from wgsextract_cli.core.execution_context import current

    context = current()
    if context.network_mode:
        return context.network_mode
    if core_pkg:
        cfg_mod = sys.modules.get(f"{core_pkg}.config")
        if cfg_mod is not None:
            settings_map = getattr(cfg_mod, "settings", None)
            if settings_map is not None:
                configured = settings_map.get("network_mode")
                return str(configured) if configured else "off"
    if context.config is not None:
        configured = context.config.values.get("network_mode")
        return str(configured) if configured else "off"
    return "off"


def restricted_hts_env(
    command: Sequence[str], env: Mapping[str, str] | None
) -> Mapping[str, str] | None:
    """Keep HTSlib offline unless network policy allows its explicit URL."""

    def executable_name(arg: str) -> str:
        name, suffix = ntpath.splitext(ntpath.basename(arg).casefold())
        return name if suffix in {".exe", ".cmd", ".bat"} else name + suffix

    executable = executable_name(command[0]) if command else ""
    if executable not in _HTS_TOOLS and not (
        executable == "pixi"
        and any(executable_name(arg) in _HTS_TOOLS for arg in command[1:])
    ):
        return env
    # A URL passed by the caller is explicit; a URL hidden in a local CRAM
    # header or a reference search path must not enable network access.
    explicit_remote = any(
        arg.lower().startswith(("http://", "https://")) for arg in command[1:]
    )
    inherited = os.environ if env is None else env
    child = dict(inherited)
    if os.name == "nt":
        child = {key.upper(): value for key, value in child.items()}
    child[REF_PATH] = local_ref_path(child.get(REF_PATH))
    if _REMOTE.match(child.get("REF_CACHE", "")):
        child.pop("REF_CACHE")
    if explicit_remote:
        from wgsextract_cli.core.execution_context import current

        mode = _effective_network_mode()
        context = current()
        if mode == "full" or (mode == "low" and context.allow_large_download):
            return child
    # A syntactically invalid libcurl proxy fails without DNS or a socket.
    # Clear NO_PROXY too: even a loopback UR must not bypass this guard.
    child = {
        key: value for key, value in child.items() if not key.lower().endswith("_proxy")
    }
    child["all_proxy"] = "http://["
    return child


# Concurrent library calls share the process environment: the first to start
# sets REF_PATH and the last to finish restores it.
_lock = threading.Lock()
_users = 0
_saved: str | None = None


@contextmanager
def local_reference_lookup() -> Iterator[None]:
    """Give every tool started meanwhile a local-only ``REF_PATH``."""
    global _users, _saved
    with _lock:
        if _users == 0:
            _saved = os.environ.get(REF_PATH)
            os.environ[REF_PATH] = local_ref_path(_saved)
        _users += 1
    try:
        yield
    finally:
        with _lock:
            _users -= 1
            if _users == 0:
                if _saved is None:
                    os.environ.pop(REF_PATH, None)
                else:
                    os.environ[REF_PATH] = _saved
