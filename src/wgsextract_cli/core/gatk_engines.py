"""Shared resolution for GATK engines: Java GATK 4 and Rust ``rgatk``.

``rgatk`` (https://github.com/teepean/rgatk) is a GPL-3.0-or-later Rust drop-in
implementation of the three GATK/Picard tools WGS Extract calls:
``MarkDuplicates`` (Ultima flow mode), ``HaplotypeCaller`` (normal, GVCF, and
Ultima flow mode), and ``GenotypeGVCFs`` (single-sample).

``config.toml``'s ``gatk_engine`` controls selection:
- ``auto`` (default): prefer ``rgatk`` when installed (via ``rgatk_executable``,
  ``PATH``, or ``wgsextract tools get rgatk``), otherwise fall back to Java
  ``gatk``.
- ``rgatk``: require ``rgatk``.
- ``gatk``: use ``gatk`` (still detects an ``rgatk`` banner if the user placed
  ``rgatk``'s ``gatk`` symlink first on ``PATH``).
"""

from __future__ import annotations

import re

from wgsextract_cli.core.utils import UsageError

ENGINE_NAMES = ("auto", "gatk", "rgatk")
DEFAULT_ENGINE = "auto"

_RGATK_BANNER = re.compile(r"(?im)^\s*rgatk\b(?:\s+v?(\d+(?:\.\d+)+))?")
_GATK_BANNER = re.compile(
    r"(?:GATK|Genome Analysis Toolkit)[^\n]*?\bv?(\d+(?:\.\d+)+)",
    re.IGNORECASE,
)


def is_rgatk_banner(text: str) -> bool:
    """Whether ``--version`` output identifies ``rgatk`` rather than Java GATK."""
    return bool(_RGATK_BANNER.search(text or ""))


def parse_gatk_version(text: str) -> str:
    """Extract a concise version string from either ``rgatk`` or Java GATK output."""
    if not text:
        return ""
    if match := _RGATK_BANNER.search(text):
        return f"rgatk {match.group(1)}" if match.group(1) else "rgatk"
    if match := _GATK_BANNER.search(text):
        return match.group(1)
    stripped = text.strip()
    return stripped.splitlines()[0] if stripped else ""


def is_rgatk_tool(tool: str) -> bool:
    """Whether ``tool`` resolves to ``rgatk`` (by name or ``--version`` banner)."""
    if tool == "rgatk":
        return True
    from wgsextract_cli.core.dependencies import get_tool_path
    from wgsextract_cli.core.dependency_checks import get_tool_version

    if get_tool_path(tool) is None:
        return False
    return is_rgatk_banner(get_tool_version(tool) or "")


def configured_engine(explicit: str | None = None) -> str:
    """Validated GATK engine selection from ``explicit`` or ``config.toml``."""
    from wgsextract_cli.core.config import settings

    raw = explicit if explicit is not None else settings.get("gatk_engine")
    engine = str(raw or DEFAULT_ENGINE).strip().lower()
    if engine not in ENGINE_NAMES:
        raise UsageError(
            f"Unknown GATK engine {engine!r}; choose one of {', '.join(ENGINE_NAMES)}."
        )
    return engine


def resolve_gatk_tool(
    explicit: str | None = None,
    *,
    require_java_gatk: bool = False,
) -> tuple[str, bool]:
    """Return ``(tool_name, is_rgatk)`` for GATK/Picard tool invocations.

    When ``require_java_gatk`` is True (for Java-only flags such as
    ``--pair-hmm-neon`` or ``--pair-hmm-cuda``), explicit ``rgatk`` is refused
    and ``auto`` selects Java ``gatk``.
    """
    from wgsextract_cli.core.dependencies import get_tool_path

    engine = configured_engine(explicit)
    if require_java_gatk:
        if engine == "rgatk":
            raise UsageError(
                "rgatk does not use Java PairHMM options (--pair-hmm-neon / "
                "--pair-hmm-cuda); omit those flags or set gatk_engine = 'gatk'."
            )
        return "gatk", False
    if engine == "rgatk":
        return "rgatk", True
    if engine == "gatk":
        return "gatk", is_rgatk_tool("gatk")
    # auto: prefer rgatk whenever it is installed, else fall back to gatk.
    if get_tool_path("rgatk") is not None:
        return "rgatk", True
    return "gatk", is_rgatk_tool("gatk")


def record_rgatk_certification() -> None:
    """Record one notice even when a call spans several ploidy partitions."""
    from wgsextract_cli.core.certification import CertificationLevel
    from wgsextract_cli.core.results import current_result, warn
    from wgsextract_cli.core.tool_catalog import RGATK_EXPERIMENTAL

    result = current_result()
    result.certification = CertificationLevel.EXPERIMENTAL.value
    if not any(w.code == "rgatk_experimental" for w in result.warnings):
        warn("rgatk_experimental", RGATK_EXPERIMENTAL)


def gatk_invocation(tool: str) -> list[str]:
    """Argv prefix for launching ``tool`` without PATH shadowing a configured binary."""
    if tool == "rgatk":
        from wgsextract_cli.core.dependencies import get_tool_path

        resolved = get_tool_path("rgatk")
        if resolved:
            return [resolved]
    return [tool]


def has_gatk_tool(explicit: str | None = None) -> bool:
    """Whether the selected GATK engine executable is available on this host."""
    from wgsextract_cli.core.dependencies import get_tool_path

    tool, _ = resolve_gatk_tool(explicit)
    return get_tool_path(tool) is not None


def rgatk_thread_args(threads: int | str | None, *, is_rgatk: bool) -> list[str]:
    """Return ``['--RGATK_THREADS', '<N>']`` when running ``rgatk`` with a thread cap."""
    if not is_rgatk or threads is None:
        return []
    try:
        count = int(threads)
    except (TypeError, ValueError):
        return []
    return ["--RGATK_THREADS", str(count)] if count > 0 else []
