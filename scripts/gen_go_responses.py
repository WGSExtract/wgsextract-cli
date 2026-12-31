"""Generate native response structs from the checked-in response schema.

Only Go representation choices live here (names, integer widths, optional zero
values and private ordering metadata). Properties and requiredness come from the
schema. See docs/development/go-response-models.md for the model inventory.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = Path(
    "src/wgsextract_cli/assets/schemas/wgsextract.server.responses.1.schema.json"
)
JOBS = {
    name: name
    for name in (
        "OnlineOnlyDisclosure",
        "WorkingCopyUsage",
        "WorkingCopyView",
        "WorkingCopies",
        "WorkingCopyRemoved",
        "JobProgress",
        "RepairHint",
        "JobError",
        "FailureAdvice",
        "JobInvocation",
        "JobOrigin",
        "JobQueue",
        "JobInputs",
        "ReferenceDownload",
        "JobEvent",
        "JobSummary",
        "JobDetail",
        "JobHistoryUsage",
        "OperationSummary",
        "OperationDescription",
        "Capabilities",
        "DiskEstimate",
        "Diagnostic",
        "PublicDownloadTarget",
        "Estimate",
        "DownloadRerun",
        "OfflineRerun",
        "CoverageChromosome",
        "CoverageSummary",
        "CoverageBandRow",
        "CoverageBands",
        "CoverageOutcome",
        "LibraryScanFile",
        "LibraryScanProposal",
        "LibraryScanLimited",
        "LibraryScanResult",
        "LibraryScanProgress",
        "LibraryImportItem",
        "VariantPage",
    )
} | {"Job": "JobView", "LibrarySex": "SexEvidence"}

LIBRARY = {
    name: name
    for name in (
        "BrowseEntry",
        "LibraryBrowse",
        "LibraryDisk",
        "LibraryDisks",
        "LibraryMutationResult",
        "LibraryPersonCreated",
        "LibraryPersonRemoved",
        "LibraryRegistration",
        "LibraryFileMoved",
        "LibrarySelection",
        "LibraryFile",
        "LibraryReadiness",
        "RepairTarget",
        "LibraryReadDiagnostics",
        "LibraryPerson",
        "Library",
        "LibraryRootDiagnostic",
        "LibraryAvatar",
        "LibraryAvatarUpdate",
        "LibraryAvatarRemoval",
        "LibraryRemovableFile",
        "LibraryRemovableOutputs",
        "LibrarySex",
        "CoverageChromosome",
        "CoverageSummary",
    )
}

LIBRARY["LibraryMutationResult"] = "LibraryRevision"

SERVER = {
    name: name
    for name in (
        "Health",
        "Index",
        "ErrorDetail",
        "Error",
        "Operations",
        "Jobs",
        "DetailedJobs",
        "JobHistoryRemoved",
        "LibrarySuggestionEvidence",
        "LibrarySuggestion",
        "LibraryQuickScan",
        "LibraryDeepScan",
        "LibraryImportResult",
    )
}

# See the exclusions in docs/development/go-response-models.md.
NON_RESPONSES = {
    "LibraryRevision",
    "LibraryBatchVisibility",
    "LibraryConfirmation",
    "LibraryFileMove",
    "LibraryFileOriginUpdate",
    "LibraryImportDecision",
    "LibraryImportRequest",
    "LibraryOriginUpdate",
    "LibraryPersonCreate",
    "LibraryPersonRemove",
    "LibraryPersonUpdate",
    "LibraryPrimaryUpdate",
    "LibraryRegistrationIds",
    "LibraryScanRequest",
    "LibraryVisibility",
}
PENDING_MODELS: set[str] = set()

# The interactive coverage bridge and per-file receipts share schema definitions
# but have different established field order and optional-value semantics.
COVERAGE_OUTCOME_MODELS = {
    "CoverageSummary": "CoverageOutcomeSummary",
    "CoverageChromosome": "CoverageOutcomeChromosome",
    "LibrarySex": "CoverageOutcomeSexEvidence",
}

# Map-backed response writers used encoding/json's alphabetical key order.
ALPHABETICAL_MODELS = {
    ("jobs", "CoverageBandRow"),
    ("jobs", "CoverageBands"),
    ("jobs", "CoverageOutcome"),
    ("jobs", "OperationDescription"),
    ("jobs", "Capabilities"),
    ("jobs", "DiskEstimate"),
    ("jobs", "Diagnostic"),
    ("jobs", "PublicDownloadTarget"),
    ("jobs", "Estimate"),
    ("jobs", "DownloadRerun"),
    ("jobs", "OfflineRerun"),
    ("jobs", "WorkingCopyView"),
    ("jobs", "WorkingCopies"),
    ("jobs", "WorkingCopyRemoved"),
    ("jobs", "LibraryScanFile"),
    ("jobs", "LibraryScanProposal"),
    ("jobs", "LibraryScanLimited"),
    ("jobs", "LibraryScanResult"),
    ("jobs", "LibraryScanProgress"),
    ("jobs", "LibraryImportItem"),
    ("jobs", "VariantPage"),
    ("library", "LibraryAvatarRemoval"),
    ("library", "RepairTarget"),
    ("server", "Index"),
    ("server", "ErrorDetail"),
    ("server", "Error"),
    ("server", "LibrarySuggestionEvidence"),
    ("server", "LibrarySuggestion"),
    ("server", "LibraryQuickScan"),
    ("server", "LibraryDeepScan"),
    ("server", "LibraryImportResult"),
}
# Suggestion validation decodes JSON numbers as float64. Keep that representation
# even for integer-valued fields, preserving large values and negative zero.
# Capabilities uses the same validated-map representation for nullable integers;
# working-copy inventory retains it for byte counts, and folder scans for IDs,
# sizes and counts.
FLOAT64_INTEGER_FIELDS = {
    ("DownloadRerun", "download_bytes"),
    ("Estimate", "download_bytes"),
    ("Estimate", "memory_bytes"),
    ("Estimate", "output_bytes"),
    ("Estimate", "temp_bytes"),
    ("Estimate", "threads"),
    ("WorkingCopyView", "bytes"),
    ("DiskEstimate", "estimated_bytes"),
    ("DiskEstimate", "available_bytes"),
    ("Capabilities", "logical_cpus"),
    ("Capabilities", "memory_bytes"),
    ("LibraryScanFile", "id"),
    ("LibraryScanFile", "size"),
    ("LibraryScanProposal", "lab_count"),
    ("LibraryScanProposal", "generated_count"),
    ("LibraryScanLimited", "limit"),
    ("LibraryScanResult", "skipped_links"),
    ("LibraryQuickScan", "skipped_links"),
    ("LibraryScanProgress", "folders"),
    ("LibraryScanProgress", "entries"),
    ("LibraryScanProgress", "files"),
    ("LibrarySuggestion", "compared"),
    ("LibrarySuggestionEvidence", "shared_sites"),
    ("LibrarySuggestionEvidence", "chromosomes"),
    ("LibrarySuggestionEvidence", "opposing_genotypes"),
}

# References generated in other packages.
EXTERNAL_REFERENCES = {
    "server": {
        "OperationSummary": "jobs.OperationSummary",
        "JobSummary": "jobs.JobSummary",
        "JobDetail": "jobs.JobDetail",
        "OnlineOnlyDisclosure": "jobs.OnlineOnlyDisclosure",
        "LibraryRootDiagnostic": "library.LibraryRootDiagnostic",
        "LibraryScanProposal": "jobs.LibraryScanProposal",
        "LibraryScanLimited": "jobs.LibraryScanLimited",
        "LibraryScanResult": "jobs.LibraryScanResult",
        "LibraryScanProgress": "jobs.LibraryScanProgress",
        "LibraryImportItem": "jobs.LibraryImportItem",
    },
}

# JSON integers do not encode Go widths or distinguish named string types.
INT64_FIELDS = {
    "bytes",
    "bytes_done",
    "bytes_total",
    "max_bytes",
    "seq",
    "size_bytes",
    "free_bytes",
    "total_bytes",
    "reserved_bytes",
    "known_reserved_bytes",
    "mtime",
    "reference_download_bytes",
}
# Pointer representation preserves explicit null or optional zero/false values.
POINTER_FIELDS = {
    ("Diagnostic", "environment"),
    ("Diagnostic", "path"),
    ("Diagnostic", "repair_op"),
    ("Diagnostic", "tool"),
    ("PublicDownloadTarget", "options"),
    ("Estimate", "online_only_digest"),
    ("Estimate", "online_only_references"),
    ("Estimate", "removal_targets"),
    ("Estimate", "retains_combined_kit"),
    ("DownloadRerun", "licences"),
    ("CoverageOutcome", "bands_unavailable"),
    ("CoverageOutcome", "summary"),
    ("LibraryScanFile", "online_only"),
    ("LibraryScanProposal", "existing"),
    ("LibraryScanProposal", "existing_person_id"),
    ("OperationDescription", "destructive"),
    ("OperationDescription", "destructive_allowed"),
    ("BrowseEntry", "size_bytes"),
    ("LibraryAvatarUpdate", "avatar"),
    ("LibraryReadiness", "coordinate_sorted"),
    ("LibraryReadiness", "catalog_reference"),
    ("LibraryReadiness", "reference_download_bytes"),
    ("LibraryFile", "sex_pending"),
    ("LibraryFile", "sex_refreshing"),
    ("LibraryFile", "person_sources_complete"),
    ("LibraryFile", "active_job"),
    ("Job", "exit_code"),
    ("JobOrigin", "position"),
    ("JobOrigin", "total"),
    ("CoverageSummary", "n_gaps_excluded"),
    ("CoverageSummary", "paired"),
    ("VariantPage", "disclaimer"),
}
INITIALISMS = {
    "id": "ID",
    "ids": "IDs",
    "vcf": "VCF",
    "ok": "OK",
    "pct": "Pct",
    "eta": "Eta",
    "etag": "ETag",
    "openapi": "OpenAPI",
}
# Preserve the existing library JSON byte order, not the jobs package's order.
# Properties still come from the schema; newly added properties follow these.
FIELD_ORDER = {
    ("library", "LibraryReadiness"): (
        "index",
        "index_blocker",
        "variant_problem",
        "variant_check_pending",
        "plain_vcf",
        "quick_compress",
        "quick_sort",
        "fastq_uncompressed",
        "coordinate_sorted",
        "repairs",
        "possible_source_names",
    ),
    ("library", "LibraryFile"): (
        "id",
        "name",
        "kind",
        "size_bytes",
        "status",
        "generation",
        "build",
        "ref",
        "depth",
        "depth_estimated",
        "coverage",
        "sex",
        "sex_evidence",
        "observed_sex",
        "caller",
        "kit",
        "location",
        "folder",
        "readiness",
        "selection",
        "compressed_copy_id",
        "job",
        "source_ids",
        "result_ids",
        "sources_complete",
        "origin",
        "primary",
    ),
    ("library", "LibraryPerson"): (
        "id",
        "name",
        "files",
        "note",
        "relationship",
        "first_tested",
        "folder",
        "location",
        "avatar",
        "sex_evidence",
        "catalog_unreadable",
    ),
    ("library", "CoverageSummary"): (
        "job_id",
        "scope",
        "region",
        "sampled",
        "depth_method",
        "breadth_method",
        "n_gaps_excluded",
        "mean_depth",
        "mapped_pct",
        "read_length",
        "paired",
        "sex_evidence",
        "chromosomes",
    ),
}
LIBRARY_FILE_INTERNAL_FIELDS = """
	// Native scanner metadata, not public response properties.
	OnlineOnly   bool     `json:"-"`
	RefSignature string   `json:"-"`
	CompanionIDs []string `json:"-"`

	// Withhold from remote publication when enclosing catalog metadata is unreadable.
	withholdRemote bool
"""
ORDERING_FIELDS = """
	// Private ordering metadata; never serialized to public HTTP JSON.
	createdSeq  uint64
	createdNs   int64
	finishedSeq uint64
	finishedNs  int64
"""


def field_name(name: str) -> str:
    return "".join(INITIALISMS.get(part, part.capitalize()) for part in name.split("_"))


def go_type(schema: dict[str, Any], names: dict[str, str]) -> str:
    """Reject unrepresentable shapes rather than silently weakening their types."""
    if not schema:
        return "any"
    allowed = {
        "$ref",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "const",
        "enum",
        "format",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "pattern",
        "description",
        "title",
    }
    if unknown := schema.keys() - allowed:
        raise ValueError(f"Unsupported schema keywords: {sorted(unknown)}")
    if "$ref" in schema:
        ref = schema["$ref"]
        prefix = "#/$defs/"
        if not ref.startswith(prefix) or ref[len(prefix) :] not in names:
            raise ValueError(f"Unmapped response reference: {ref}")
        return names[ref[len(prefix) :]]
    if "anyOf" in schema:
        variants = schema["anyOf"]
        non_null = [item for item in variants if item != {"type": "null"}]
        types = {go_type(item, names) for item in non_null}
        # RepairHint.params accepts string or boolean values. Go has no union
        # scalar; retain the existing map[string]any representation.
        if types == {"string", "bool"}:
            return "any"
        if len(types) != 1:
            raise ValueError(f"Unsupported response union: {schema}")
        result = types.pop()
        return "*" + result if len(non_null) != len(variants) else result
    typ = schema.get("type")
    if "const" in schema or "enum" in schema:
        values = schema.get("enum", [schema.get("const")])
        if all(isinstance(value, str) for value in values):
            return "string"
        if all(isinstance(value, bool) for value in values):
            return "bool"
        raise ValueError(f"Unsupported response literal: {schema}")
    if typ == "array":
        return "[]" + go_type(schema["items"], names)
    if typ == "object" and "properties" not in schema:
        additional = schema.get("additionalProperties", {})
        if not isinstance(additional, dict):
            raise ValueError(f"Unsupported response map: {schema}")
        return "map[string]" + go_type(additional, names)
    primitives = {
        "string": "string",
        "boolean": "bool",
        "integer": "int",
        "number": "float64",
    }
    if typ in primitives:
        return primitives[typ]
    raise ValueError(f"Unsupported response shape: {schema}")


def render(defs: dict[str, Any], names: dict[str, str], package: str) -> str:
    outcome_models = (
        COVERAGE_OUTCOME_MODELS
        if package == "jobs" and "CoverageOutcome" in names
        else {}
    )
    selected = {name: defs[name] for name in names.keys() | outcome_models.keys()}
    external = EXTERNAL_REFERENCES.get(package, {})
    references = external | names
    outcome_references = references | outcome_models
    external_packages = {reference.split(".", 1)[0] for reference in external.values()}
    digest = hashlib.sha256(json.dumps(selected, sort_keys=True).encode()).hexdigest()
    lines = [
        "// Code generated by scripts/gen_go_responses.py; DO NOT EDIT.",
        f"// Source: {SCHEMA.as_posix()}",
        f"// Selected schema SHA256: {digest}",
        "",
        f"package {package}",
        "",
    ]
    import_at = len(lines)
    imports: set[str] = set()
    for name, go_name in (*names.items(), *outcome_models.items()):
        definition = defs[name]
        if definition.get("type") != "object" or "properties" not in definition:
            raise ValueError(f"Expected response object: {name}")
        required = set(definition.get("required", []))
        fields = []
        properties = definition["properties"]
        preferred = FIELD_ORDER.get((package, name), ())
        ordered_keys = sorted(
            properties,
            key=lambda key: (
                preferred.index(key) if key in preferred else len(preferred)
            ),
        )
        outcome_nested = go_name in outcome_models.values()
        if (package, name) in ALPHABETICAL_MODELS or outcome_nested:
            ordered_keys = sorted(properties)
        for key in ordered_keys:
            prop = properties[key]
            # RepairHint remains open: retain arbitrary schema-valid nested keys and
            # the native map writer's bytes rather than narrowing to a closed struct.
            if package == "library" and name == "LibraryReadiness" and key == "repairs":
                if prop != {"type": "array", "items": {"$ref": "#/$defs/RepairHint"}}:
                    raise ValueError("Expected LibraryReadiness repairs reference")
                typ = "[]any"
            elif package == "jobs" and name == "Diagnostic" and key == "repair":
                if prop != {"$ref": "#/$defs/RepairHint"}:
                    raise ValueError("Expected Diagnostic repair reference")
                typ = "map[string]any"
            elif package == "jobs" and name == "DiskEstimate" and key == "components":
                # Dynamic integer costs retain the former map decoder's numbers.
                if prop != {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                }:
                    raise ValueError("Expected DiskEstimate integer components")
                typ = "map[string]float64"
            elif package == "jobs" and name == "CoverageOutcome" and key == "summary":
                if prop != {"$ref": "#/$defs/CoverageSummary"}:
                    raise ValueError("Expected CoverageOutcome summary reference")
                typ = go_type(prop, outcome_references)
            else:
                typ = go_type(
                    prop, outcome_references if outcome_nested else references
                )
            if key in INT64_FIELDS and typ in {"int", "*int"}:
                typ = typ.replace("int", "int64")
            if key == "kind" and name in {
                "Job",
                "JobDetail",
                "OperationSummary",
                "OperationDescription",
            }:
                if typ != "string":
                    raise ValueError(f"Expected string kind: {name}")
                typ = "Kind"
            if (name, key) in FLOAT64_INTEGER_FIELDS and typ in {
                "int",
                "*int",
                "int64",
                "*int64",
            }:
                typ = typ.replace("int64", "float64").replace("int", "float64")
            if name == "LibraryFile" and key in {"kind", "status", "origin"}:
                if typ != "string":
                    raise ValueError(f"Expected string file field: {key}")
                typ = {"kind": "FileKind", "status": "FileStatus", "origin": "Origin"}[
                    key
                ]
            if key == "status" and package == "jobs":
                if typ != "string":
                    raise ValueError(f"Expected string status: {name}")
                typ = "Status"
            if key not in required and not typ.startswith(("*", "[]", "map[")):
                if (
                    "$ref" in prop
                    or typ == "float64"
                    or outcome_nested
                    or key in {"bytes_done", "bytes_total"}
                    or (name, key) in POINTER_FIELDS
                ):
                    typ = "*" + typ
            if (name, key) in POINTER_FIELDS and not typ.startswith("*"):
                typ = "*" + typ
            imports.update(name for name in external_packages if f"{name}." in typ)
            tag = key + (",omitempty" if key not in required else "")
            go_field = field_name(key)
            if name == "LibraryReadiness" and key == "possible_source_names":
                go_field = "PossibleSources"
            fields.append((go_field, typ, f'`json:"{tag}"`'))
        name_width = max(len(field[0]) for field in fields)
        type_width = max(len(field[1]) for field in fields)
        lines.extend(
            [
                f"// {go_name} is the {name} response schema definition.",
                f"type {go_name} struct {{",
            ]
        )
        for field, typ, tag in fields:
            lines.append(f"\t{field:<{name_width}} {typ:<{type_width}} {tag}")
        if name == "LibraryFile":
            lines.extend(LIBRARY_FILE_INTERNAL_FIELDS.rstrip().splitlines())
        if name in {"JobSummary", "JobDetail"}:
            lines.extend(ORDERING_FIELDS.rstrip().splitlines())
        lines.extend(["}", ""])
    # Keep the Go quotes inside the f-string: a bare "import {...}" reads as an
    # embedded Python import and makes unrelated changes select this file's tests.
    module = "github.com/WGSExtract/wgsextract-cli/daemon/internal"
    if len(imports) == 1:
        lines[import_at:import_at] = [
            f'import "{module}/{min(imports)}"',
            "",
        ]
    elif imports:
        lines[import_at:import_at] = [
            "import (",
            *(f'\t"{module}/{name}"' for name in sorted(imports)),
            ")",
            "",
        ]
    return "\n".join(lines)


def artifacts(root: Path | None = None) -> dict[Path, str]:
    root = root or ROOT
    defs = json.loads((root / SCHEMA).read_text(encoding="utf-8"))["$defs"]
    generated = JOBS.keys() | LIBRARY.keys() | SERVER.keys()
    skipped = NON_RESPONSES | PENDING_MODELS
    if overlap := (generated & skipped) | (NON_RESPONSES & PENDING_MODELS):
        raise ValueError(f"Go response definitions classified twice: {sorted(overlap)}")
    if unknown := defs.keys() - generated - skipped:
        raise ValueError(f"Unclassified Go response definitions: {sorted(unknown)}")
    if missing := (generated | skipped) - defs.keys():
        raise ValueError(f"Missing Go response definitions: {sorted(missing)}")
    return {
        root / "daemon/internal/jobs/responses_generated.go": render(
            defs, JOBS, "jobs"
        ),
        root / "daemon/internal/library/responses_generated.go": render(
            defs, LIBRARY, "library"
        ),
        root / "daemon/internal/server/responses_generated.go": render(
            defs, SERVER, "server"
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    stale = []
    for path, expected in artifacts().items():
        if args.check:
            actual = path.read_text(encoding="utf-8") if path.exists() else ""
            if actual != expected:
                relative = path.relative_to(ROOT).as_posix()
                stale.append(relative)
                print(
                    "".join(
                        difflib.unified_diff(
                            actual.splitlines(True),
                            expected.splitlines(True),
                            fromfile=relative,
                            tofile="generated",
                        )
                    )
                )
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(expected, encoding="utf-8", newline="\n")
    if stale:
        parser.exit(
            1, "Stale Go responses; run scripts/regen.py:\n" + "\n".join(stale) + "\n"
        )


if __name__ == "__main__":
    main()
