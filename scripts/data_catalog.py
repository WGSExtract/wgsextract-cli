#!/usr/bin/env python3
"""Build, validate, and sync ``data-catalog.json`` for app and out-of-band releases (#3020).

Usage:
    python scripts/data_catalog.py build --output out/data-catalog.json
    python scripts/data_catalog.py validate out/data-catalog.json
    python scripts/data_catalog.py sync-release --tag v0.19.0 --output release-assets/data-catalog.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from wgsextract_cli import __version__  # noqa: E402
from wgsextract_cli.core import (  # noqa: E402
    aadr_resources,
    ancestry_reference,
    cytobands,
    data_catalog,
    dbsnp_paths,
    mitoleaf,
)
from wgsextract_cli.core.constants import (  # noqa: E402
    BOOTSTRAP_SHA256,
    BOOTSTRAP_URL,
    BOOTSTRAP_VERSION,
)
from wgsextract_cli.core.ref_library.catalog import (  # noqa: E402
    _ASSETS,
    _REFERENCE_TERMS_ALIASES,
    _reference_terms,
    load_genomes_from_csv,
)
from wgsextract_cli.core.resource_mirrors import resources as mirror_catalog  # noqa: E402

SCHEMA_PATH = (
    Path(data_catalog.__file__).resolve().parents[1]
    / "assets/schemas/wgsextract.data-catalog.1.schema.json"
)
_CYTOBAND_DATE = "2026-11-20"
_EXCLUDED_MIRROR_PREFIXES = ("benchmark-", "ensembl-", "gene-list-")
_EXCLUDED_MIRROR_IDS = frozenset({"bootstrap-current"})


def _valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _mirror_pack_version(entry: Mapping[str, Any]) -> str | None:
    return data_catalog.mirror_pack_version(entry)


def build_catalog(
    *,
    catalog_version: str | None = None,
    min_app_version: str = __version__,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build a canonical, validated ``data-catalog.json`` from bundled repo sources."""
    mirrors = mirror_catalog()
    data_packs: dict[str, dict[str, Any]] = {}

    bootstrap_mirror = mirrors.get(BOOTSTRAP_URL, {})
    bootstrap_pack: dict[str, Any] = {
        "version": BOOTSTRAP_VERSION,
        "min_app_version": min_app_version,
        "url": BOOTSTRAP_URL,
        "sha256": BOOTSTRAP_SHA256,
    }
    bootstrap_size = bootstrap_mirror.get("upstream_size_at_audit")
    if isinstance(bootstrap_size, int) and not isinstance(bootstrap_size, bool):
        bootstrap_pack["size"] = bootstrap_size
    data_packs["bootstrap"] = bootstrap_pack

    data_packs["aadr"] = {
        "version": aadr_resources.AADR_VERSION,
        "min_app_version": min_app_version,
        "url": aadr_resources.AADR_ARCHIVE_URL,
        "sha256": aadr_resources.AADR_ARCHIVE_SHA256,
        "size": aadr_resources.AADR_ARCHIVE_SIZE,
    }
    data_packs["ancestry"] = {
        "version": "1",
        "min_app_version": min_app_version,
        "url": ancestry_reference.URL,
        "sha256": ancestry_reference.SHA256,
        "size": ancestry_reference.APPROX_DOWNLOAD_SIZES[ancestry_reference.URL],
    }
    data_packs["mitoleaf"] = {
        "version": mitoleaf.VERSION,
        "min_app_version": min_app_version,
        "url": mitoleaf.URL,
        "sha256": mitoleaf.SHA256,
        "size": mitoleaf.SIZE,
    }
    for build, (url, sha) in dbsnp_paths.DBSNP_SOURCES.items():
        pack: dict[str, Any] = {
            "version": dbsnp_paths.DBSNP_RELEASE,
            "min_app_version": min_app_version,
            "url": url,
            "sha256": sha,
            "build": build,
        }
        size = dbsnp_paths.DBSNP_SIZES.get(url)
        if size is not None:
            pack["size"] = size
        data_packs[f"dbsnp-{build}"] = pack

    for build, (url, sha) in cytobands.CYTOBAND_SOURCES.items():
        pack = {
            "version": _CYTOBAND_DATE,
            "min_app_version": min_app_version,
            "url": url,
            "sha256": sha,
            "build": build,
        }
        size = cytobands.CYTOBAND_SIZES.get(url)
        if size is not None:
            pack["size"] = size
        data_packs[f"cytobands-{build}"] = pack

    for entry in mirrors.values():
        pack_id = entry.get("id")
        if (
            not isinstance(pack_id, str)
            or pack_id in _EXCLUDED_MIRROR_IDS
            or pack_id in data_packs
            or pack_id.startswith(_EXCLUDED_MIRROR_PREFIXES)
        ):
            continue
        mirror_url = entry.get("upstream_url")
        mirror_sha = entry.get("sha256")
        version = _mirror_pack_version(entry)
        if (
            not isinstance(mirror_url, str)
            or not mirror_url.startswith("https://")
            or not _valid_sha256(mirror_sha)
            or not version
        ):
            continue
        pack = {
            "version": version,
            "min_app_version": min_app_version,
            "url": mirror_url,
            "sha256": mirror_sha,
        }
        size = entry.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            pack["size"] = size
        parts = entry.get("parts")
        if isinstance(parts, list) and parts:
            pack["parts"] = [
                {"url": p["url"], "size": p["size"], "sha256": p["sha256"]}
                for p in parts
            ]
        if isinstance(entry.get("redistributable"), bool):
            pack["redistributable"] = entry["redistributable"]
        for field in ("licence", "licence_url", "attribution", "reason"):
            val = entry.get(field)
            if isinstance(val, str) and val.strip():
                pack[field] = val.strip()
        data_packs[pack_id] = pack

    terms_by_code = _reference_terms()
    csv_path = _ASSETS / "reference" / "seed_genomes.csv"
    genomes: list[dict[str, Any]] = []
    for row in load_genomes_from_csv(str(csv_path)):
        sha = str(row.get("sha256") or "").lower()
        url = str(row.get("url") or "")
        if not _valid_sha256(sha) or not url:
            continue
        code = str(row["code"])
        terms = terms_by_code.get(_REFERENCE_TERMS_ALIASES.get(code, code))
        genome_entry: dict[str, Any] = {
            "code": code,
            "tag": str(row.get("tag") or ""),
            "source": str(row.get("source") or ""),
            "final": str(row["final"]),
            "url": url,
            "label": str(row["label"]),
            "description": str(row.get("description") or ""),
            "sn_count": row.get("sn_count"),
            "md5": str(row.get("md5") or ""),
            "sha256": sha,
            "size": row.get("size"),
            "y_par_masked": row.get("y_par_masked"),
            "min_app_version": min_app_version,
        }
        if terms:
            genome_entry["terms"] = dict(terms)
        genomes.append(genome_entry)

    timestamp = generated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    document: dict[str, Any] = {
        "schema_version": data_catalog.DATA_CATALOG_SCHEMA_VERSION,
        "catalog_version": catalog_version or f"v{__version__}",
        "generated_at": timestamp,
        "data_packs": dict(sorted(data_packs.items())),
        "genomes": genomes,
    }
    return data_catalog.validate_catalog_document(document)


def _pack_content_key(pack: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in pack.items()
        if k not in {"min_app_version", "max_app_version"} and v is not None
    }


def _genome_content_key(genome: Mapping[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in genome.items()
        if k not in {"min_app_version", "max_app_version", "revision"} and v is not None
    }


def _genome_revision(genome: Mapping[str, Any]) -> int:
    rev = genome.get("revision")
    return rev if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 1 else 1


def _genome_covered_by(
    existing_genome: Mapping[str, Any], current_genome: Mapping[str, Any]
) -> bool:
    """Whether ``existing_genome`` already covers ``current_genome`` (equal or higher revision)."""
    if existing_genome.get("final") != current_genome.get("final"):
        return False
    if _genome_revision(existing_genome) > _genome_revision(current_genome):
        return True
    return _genome_content_key(existing_genome) == _genome_content_key(current_genome)


def _pack_covered_by(
    existing_pack: Mapping[str, Any], current_pack: Mapping[str, Any]
) -> bool:
    """Whether ``existing_pack`` already satisfies ``current_pack`` (equal or newer)."""
    if data_catalog.is_newer_version(
        str(current_pack["version"]), str(existing_pack["version"])
    ):
        return True
    return _pack_content_key(existing_pack) == _pack_content_key(current_pack)


def reusable_existing_catalog(
    existing: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    app_version: str,
) -> bool:
    """Return True if ``existing`` already covers every pack and genome in ``current``."""
    if not existing:
        return False
    existing_packs = existing.get("data_packs")
    current_packs = current.get("data_packs")
    if not isinstance(existing_packs, Mapping) or not isinstance(
        current_packs, Mapping
    ):
        return False
    for pack_id, cur_pack in current_packs.items():
        ext_pack = existing_packs.get(pack_id)
        if (
            not isinstance(ext_pack, Mapping)
            or not data_catalog.is_app_compatible(ext_pack, app_version=app_version)
            or not _pack_covered_by(ext_pack, cur_pack)
        ):
            return False

    existing_genomes = existing.get("genomes")
    current_genomes = current.get("genomes")
    if not isinstance(existing_genomes, list) or not isinstance(current_genomes, list):
        return False
    existing_by_pair = {
        (str(g["code"]).upper(), str(g["source"]).upper()): g for g in existing_genomes
    }
    for cur_genome in current_genomes:
        pair = (str(cur_genome["code"]).upper(), str(cur_genome["source"]).upper())
        ext_genome = existing_by_pair.get(pair)
        if not isinstance(ext_genome, Mapping):
            return False
        if not data_catalog.is_app_compatible(
            ext_genome, app_version=app_version
        ) or not _genome_covered_by(ext_genome, cur_genome):
            return False
    return True


def merge_for_new_release(
    existing: Mapping[str, Any] | None,
    current: Mapping[str, Any],
    *,
    catalog_version: str,
    generated_at: str | None = None,
    app_version: str,
) -> dict[str, Any]:
    """Create a new catalog for an app release while preserving newer out-of-band entries."""
    packs: dict[str, dict[str, Any]] = {
        pack_id: dict(pack) for pack_id, pack in current["data_packs"].items()
    }
    if existing and isinstance(existing.get("data_packs"), Mapping):
        for pack_id, ext_pack in existing["data_packs"].items():
            if not data_catalog.is_app_compatible(ext_pack, app_version=app_version):
                continue
            if pack_id not in packs:
                packs[pack_id] = dict(ext_pack)
            elif data_catalog.is_newer_version(
                str(packs[pack_id]["version"]), str(ext_pack["version"])
            ):
                packs[pack_id] = dict(ext_pack)

    existing_genomes_by_pair: dict[tuple[str, str], Mapping[str, Any]] = {}
    if existing and isinstance(existing.get("genomes"), list):
        existing_genomes_by_pair = {
            (str(g["code"]).upper(), str(g["source"]).upper()): g
            for g in existing["genomes"]
            if isinstance(g, Mapping)
            and data_catalog.is_app_compatible(g, app_version=app_version)
        }

    genomes: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for cur_genome in current["genomes"]:
        pair = (str(cur_genome["code"]).upper(), str(cur_genome["source"]).upper())
        ext_genome = existing_genomes_by_pair.get(pair)
        if (
            ext_genome is not None
            and ext_genome.get("final") == cur_genome.get("final")
            and _genome_revision(ext_genome) > _genome_revision(cur_genome)
        ):
            genomes.append(dict(ext_genome))
        else:
            genomes.append(dict(cur_genome))
        seen_pairs.add(pair)
    if existing and isinstance(existing.get("genomes"), list):
        for ext_genome in existing["genomes"]:
            if not data_catalog.is_app_compatible(ext_genome, app_version=app_version):
                continue
            pair = (str(ext_genome["code"]).upper(), str(ext_genome["source"]).upper())
            if pair not in seen_pairs:
                genomes.append(dict(ext_genome))
                seen_pairs.add(pair)

    doc: dict[str, Any] = {
        "schema_version": data_catalog.DATA_CATALOG_SCHEMA_VERSION,
        "catalog_version": catalog_version,
        "generated_at": generated_at
        or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_packs": dict(sorted(packs.items())),
        "genomes": genomes,
    }
    return data_catalog.validate_catalog_document(doc)


def rolling_update_blockers(
    existing: Mapping[str, Any] | None, created: Mapping[str, Any]
) -> list[str]:
    """Name entries whose content or supported app range would be lost."""
    if existing is None:
        return []
    blockers: list[str] = []
    genomes = {
        (str(g["code"]).upper(), str(g["source"]).upper()): g
        for g in created["genomes"]
    }
    entries: list[
        tuple[
            str,
            Mapping[str, Any],
            Mapping[str, Any] | None,
            Callable[[Mapping[str, Any], Mapping[str, Any]], bool],
        ]
    ] = [
        (f"pack {key}", old, created["data_packs"].get(key), _pack_covered_by)
        for key, old in existing["data_packs"].items()
    ]
    entries.extend(
        (f"genome {key[0]}/{key[1]}", old, genomes.get(key), _genome_covered_by)
        for old in existing["genomes"]
        for key in [(str(old["code"]).upper(), str(old["source"]).upper())]
    )
    for label, old, new, covered in entries:
        if new is None:
            blockers.append(f"{label}: entry removed")
            continue
        if not covered(new, old):
            blockers.append(f"{label}: previous content/version no longer covered")
        if covered is _genome_covered_by and _genome_revision(new) < _genome_revision(
            old
        ):
            blockers.append(f"{label}: revision decreased")
        minimum = data_catalog.compare_versions(
            new["min_app_version"], old["min_app_version"]
        )
        if minimum is None or minimum > 0:
            blockers.append(f"{label}: min_app_version increased")
        old_max, new_max = old.get("max_app_version"), new.get("max_app_version")
        if new_max is not None:
            maximum = (
                data_catalog.compare_versions(new_max, old_max)
                if old_max is not None
                else None
            )
            if maximum is None or maximum < 0:
                blockers.append(f"{label}: max_app_version reduced")
    return blockers


def sync_release_catalog(
    *,
    tag: str,
    existing_bytes: bytes | None,
    min_app_version: str | None = None,
    generated_at: str | None = None,
) -> tuple[str, dict[str, Any], bytes]:
    """Reuse ``existing_bytes`` if it covers the release, else build a new catalog."""
    app_ver = min_app_version or tag.lstrip("v") or __version__
    current = build_catalog(
        catalog_version=tag, min_app_version=app_ver, generated_at=generated_at
    )
    existing: dict[str, Any] | None = None
    if existing_bytes:
        try:
            existing = data_catalog.parse_catalog_bytes(existing_bytes)
        except ValueError:
            existing = None
    if (
        existing is not None
        and existing_bytes is not None
        and reusable_existing_catalog(existing, current, app_version=app_ver)
    ):
        return "reuse", existing, existing_bytes
    created = merge_for_new_release(
        existing,
        current,
        catalog_version=tag,
        generated_at=generated_at,
        app_version=app_ver,
    )
    payload = (json.dumps(created, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return "create", created, payload


def validate_file(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    doc = data_catalog.parse_catalog_bytes(raw)
    try:
        import jsonschema

        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=doc, schema=schema)
    except ImportError:
        pass
    return doc


def _write_sha256(path: Path, raw: bytes) -> str:
    digest = hashlib.sha256(raw).hexdigest()
    path.with_name(path.name + ".sha256").write_text(
        f"{digest}  {path.name}\n", encoding="utf-8"
    )
    return digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser(
        "build", help="Generate data-catalog.json from repo state."
    )
    p_build.add_argument("--output", required=True, type=Path)
    p_build.add_argument("--catalog-version", default=None)
    p_build.add_argument("--min-app-version", default=__version__)

    p_val = sub.add_parser("validate", help="Validate a data-catalog.json file.")
    p_val.add_argument("file", type=Path)

    p_sync = sub.add_parser(
        "sync-release",
        help="Reuse existing latest data-catalog.json or create a new one for an app release.",
    )
    p_sync.add_argument("--tag", required=True, help="App release tag (e.g. v0.19.0).")
    p_sync.add_argument("--output", required=True, type=Path)
    p_sync.add_argument("--existing", type=Path, default=None)
    p_sync.add_argument("--github-output", type=Path, default=None)
    p_sync.add_argument("--ref-output", type=Path, default=None)
    p_sync.add_argument("--github-summary", type=Path, default=None)
    p_sync.add_argument(
        "--allow-rolling-removals",
        action="store_true",
        help="Explicitly allow removing rolling entries or narrowing their app compatibility.",
    )

    args = parser.parse_args(argv)
    if args.command == "build":
        doc = build_catalog(
            catalog_version=args.catalog_version,
            min_app_version=args.min_app_version,
        )
        raw = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(raw)
        digest = _write_sha256(args.output, raw)
        print(
            f"Built {args.output} ({len(doc['data_packs'])} packs, "
            f"{len(doc['genomes'])} genomes, sha256={digest[:12]}...)"
        )
        return 0

    if args.command == "validate":
        doc = validate_file(args.file)
        print(
            f"Valid data-catalog.json v{doc['schema_version']} "
            f"({len(doc['data_packs'])} packs, {len(doc['genomes'])} genomes)"
        )
        return 0

    if args.command == "sync-release":
        existing_bytes = (
            args.existing.read_bytes()
            if args.existing is not None and args.existing.is_file()
            else None
        )
        action, doc, raw = sync_release_catalog(
            tag=args.tag, existing_bytes=existing_bytes
        )
        try:
            existing = (
                data_catalog.parse_catalog_bytes(existing_bytes)
                if existing_bytes
                else None
            )
            blockers = rolling_update_blockers(existing, doc)
        except ValueError:
            blockers = [
                "existing catalog: invalid document; preservation cannot be checked"
            ]
        update_rolling = action == "create" and (
            not blockers or args.allow_rolling_removals
        )
        if blockers:
            decision = (
                "removals explicitly allowed"
                if args.allow_rolling_removals
                else "not updated"
            )
            warning = f"### Warning: rolling data catalog {decision}\n\n" + "".join(
                f"- {reason}\n" for reason in blockers
            )
            print(warning)
            if args.github_summary is not None:
                with args.github_summary.open("a", encoding="utf-8") as stream:
                    stream.write(warning + "\n")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(raw)
        digest = _write_sha256(args.output, raw)
        catalog_version = str(doc.get("catalog_version") or args.tag)
        if args.ref_output is not None:
            ref_doc = {
                "app_tag": args.tag,
                "action": action,
                "catalog_version": catalog_version,
                "sha256": digest,
                "catalog_url": data_catalog.DATA_CATALOG_URL,
                "release_asset_url": (
                    f"https://github.com/WGSExtract/wgsextract-cli/releases/download/"
                    f"{args.tag}/data-catalog.json"
                ),
            }
            args.ref_output.parent.mkdir(parents=True, exist_ok=True)
            args.ref_output.write_text(
                json.dumps(ref_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        if args.github_output is not None:
            with args.github_output.open("a", encoding="utf-8") as stream:
                stream.write(f"action={action}\n")
                stream.write(f"update_rolling={str(update_rolling).lower()}\n")
                stream.write(f"catalog_version={catalog_version}\n")
                stream.write(f"sha256={digest}\n")
        print(
            f"data-catalog sync for {args.tag}: {action} "
            f"(catalog_version={catalog_version}, sha256={digest[:12]}...)"
        )
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
