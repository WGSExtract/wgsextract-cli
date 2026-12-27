"""Reusable normalized resource copies, keyed to the resource and FASTA."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.cache_records import record_cache_use
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.result_warnings import (
    RESOURCE_REF_MISMATCH_EXCLUDED,
    ResultWarning,
)
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.temp_directory import move_file
from wgsextract_cli.core.utils import run_command


def normalized_resource(
    source: str,
    reference: str,
    options: object,
    build: Callable[[], tuple[str, ResultWarning | None]],
) -> str:
    identity = []
    for name in (source, reference, reference + ".fai"):
        path = Path(name).resolve()
        stat = path.stat()
        identity.append((str(path), stat.st_size, stat.st_mtime_ns))
    version = run_command(
        ["bcftools", "--version"], capture_output=True
    ).stdout.splitlines()[0]
    key = hashlib.sha256(
        json.dumps([4, identity, version, options], sort_keys=True).encode()
    ).hexdigest()
    cache = wgsextract_cache_root() / "normalized-resources" / key
    record_cache_use(cache, created=not cache.exists())
    cache.mkdir(parents=True, exist_ok=True)
    output, metadata = cache / "resource.vcf.gz", cache / "ready.json"
    with exclusive_lock(cache / "build", timeout=3600):
        if output.is_file() and metadata.is_file():
            saved = json.loads(metadata.read_text(encoding="utf-8"))
            if all(
                Path(name).is_file()
                and Path(name).stat().st_size == size
                and Path(name).stat().st_mtime_ns == modified
                for name, size, modified in saved["files"]
            ):
                for warning in saved["warnings"]:
                    details = warning["details"]
                    if warning["code"] == RESOURCE_REF_MISMATCH_EXCLUDED:
                        details.setdefault("resource_path", identity[0][0])
                    warn(warning["code"], warning["message"], **details)
                current_result().add_metrics(annotation_normalization_cache_hit=True)
                return str(output)
        before = len(current_result().warnings)
        built_path, ref_warning = build()
        built = Path(built_path)
        warnings = current_result().warnings[before:]
        if ref_warning:
            # Keep this warning even if the current command already saw it.
            warnings.append(ref_warning)
            warn(ref_warning.code, ref_warning.message, **ref_warning.details)
        move_file(built, output)
        files = [output]
        for suffix in (".tbi", ".csi"):
            index = Path(str(built) + suffix)
            if index.is_file():
                final = Path(str(output) + suffix)
                move_file(index, final)
                files.append(final)
        with atomic_output(metadata, retire_indexes=False) as staged:
            Path(staged).write_text(
                json.dumps(
                    {
                        "files": [
                            (str(p), p.stat().st_size, p.stat().st_mtime_ns)
                            for p in files
                        ],
                        "warnings": [asdict(w) for w in warnings],
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
        current_result().add_metrics(annotation_normalization_cache_hit=False)
        return str(output)
