"""Shared read-only fixture helpers for the ACMG / fastVEP test suites."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Sequence
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.pixi_tools import pixi_env_prefix


@cache
def fastvep_bin_dir() -> str | None:
    """Return the installed fastvep Pixi env's bin dir so tests invoke the real
    standalone binary directly instead of paying `pixi run` startup per call."""
    if shutil.which("fastvep"):
        return None
    prefix = pixi_env_prefix("fastvep")
    if prefix is None or not (prefix / "conda-meta" / "pixi").is_file():
        return None
    for folder in ("bin", "Library/bin", "Scripts"):
        candidate = prefix / folder
        if candidate.is_dir() and shutil.which("fastvep", path=str(candidate)):
            return str(candidate)
    return None


def put_fastvep_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose the real fastvep binary directly on PATH for the current test."""
    bin_dir = fastvep_bin_dir()
    if bin_dir:
        monkeypatch.setenv("PATH", bin_dir, prepend=os.pathsep)
        clear_tool_caches()


def _rewrite_strings(value: Any, replacements: Sequence[tuple[str, str]]) -> Any:
    if isinstance(value, str):
        for old, new in replacements:
            if old:
                value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_rewrite_strings(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _rewrite_strings(v, replacements) for k, v in value.items()}
    return value


def copy_built_acmg_library(
    template_lib: Path,
    template_spliceai: Path | None,
    dest_lib: Path,
    dest_spliceai: Path | None,
    *,
    template_url: str | None = None,
    dest_url: str | None = None,
) -> None:
    """Copy a pre-built ACMG library into a test's writable folder and rebase
    its recorded absolute paths and local-server URLs."""
    if dest_lib.exists():
        shutil.rmtree(dest_lib)
    shutil.copytree(template_lib, dest_lib)

    replacements: list[tuple[str, str]] = [
        (str(template_lib.resolve()), str(dest_lib.resolve())),
        (str(template_lib), str(dest_lib)),
    ]
    if template_spliceai is not None and dest_spliceai is not None:
        replacements.extend(
            [
                (str(template_spliceai.resolve()), str(dest_spliceai.resolve())),
                (str(template_spliceai), str(dest_spliceai)),
            ]
        )
    if template_url and dest_url:
        replacements.append((template_url, dest_url))

    acmg_dir = dest_lib / "downloads" / "acmg"
    manifest_path = acmg_dir / "sa" / "acmg_data.json"
    url_by_file: dict[Path, str] = {}
    if manifest_path.is_file():
        loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
        rewritten = _rewrite_strings(loaded, replacements)
        manifest_path.write_text(json.dumps(rewritten, indent=1), encoding="utf-8")
        gff3 = rewritten.get("gff3")
        if isinstance(gff3, dict):
            gff3_file = gff3.get("file")
            gff3_url = gff3.get("url")
            if isinstance(gff3_file, str) and isinstance(gff3_url, str) and gff3_url:
                url_by_file[Path(gff3_file).resolve()] = gff3_url
        for source in rewritten.get("sources", {}).values():
            if not isinstance(source, dict):
                continue
            source_url = source.get("url")
            for file_meta in source.get("files", {}).values():
                if not isinstance(file_meta, dict):
                    continue
                file_path = file_meta.get("file")
                file_url = file_meta.get("url") or source_url
                if (
                    isinstance(file_path, str)
                    and isinstance(file_url, str)
                    and file_url
                ):
                    url_by_file[Path(file_path).resolve()] = file_url

    for download_meta in dest_lib.rglob("*.download.json"):
        loaded = json.loads(download_meta.read_text(encoding="utf-8"))
        rewritten = _rewrite_strings(loaded, replacements)
        target = download_meta.with_name(
            download_meta.name.removesuffix(".download.json")
        ).resolve()
        if target in url_by_file:
            rewritten["url_sha256"] = hashlib.sha256(
                url_by_file[target].encode()
            ).hexdigest()
        download_meta.write_text(json.dumps(rewritten, indent=1), encoding="utf-8")
