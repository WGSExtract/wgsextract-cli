"""Native response generation preserves the checked-in schema contract (#2839)."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def schema_defs() -> dict:
    from scripts import gen_go_responses

    return json.loads((ROOT / gen_go_responses.SCHEMA).read_text(encoding="utf-8"))[
        "$defs"
    ]


@pytest.mark.parametrize(
    "relative",
    [
        "daemon/internal/jobs/responses_generated.go",
        "daemon/internal/library/responses_generated.go",
        "daemon/internal/server/responses_generated.go",
    ],
)
def test_go_response_models_are_fresh(relative: str) -> None:
    from scripts import gen_go_responses

    path = ROOT / relative
    assert path.read_text(encoding="utf-8") == gen_go_responses.artifacts()[path]


@pytest.mark.parametrize("package", ["jobs", "library", "server"])
def test_go_response_generation_is_idempotent_and_check_does_not_write(
    package: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import gen_go_responses

    schema = tmp_path / gen_go_responses.SCHEMA
    schema.parent.mkdir(parents=True)
    schema.write_bytes((ROOT / gen_go_responses.SCHEMA).read_bytes())
    monkeypatch.setattr(gen_go_responses, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["gen_go_responses.py"])
    gen_go_responses.main()
    first = {path: path.read_bytes() for path in gen_go_responses.artifacts(tmp_path)}
    gen_go_responses.main()
    assert {path: path.read_bytes() for path in first} == first

    monkeypatch.setattr("sys.argv", ["gen_go_responses.py", "--check"])
    gen_go_responses.main()
    stale = tmp_path / f"daemon/internal/{package}/responses_generated.go"
    stale.write_text("stale\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        gen_go_responses.main()
    assert exc.value.code == 1
    assert "Stale Go responses" in capsys.readouterr().err
    assert stale.read_text(encoding="utf-8") == "stale\n"


def test_schema_fields_types_and_requiredness_drive_go_models() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    defs["Health"]["properties"]["count"] = {"type": "integer"}
    defs["Health"]["properties"]["ok"] = {"type": "string"}
    defs["Health"]["required"].remove("version")
    rendered = gen_go_responses.render(defs, {"Health": "Health"}, "server")
    assert 'Count   int    `json:"count,omitempty"`' in rendered
    assert 'OK      string `json:"ok"`' in rendered
    assert 'Version string `json:"version,omitempty"`' in rendered


def test_new_schema_definition_must_be_accounted_for(tmp_path: Path) -> None:
    from scripts import gen_go_responses

    definitions = schema_defs()
    definitions["FutureEnvelope"] = {"type": "object"}
    schema = tmp_path / gen_go_responses.SCHEMA
    schema.parent.mkdir(parents=True)
    schema.write_text(json.dumps({"$defs": definitions}), encoding="utf-8")
    with pytest.raises(ValueError, match="Unclassified Go response.*FutureEnvelope"):
        gen_go_responses.artifacts(tmp_path)


def test_native_index_schema_edit_fails_generated_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import gen_go_responses

    schema = tmp_path / gen_go_responses.SCHEMA
    schema.parent.mkdir(parents=True)
    doc = json.loads((ROOT / gen_go_responses.SCHEMA).read_text(encoding="utf-8"))
    schema.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(gen_go_responses, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["gen_go_responses.py"])
    gen_go_responses.main()

    doc["$defs"]["Index"]["properties"]["new_path"] = {"type": "string"}
    schema.write_text(json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["gen_go_responses.py", "--check"])
    with pytest.raises(SystemExit) as exc:
        gen_go_responses.main()
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert "daemon/internal/server/responses_generated.go" in output.err
    assert "--- daemon/internal/server/responses_generated.go\n" in output.out
    assert 'json:"new_path,omitempty"' in output.out


def test_browse_size_preserves_optional_int64_and_kind_union() -> None:
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(
        schema_defs(), gen_go_responses.LIBRARY, "library"
    )
    assert 'SizeBytes   *int64 `json:"size_bytes,omitempty"`' in rendered
    assert 'Kind        string `json:"kind"`' in rendered


def test_disk_reservation_preserves_required_nullable_int64() -> None:
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(
        schema_defs(), gen_go_responses.LIBRARY, "library"
    )
    assert 'ReservedBytes      *int64 `json:"reserved_bytes"`' in rendered
    assert 'KnownReservedBytes int64  `json:"known_reserved_bytes"`' in rendered
    assert 'FreeBytes          int64  `json:"free_bytes"`' in rendered
    assert 'TotalBytes         int64  `json:"total_bytes"`' in rendered


def test_mutation_response_requiredness_comes_from_schema() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    registration = rendered.split("type LibraryRegistration struct {", 1)[1].split(
        "}", 1
    )[0]
    assert 'PersonID string `json:"person_id"`' in " ".join(registration.split())
    assert 'FileID string `json:"file_id"`' in " ".join(registration.split())
    assert 'Version string `json:"version,omitempty"`' in " ".join(registration.split())
    assert 'Deleted []string `json:"deleted,omitempty"`' in " ".join(rendered.split())

    defs["LibraryRegistration"]["required"].append("version")
    changed = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    registration = changed.split("type LibraryRegistration struct {", 1)[1].split(
        "}", 1
    )[0]
    assert 'Version string `json:"version"`' in " ".join(registration.split())


def test_avatar_preserves_timestamp_width_and_entity_tag_name() -> None:
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(
        schema_defs(), {"LibraryAvatar": "LibraryAvatar"}, "library"
    )
    assert 'Mtime     int64  `json:"mtime"`' in rendered
    assert 'ETag      string `json:"etag"`' in rendered
    assert 'Removable bool   `json:"removable"`' in rendered


def test_removable_outputs_preserve_required_slices_and_int64_size() -> None:
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(
        schema_defs(), gen_go_responses.LIBRARY, "library"
    )
    assert 'SizeBytes int64    `json:"size_bytes"`' in rendered
    assert 'Indexes   []string `json:"indexes"`' in rendered
    assert 'Files              []LibraryRemovableFile `json:"files"`' in rendered
    assert (
        'DestructiveAllowed bool                   `json:"destructive_allowed"`'
        in rendered
    )


def test_library_coverage_preserves_pointer_semantics_and_field_order() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    coverage = rendered.split("type CoverageSummary struct {", 1)[1].split("}", 1)[0]
    assert (
        'NGapsExcluded *bool                `json:"n_gaps_excluded,omitempty"`'
        in coverage
    )
    assert 'Paired        *bool                `json:"paired,omitempty"`' in coverage
    assert (
        'MeanDepth     *float64             `json:"mean_depth,omitempty"`' in coverage
    )
    assert (
        'SexEvidence   *LibrarySex          `json:"sex_evidence,omitempty"`' in coverage
    )
    assert 'Chromosomes   []CoverageChromosome `json:"chromosomes"`' in coverage
    assert coverage.index('json:"region,') < coverage.index('json:"sampled"')
    assert coverage.index('json:"sex_evidence,') < coverage.index('json:"chromosomes"')

    jobs = gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")
    coverage = jobs.split("type CoverageSummary struct {", 1)[1].split("}", 1)[0]
    assert coverage.index('json:"chromosomes"') < coverage.index('json:"region,')


def test_library_coverage_order_metadata_does_not_freeze_schema_fields() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    defs["CoverageSummary"]["properties"]["new_field"] = {"type": "string"}
    del defs["CoverageSummary"]["properties"]["region"]
    defs["CoverageSummary"]["required"].append("new_field")
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    coverage = rendered.split("type CoverageSummary struct {", 1)[1].split("}", 1)[0]
    assert 'NewField      string               `json:"new_field"`' in coverage
    assert 'json:"region' not in coverage
    assert coverage.index('json:"chromosomes"') < coverage.index('json:"new_field"')


def test_schema_constraint_drift_changes_generated_fingerprint() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    original = gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")
    defs["JobProgress"]["properties"]["fraction"]["maximum"] = 1
    changed = gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")
    assert original != changed
    assert original.splitlines()[3:] == changed.splitlines()[3:]


@pytest.mark.parametrize(
    "shape, message",
    [
        ({"$ref": "#/$defs/Unknown"}, "Unmapped response reference"),
        ({"oneOf": [{"type": "string"}]}, "Unsupported schema keywords"),
        (
            {"anyOf": [{"type": "string"}, {"type": "integer"}]},
            "Unsupported response union",
        ),
    ],
)
def test_unrepresentable_schema_drift_fails_generation(
    shape: dict, message: str
) -> None:
    from scripts import gen_go_responses

    with pytest.raises(ValueError, match=message):
        gen_go_responses.go_type(shape, gen_go_responses.JOBS)


def test_library_selection_requiredness_comes_from_schema() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    defs["LibrarySelection"]["required"].remove("file_version")
    rendered = gen_go_responses.render(
        defs, {"LibrarySelection": "LibrarySelection"}, "library"
    )
    assert 'FileVersion string `json:"file_version,omitempty"`' in rendered
    assert 'Root        string `json:"root"`' in rendered


def test_library_inventory_envelopes_preserve_references_and_field_order() -> None:
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(
        schema_defs(), gen_go_responses.LIBRARY, "library"
    )
    person = rendered.split("type LibraryPerson struct {", 1)[1].split("}", 1)[0]
    fields = [line.split() for line in person.splitlines() if line.strip()]
    assert ["Files", "[]LibraryFile", '`json:"files"`'] in fields
    assert ["Avatar", "*LibraryAvatar", '`json:"avatar,omitempty"`'] in fields
    assert person.index('json:"avatar,') < person.index('json:"sex_evidence,')
    assert "type LibraryFile struct" in rendered
    inventory = rendered.split("type Library struct {", 1)[1].split("}", 1)[0]
    # gofmt realigns every column when a longer field name is added.
    fields = [line.split() for line in inventory.splitlines() if line.strip()]
    assert fields[:3] == [
        ["People", "[]LibraryPerson", '`json:"people"`'],
        ["Unassigned", "[]LibraryFile", '`json:"unassigned"`'],
        ["Unlisted", "[]LibraryFile", '`json:"unlisted"`'],
    ]


def test_library_person_order_metadata_still_follows_schema_changes() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    defs["LibraryPerson"]["properties"]["new_field"] = {"type": "string"}
    del defs["LibraryPerson"]["properties"]["location"]
    defs["LibraryPerson"]["required"].append("note")
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    person = rendered.split("type LibraryPerson struct {", 1)[1].split("}", 1)[0]
    fields = [line.split() for line in person.splitlines() if line.strip()]
    assert ["Note", "string", '`json:"note"`'] in fields
    assert ["NewField", "string", '`json:"new_field,omitempty"`'] in fields
    assert 'json:"location' not in person
    assert person.index('json:"catalog_unreadable,') < person.index('json:"new_field,')


def test_operations_envelope_uses_existing_job_summaries() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, gen_go_responses.SERVER, "server")
    assert 'Ops []jobs.OperationSummary `json:"ops"`' in rendered
    assert '"github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"' in rendered
    defs["Operations"]["required"].remove("ops")
    changed = gen_go_responses.render(defs, gen_go_responses.SERVER, "server")
    assert 'Ops []jobs.OperationSummary `json:"ops,omitempty"`' in changed


def test_library_suggestions_preserve_map_order_and_number_representation() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, gen_go_responses.SERVER, "server")
    suggestion = rendered.split("type LibrarySuggestion struct {", 1)[1].split("}", 1)[
        0
    ]
    assert 'Compared   float64                     `json:"compared"`' in suggestion
    assert 'Reason     *string                     `json:"reason"`' in suggestion
    assert 'Status     string                      `json:"status"`' in suggestion
    assert suggestion.index('json:"compared"') < suggestion.index('json:"incomplete"')
    assert suggestion.index('json:"matches"') < suggestion.index('json:"reason"')
    assert suggestion.index('json:"reason"') < suggestion.index('json:"status"')
    evidence = rendered.split("type LibrarySuggestionEvidence struct {", 1)[1].split(
        "}", 1
    )[0]
    assert 'SharedSites       float64 `json:"shared_sites"`' in evidence
    assert evidence.index('json:"chromosomes"') < evidence.index('json:"confidence"')
    defs["LibrarySuggestion"]["properties"]["aaa"] = {"type": "string"}
    defs["LibrarySuggestion"]["required"].append("aaa")
    changed = gen_go_responses.render(defs, gen_go_responses.SERVER, "server")
    suggestion = changed.split("type LibrarySuggestion struct {", 1)[1].split("}", 1)[0]
    assert suggestion.index('json:"aaa"') < suggestion.index('json:"compared"')


@pytest.mark.parametrize(
    "name, reference", [("Jobs", "JobSummary"), ("DetailedJobs", "JobDetail")]
)
def test_job_list_envelopes_use_generated_job_references(
    name: str, reference: str
) -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, {name: name}, "server")
    assert f'Jobs []jobs.{reference} `json:"jobs"`' in rendered
    assert (
        'import "github.com/WGSExtract/wgsextract-cli/daemon/internal/jobs"' in rendered
    )
    defs[name]["required"].remove("jobs")
    changed = gen_go_responses.render(defs, {name: name}, "server")
    assert f'Jobs []jobs.{reference} `json:"jobs,omitempty"`' in changed


def test_job_history_removed_list_requiredness_comes_from_schema() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    names = {"JobHistoryRemoved": "JobHistoryRemoved"}
    rendered = gen_go_responses.render(defs, names, "server")
    assert 'Removed []string `json:"removed"`' in rendered
    defs["JobHistoryRemoved"]["required"].remove("removed")
    changed = gen_go_responses.render(defs, names, "server")
    assert 'Removed []string `json:"removed,omitempty"`' in changed


def test_avatar_mutations_preserve_required_pointer_and_map_order() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    names = {
        name: name
        for name in ("LibraryAvatar", "LibraryAvatarUpdate", "LibraryAvatarRemoval")
    }
    rendered = gen_go_responses.render(defs, names, "library")
    assert 'Avatar *LibraryAvatar `json:"avatar"`' in rendered
    removal = rendered.split("type LibraryAvatarRemoval struct {", 1)[1].split("}", 1)[
        0
    ]
    assert 'Avatar  *LibraryAvatar `json:"avatar"`' in removal
    assert 'Removed bool           `json:"removed"`' in removal
    assert removal.index('json:"avatar"') < removal.index('json:"removed"')
    defs["LibraryAvatarRemoval"]["properties"]["aaa"] = {"type": "string"}
    defs["LibraryAvatarRemoval"]["required"].remove("removed")
    changed = gen_go_responses.render(defs, names, "library")
    removal = changed.split("type LibraryAvatarRemoval struct {", 1)[1].split("}", 1)[0]
    assert 'Removed bool           `json:"removed,omitempty"`' in removal
    assert removal.index('json:"aaa,') < removal.index('json:"avatar"')


@pytest.mark.parametrize(
    "change",
    [
        {"extra": "worker"},
        {"op": None},
        {"kind": "analysis"},
        {"certification": "verified"},
        {"params": None},
        {"destructive": None},
        {"destructive_allowed": "false"},
    ],
)
def test_operation_description_schema_rejects_invalid_shapes(change: dict) -> None:
    from jsonschema import ValidationError

    from tests.server_contract_validation import validate

    description = {
        "op": "inspect",
        "kind": "query",
        "summary": "",
        "certification": "Tested",
        "command": "inspect",
        "params": {},
    }
    with pytest.raises(ValidationError):
        validate(description | change, "OperationDescription")


def test_capabilities_preserve_alphabetical_nullable_map_numbers() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    assert defs["Capabilities"]["additionalProperties"] is False
    rendered = gen_go_responses.render(defs, {"Capabilities": "Capabilities"}, "jobs")
    assert 'Architecture *string  `json:"architecture"`' in rendered
    assert 'Gpu          *string  `json:"gpu"`' in rendered
    assert 'LogicalCpus  *float64 `json:"logical_cpus"`' in rendered
    assert 'MemoryBytes  *float64 `json:"memory_bytes"`' in rendered
    assert rendered.index("Architecture") < rendered.index("Gpu")
    assert rendered.index("Gpu") < rendered.index("LogicalCpus")
    defs["Capabilities"]["properties"]["added"] = {"type": "string"}
    rendered = gen_go_responses.render(defs, {"Capabilities": "Capabilities"}, "jobs")
    assert 'Added        string   `json:"added,omitempty"`' in rendered


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"architecture": None, "gpu": None, "logical_cpus": None},
        {
            "architecture": None,
            "gpu": None,
            "logical_cpus": "unknown",
            "memory_bytes": None,
        },
        {
            "architecture": None,
            "gpu": None,
            "logical_cpus": None,
            "memory_bytes": None,
            "extra": "worker",
        },
    ],
)
def test_capabilities_schema_rejects_former_object_only_shapes(value: dict) -> None:
    from tests.server_contract_validation import _response_validator

    assert not _response_validator("Capabilities").is_valid(value)


def test_library_file_preserves_native_representation_and_schema_drift() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    assert defs["LibraryFile"]["additionalProperties"] is False
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    file = rendered.split("type LibraryFile struct {", 1)[1].split("}", 1)[0]
    for declaration in (
        "Kind                  FileKind",
        "Status                FileStatus",
        "SizeBytes             int64",
        "SexPending            *bool",
        "ActiveJob             *string",
        "YSexEvidence          *LibrarySex",
    ):
        assert declaration in file
    assert file.index('json:"selection,') < file.index('json:"source_ids,')
    defs["LibraryFile"]["properties"]["new_field"] = {"type": "string"}
    defs["LibraryFile"]["required"].append("build")
    changed = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    assert 'json:"new_field,omitempty"' in changed
    assert 'json:"build"' in changed


@pytest.mark.parametrize(
    "value",
    [
        {
            "id": "f",
            "name": "a",
            "kind": "BAM",
            "size_bytes": 0,
            "status": "ready",
            "extra": True,
        },
        {"id": "f", "name": "a", "kind": "BAM", "size_bytes": 0},
        {"id": "f", "name": "a", "kind": "BAM", "size_bytes": 0.5, "status": "ready"},
        {
            "id": "f",
            "name": "a",
            "kind": "BAM",
            "size_bytes": 0,
            "status": "being_made",
        },
        {
            "id": "f",
            "name": "a",
            "kind": "BAM",
            "size_bytes": 0,
            "status": "ready",
            "sex_pending": None,
        },
    ],
)
def test_library_file_schema_rejects_invalid_shapes(value: dict) -> None:
    from tests.server_contract_validation import _response_validator

    assert not _response_validator("LibraryFile").is_valid(value)


def test_library_readiness_keeps_open_repairs_and_native_order() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    assert defs["LibraryReadiness"]["additionalProperties"] is False
    assert defs["RepairHint"].get("additionalProperties") is not False
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    readiness = rendered.split("type LibraryReadiness struct {", 1)[1].split("}", 1)[0]
    assert "Repairs                []any" in readiness
    assert "PossibleSources        []string" in readiness
    assert "CatalogReference       *string" in readiness
    assert "ReferenceDownloadBytes *int64" in readiness
    assert readiness.index('json:"index,') < readiness.index('json:"repairs,')
    defs["LibraryReadiness"]["properties"]["repairs"]["items"] = {"type": "string"}
    with pytest.raises(ValueError, match="repairs reference"):
        gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")


@pytest.mark.parametrize(
    "value",
    [
        {"extra": True},
        {"index": "unknown"},
        {"coordinate_sorted": None},
        {"plain_vcf": "yes"},
        {"reference_download_bytes": 0.5},
        {"catalog_reference": "ready"},
        {"possible_source_names": [1]},
        {"repairs": [{"op": "vcf/sort", "path": "a", "params": {"new_copy": 1}}]},
    ],
)
def test_library_readiness_schema_rejects_invalid_shapes(value: dict) -> None:
    from tests.server_contract_validation import _response_validator

    assert not _response_validator("LibraryReadiness").is_valid(value)


def test_library_readiness_schema_preserves_open_repair_properties() -> None:
    from tests.server_contract_validation import _response_validator

    assert _response_validator("LibraryReadiness").is_valid(
        {
            "repairs": [
                {
                    "op": "vcf/sort",
                    "path": "a",
                    "params": {"new_copy": False},
                    "extra": {"nested": None},
                }
            ]
        }
    )


def test_coverage_outcome_preserves_map_bytes_with_closed_core() -> None:
    from scripts import gen_go_responses
    from tests.server_contract_validation import validate

    defs = schema_defs()
    for name in (
        "CoverageOutcome",
        "CoverageBands",
        "CoverageBandRow",
        "CoverageSummary",
        "CoverageChromosome",
        "LibrarySex",
    ):
        assert defs[name]["additionalProperties"] is False
    value = {
        "summary": {
            "job_id": "",
            "scope": "region",
            "sampled": False,
            "chromosomes": [{"name": "chr1", "depth": 0, "breadth_pct": 0}],
            "region": "",
            "sex_evidence": {
                "value": "",
                "method": "",
                "confidence": "low",
                "declared": False,
            },
        },
        "bands": {"n_gaps_excluded": False, "rows": [{"name": "", "fractions": []}]},
        "bands_unavailable": False,
    }
    validate(value, "CoverageOutcome")
    validate(value["summary"], "CoverageSummary")
    defs["CoverageOutcome"]["properties"]["summary"] = {"type": "string"}
    with pytest.raises(ValueError, match="summary reference"):
        gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CoverageOutcome", {}),
        ("CoverageOutcome", {"summary": None}),
        (
            "CoverageOutcome",
            {
                "summary": {
                    "job_id": "",
                    "scope": "unknown",
                    "sampled": False,
                    "chromosomes": [],
                }
            },
        ),
        (
            "CoverageOutcome",
            {
                "summary": {
                    "job_id": "",
                    "scope": "whole_file",
                    "sampled": False,
                    "chromosomes": [],
                },
                "bands_unavailable": None,
            },
        ),
        (
            "CoverageOutcome",
            {
                "summary": {
                    "job_id": "",
                    "scope": "whole_file",
                    "sampled": False,
                    "chromosomes": [],
                },
                "extra": True,
            },
        ),
        ("CoverageBands", {"rows": []}),
        ("CoverageBands", {"n_gaps_excluded": False}),
        ("CoverageBands", {"n_gaps_excluded": False, "rows": None}),
        ("CoverageBands", {"n_gaps_excluded": False, "rows": [], "extra": None}),
        ("CoverageBandRow", {"name": ""}),
        ("CoverageBandRow", {"fractions": []}),
        ("CoverageBandRow", {"name": "", "fractions": [None]}),
        ("CoverageBandRow", {"name": "", "fractions": [], "extra": None}),
    ],
)
def test_coverage_response_schema_rejects_invalid_shapes(
    name: str, value: dict
) -> None:
    from tests.server_contract_validation import _response_validator

    assert not _response_validator(name).is_valid(value)


@pytest.mark.parametrize(
    "name", ["WorkingCopyView", "WorkingCopies", "WorkingCopyRemoved"]
)
def test_working_copy_models_close_only_audited_definitions(name: str) -> None:
    from scripts import gen_go_responses
    from tests.server_contract_validation import _response_validator

    assert name in gen_go_responses.JOBS
    valid = {
        "WorkingCopyView": {
            "id": "",
            "source": "",
            "bytes": 0,
            "last_used": 1.25,
            "in_use": False,
        },
        "WorkingCopies": {
            "mode": "auto",
            "idle_hours": 1.5,
            "max_size_gib": 2.5,
            "copies": [],
        },
        "WorkingCopyRemoved": {"removed": False},
    }[name]
    validator = _response_validator(name)
    validator.validate(valid)
    assert not validator.is_valid({**valid, "extra": "worker"})
    for key in valid:
        assert not validator.is_valid(
            {field: value for field, value in valid.items() if field != key}
        )
        assert not validator.is_valid({**valid, key: None})
    assert schema_defs()["WorkingCopyUsage"].get("additionalProperties") is not False


def test_working_copy_generator_preserves_map_order_and_numeric_representation() -> (
    None
):
    from scripts import gen_go_responses

    rendered = gen_go_responses.render(schema_defs(), gen_go_responses.JOBS, "jobs")
    row = rendered.split("type WorkingCopyView struct {", 1)[1].split("}", 1)[0]
    assert 'Bytes    float64 `json:"bytes"`' in row
    assert (
        row.index('json:"bytes"')
        < row.index('json:"id"')
        < row.index('json:"in_use"')
        < row.index('json:"last_used"')
        < row.index('json:"source"')
    )
    envelope = rendered.split("type WorkingCopies struct {", 1)[1].split("}", 1)[0]
    assert 'Copies     []WorkingCopyView `json:"copies"`' in envelope
    assert "omitempty" not in row + envelope


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (
            "CoverageSummary",
            {
                "job_id": "",
                "scope": "targets",
                "sampled": False,
                "chromosomes": [],
                "extra": None,
            },
        ),
        ("CoverageChromosome", {"name": "chr1", "extra": None}),
        (
            "LibrarySex",
            {
                "value": "",
                "method": "",
                "confidence": "low",
                "declared": False,
                "extra": None,
            },
        ),
    ],
)
def test_coverage_core_schema_rejects_unknown_properties(
    name: str, value: dict
) -> None:
    from tests.server_contract_validation import _response_validator

    assert not _response_validator(name).is_valid(value)


def test_disk_estimate_closure_and_dynamic_components() -> None:
    from scripts import gen_go_responses
    from tests.server_contract_validation import _response_validator

    defs = schema_defs()
    valid = {
        "paths": [],
        "estimated_bytes": None,
        "available_bytes": None,
        "components": {"future": -1},
    }
    validator = _response_validator("DiskEstimate")
    validator.validate(valid)
    assert not validator.is_valid({**valid, "extra": True})
    for key in valid:
        assert not validator.is_valid(
            {field: value for field, value in valid.items() if field != key}
        )
    for bad in (None, True, "1", 1.5):
        assert not validator.is_valid({**valid, "components": {"future": bad}})
    rendered = gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")
    model = rendered.split("type DiskEstimate struct {", 1)[1].split("}", 1)[0]
    assert "AvailableBytes *float64" in model
    assert "EstimatedBytes *float64" in model
    assert "Components     map[string]float64" in model
    assert "omitempty" not in model
    assert (
        model.index('json:"available_bytes"')
        < model.index('json:"components"')
        < model.index('json:"estimated_bytes"')
        < model.index('json:"paths"')
    )
    defs["DiskEstimate"]["properties"]["components"] = {
        "type": "object",
        "additionalProperties": {"type": "string"},
    }
    with pytest.raises(ValueError, match="integer components"):
        gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")


def test_library_scan_models_are_closed_and_keep_map_representation() -> None:
    from scripts import gen_go_responses
    from tests.server_contract_validation import _response_validator

    defs = schema_defs()
    file = {
        "id": 0,
        "path": "",
        "name": "",
        "role": "",
        "origin": "lab",
        "size": 0,
        "folder": "",
        "include": False,
    }
    proposal = {
        "key": "",
        "kind": "genome",
        "name": "",
        "sample_id": "",
        "folder": "",
        "include": False,
        "lab_count": 0,
        "generated_count": 0,
        "files": [file],
    }
    result = {
        "schema": "",
        "scanned": [],
        "layout": "auto",
        "origin_mode": "auto",
        "depth": "quick",
        "entries": [proposal],
        "singlets": [],
    }
    for name, valid in {
        "LibraryScanFile": file,
        "LibraryScanProposal": proposal,
        "LibraryScanLimited": {"reason": "depth", "limit": 0},
        "LibraryScanResult": result,
        "LibraryQuickScan": {**result, "scan_id": "a" * 32},
        "LibraryScanProgress": {"folders": 0, "entries": 0, "files": 0},
        "LibraryImportItem": {"id": "", "name": "", "created": False, "added": []},
    }.items():
        validator = _response_validator(name)
        validator.validate(valid)
        assert not validator.is_valid({**valid, "extra": True}), name

    # Optional members are pointers, so explicit false and empty values survive.
    rendered = gen_go_responses.render(defs, gen_go_responses.JOBS, "jobs")
    models = {
        name: " ".join(
            rendered.split(f"type {name} struct {{", 1)[1].split("}")[0].split()
        )
        for name in ("LibraryScanFile", "LibraryScanProposal")
    }
    assert "OnlineOnly *bool" in models["LibraryScanFile"]
    assert "Size float64" in models["LibraryScanFile"]
    assert "ExistingPersonID *string" in models["LibraryScanProposal"]
    server = gen_go_responses.render(defs, gen_go_responses.SERVER, "server")
    assert "*jobs.LibraryScanResult" in server
    assert "[]jobs.LibraryImportItem" in server


def test_variant_page_is_closed_with_open_rows_and_map_order() -> None:
    from scripts import gen_go_responses
    from tests.server_contract_validation import _response_validator

    page = {"path": "", "rows": [{"future_column": [None]}], "next_cursor": None}
    validator = _response_validator("VariantPage")
    assert validator.is_valid(page)
    assert validator.is_valid({**page, "disclaimer": ""})
    assert not validator.is_valid({**page, "extra": 1})
    assert not validator.is_valid({**page, "rows": [None]})
    for field in page:
        assert not validator.is_valid({k: v for k, v in page.items() if k != field})

    rendered = gen_go_responses.render(schema_defs(), gen_go_responses.JOBS, "jobs")
    struct = rendered.split("type VariantPage struct {\n")[1].split("\n}")[0]
    # An empty disclaimer is valid, so only an absent one may be left out.
    assert [line.split() for line in struct.splitlines()] == [
        ["Disclaimer", "*string", '`json:"disclaimer,omitempty"`'],
        ["NextCursor", "*string", '`json:"next_cursor"`'],
        ["Path", "string", '`json:"path"`'],
        ["Rows", "[]map[string]any", '`json:"rows"`'],
    ]


def test_library_repair_target_generation_preserves_factory_wire_shape() -> None:
    from scripts import gen_go_responses

    defs = schema_defs()
    rendered = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    assert "type RepairTarget struct {\n" in rendered
    struct = rendered.split("type RepairTarget struct {\n")[1].split("\n}")[0]
    assert [line.split() for line in struct.splitlines()] == [
        ["Op", "string", '`json:"op"`'],
        ["Params", "map[string]any", '`json:"params"`'],
        ["Path", "string", '`json:"path"`'],
    ]
    assert defs["RepairTarget"].get("additionalProperties") is not False

    defs["RepairTarget"]["properties"]["path"] = {"type": "integer"}
    changed = gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library")
    assert 'Path   int            `json:"path"`' in changed
    # Constraint-only drift must also change the generated schema digest.
    defs = schema_defs()
    defs["RepairTarget"]["properties"]["op"]["enum"].append("future/repair")
    assert (
        gen_go_responses.render(defs, gen_go_responses.LIBRARY, "library") != rendered
    )


def test_closed_preflight_models_preserve_open_nested_data() -> None:
    from tests.server_contract_validation import _response_validator

    defs = schema_defs()
    for name in ("RepairHint", "RepairTarget", "OnlineOnlyDisclosure"):
        assert defs[name].get("additionalProperties") is not False
    target = {
        "kind": "resource",
        "id": "x",
        "label": "X",
        "options": {"build": "hg38", "future": False},
    }
    issue = {
        "code": "x",
        "field": "path",
        "severity": "error",
        "message": "missing",
        "download": target,
        "repair": {"op": "ref/get", "path": "", "params": {}, "future": [None]},
    }
    estimate = {
        "ready": False,
        "params": {"future": {"nested": [1, None]}},
        "working_copy_mode": "",
        "diagnostics": [issue],
        "steps": [],
        "memory_bytes": None,
        "output_bytes": None,
        "temp_bytes": None,
        "download_bytes": None,
        "uncertainty": [],
        "disk": None,
        "threads": None,
        "wall_time_class": None,
        "unknown": [],
        "retains_combined_kit": False,
    }
    download = {
        "kind": "public-download",
        "plan": "p",
        "origins": [],
        "files": [],
        "folders": [],
        "download_bytes": None,
    }
    for name, reply in (
        ("Estimate", estimate),
        ("Diagnostic", issue),
        ("PublicDownloadTarget", target),
        ("DownloadRerun", download),
        ("OfflineRerun", {"kind": "offline"}),
    ):
        validator = _response_validator(name)
        validator.validate(reply)
        assert not validator.is_valid({**reply, "future": True})
        for key in defs[name]["required"]:
            assert not validator.is_valid({k: v for k, v in reply.items() if k != key})
