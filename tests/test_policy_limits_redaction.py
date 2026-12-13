"""Regression tests verifying Slice 1 Python modules read from central policy."""

from __future__ import annotations

import ast
from pathlib import Path

from wgsextract_cli.commands.ancestry import roh
from wgsextract_cli.core import (
    _confidence_reporting,
    _person_photo_common,
    issue_report,
    remote_input,
    run_log,
    settings_schema,
)
from wgsextract_cli.core.personal_report import ancestry_rendering
from wgsextract_cli.core.ref_library import downloads
from wgsextract_cli.policy import load_default_policy, load_policy
from wgsextract_cli.server import (
    http_api,
    http_limits,
    http_request,
    job_api,
    job_history,
    job_logs,
    job_record,
    jobs,
    library,
    library_browse,
    library_catalog_io,
    library_photo,
    library_registry,
    lookup_inputs,
    mcp_http,
    mcp_server,
    queries,
    reference_checksum_paths,
    viewer_files,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "wgsextract_cli"

MIGRATED_MODULES = (
    "core/settings_schema.py",
    "core/_person_photo_common.py",
    "core/run_log.py",
    "core/ref_library/downloads.py",
    "core/remote_input.py",
    "core/_confidence_reporting.py",
    "core/personal_report/ancestry_rendering.py",
    "commands/ancestry/roh.py",
    "core/issue_report/__init__.py",
    "server/http_limits.py",
    "server/http_request.py",
    "server/http_api.py",
    "server/mcp_http.py",
    "server/mcp_server.py",
    "server/viewer_files.py",
    "server/queries.py",
    "server/lookup_inputs.py",
    "server/library.py",
    "server/library_browse.py",
    "server/library_registry.py",
    "server/library_catalog_io.py",
    "server/library_photo.py",
    "server/job_history.py",
    "server/jobs.py",
    "server/job_api.py",
    "server/job_record.py",
    "server/job_logs.py",
    "server/reference_checksum_paths.py",
)


def _imports_load_default_policy(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "wgsextract_cli.policy"
            and any(alias.name == "load_default_policy" for alias in node.names)
        ):
            return True
    return False


def test_load_default_policy_returns_cached_canonical_snapshot() -> None:
    first = load_default_policy()
    second = load_default_policy()
    assert first is second
    canonical = load_policy(region="default", locale="en", os_locale="en")
    assert first.digest == canonical.digest


def test_every_slice1_python_module_imports_central_policy_loader() -> None:
    missing = [
        rel
        for rel in MIGRATED_MODULES
        if not _imports_load_default_policy(SRC_ROOT / rel)
    ]
    assert not missing, f"Modules not importing load_default_policy: {missing}"


def test_python_core_and_command_constants_match_central_policy() -> None:
    policy = load_default_policy()
    limits = policy.limits
    pr = policy.privacy_redaction.problem_report

    defaults = settings_schema.Settings()
    assert (
        defaults.dev.download_cache_ttl_seconds
        == limits.storage.download_cache_ttl_seconds
    )
    assert defaults.server.max_connections == limits.http.max_connections_default
    assert defaults.server.header_timeout_seconds == float(
        limits.http.header_timeout_seconds
    )
    assert settings_schema.DEFAULT_JOB_HISTORY_MIN_JOBS == limits.jobs.history_min_jobs
    assert (
        settings_schema.DEFAULT_JOB_HISTORY_MAX_BYTES == limits.jobs.history_max_bytes
    )
    assert defaults.storage.working_copy_max_size == float(
        limits.storage.working_copy_max_size_gib
    )
    assert defaults.storage.working_copy_idle_hours == float(
        limits.storage.working_copy_idle_hours
    )
    assert defaults.server_max_jobs == limits.jobs.server_max_jobs
    assert defaults.server_max_downloads == limits.jobs.server_max_downloads
    assert defaults.qc_min_diploid_depth == float(
        limits.quality_thresholds.qc_min_diploid_depth
    )
    assert defaults.qc_min_haploid_depth == float(
        limits.quality_thresholds.qc_min_haploid_depth
    )
    assert (
        defaults.qc_max_contamination == limits.quality_thresholds.qc_max_contamination
    )
    assert defaults.confidence_min_depth == float(
        limits.quality_thresholds.confidence_min_depth
    )
    assert defaults.confidence_high_depth == float(
        limits.quality_thresholds.confidence_high_depth
    )
    assert defaults.confidence_min_gq == float(
        limits.quality_thresholds.confidence_min_gq
    )
    assert defaults.confidence_high_gq == float(
        limits.quality_thresholds.confidence_high_gq
    )
    assert defaults.pgs_min_match == limits.quality_thresholds.pgs_min_match
    assert defaults.pgs_keep_ambiguous is limits.quality_thresholds.pgs_keep_ambiguous

    assert _person_photo_common.MAX_PHOTO_BYTES == limits.person_photo.max_bytes
    assert _person_photo_common.SNIFF_BYTES == limits.person_photo.sniff_bytes
    assert set(_person_photo_common.ALLOWED_EXTENSIONS) == set(
        limits.person_photo.allowed_extensions
    )
    assert set(_person_photo_common.MEDIA_TYPE_EXTENSION) == set(
        limits.person_photo.allowed_media_types
    )

    assert run_log.LOG_DIR_KEPT_RUNS == limits.storage.run_log_kept_runs
    assert run_log._RUNNING_LOG_IDLE_SECONDS == limits.storage.running_log_idle_seconds
    assert downloads.DOWNLOAD_TIMEOUT_SECONDS == limits.storage.download_timeout_seconds
    assert downloads.DOWNLOAD_ATTEMPTS == limits.storage.download_attempts
    assert remote_input._TIMEOUT == limits.storage.download_timeout_seconds
    assert remote_input._MAX_INDEX_BYTES == limits.storage.remote_max_index_bytes
    assert (
        _confidence_reporting.MAX_MANIFEST_FINDINGS
        == limits.queries.max_manifest_findings
    )
    assert (
        ancestry_rendering._SHOWN
        == limits.quality_thresholds.ancestry_min_shown_fraction
    )
    assert roh.FLAG_MIN_MARKERS == limits.quality_thresholds.roh_flag_min_markers
    assert roh.FLAG_MIN_QUALITY == float(limits.quality_thresholds.roh_flag_min_quality)
    assert roh.FROH_MIN_BP == limits.quality_thresholds.roh_froh_min_bp
    assert roh.LONG_BP == limits.quality_thresholds.roh_long_bp

    assert issue_report.ISSUES_URL == pr.issues_url
    assert issue_report.TEMPLATE == pr.template
    assert issue_report.DESCRIPTION_FIELD == pr.description_field
    assert issue_report.DIAGNOSTICS_FIELD == pr.diagnostics_field
    assert issue_report.LABELS == pr.labels
    assert issue_report.MAX_URL_LENGTH == pr.max_url_length
    assert issue_report.MIN_URL_LENGTH == pr.min_url_length
    assert issue_report.DEFAULT_LOG_LINES == pr.default_log_lines
    assert issue_report._SHAREABLE_METRICS.pattern == pr.shareable_metrics_regex


def test_python_server_constants_match_central_policy() -> None:
    limits = load_default_policy().limits

    assert http_limits.WRITE_TIMEOUT_SECONDS == float(limits.http.write_timeout_seconds)
    assert http_limits.MAX_CONNECTIONS_LIMIT == limits.http.max_connections_max
    assert http_request.MAX_BODY_BYTES == limits.http.max_body_bytes
    assert http_request.BODY_TIMEOUT_SECONDS == float(limits.http.body_timeout_seconds)
    assert http_request.ERROR_DRAIN_MAX_BYTES == limits.http.error_drain_max_bytes
    assert http_request.ERROR_DRAIN_TIMEOUT_SECONDS == float(
        limits.http.error_drain_timeout_seconds
    )
    assert http_api.SSE_KEEPALIVE_SECONDS == float(limits.jobs.sse_keepalive_seconds)
    assert mcp_http.MAX_CONCURRENCY == limits.http.max_concurrency
    assert mcp_http.INPUT_TIMEOUT_SECONDS == limits.mcp.input_timeout_seconds
    assert mcp_server.MAX_TOOL_THREADS == limits.mcp.max_concurrent_calls

    assert viewer_files.MAX_FALLBACK_BYTES == limits.viewer.max_fallback_bytes
    assert viewer_files.MAX_CLOSED_RANGE_BYTES == limits.viewer.max_closed_range_bytes
    assert queries.DEFAULT_ROWS == limits.queries.default_rows
    assert queries.MAX_JSON_BYTES == limits.queries.max_json_bytes
    assert queries.MAX_SCAN_ROWS == limits.queries.max_scan_rows
    assert queries.MAX_SCAN_SECONDS == float(limits.queries.max_scan_seconds)
    assert queries.MAX_SQL_STEPS == limits.queries.max_sql_steps
    assert queries._MAX_TSV_LINE == limits.queries.max_tsv_line_bytes
    assert lookup_inputs.MAX_ROWS == limits.queries.max_rows

    assert library.MAX_DEPTH == limits.library.max_depth
    assert library.MAX_ENTRIES == limits.library.max_entries
    assert library.MAX_FILES == limits.library.max_files
    assert library.MAX_WORKSPACE_BYTES == limits.library.max_workspace_bytes
    assert library_browse.MAX_BROWSE_ENTRIES == limits.library.max_browse_entries
    assert library_browse.MAX_PATH_DEPTH == limits.library.max_browse_path_depth
    assert library_browse.MAX_PATH_LENGTH == limits.library.max_browse_path_length
    assert library_registry.MAX_RECORDS == limits.library.max_registry_records
    assert library_registry._PREVIEW_REGISTRY_LIMIT == limits.library.max_registry_bytes
    assert library_catalog_io._MAX_CONFIG_BYTES == limits.library.max_catalog_bytes
    assert library_photo.ALLOWED_UPLOAD_CONTENT_TYPES == frozenset(
        {"application/octet-stream", *limits.person_photo.allowed_media_types}
    )
    assert (
        reference_checksum_paths._BOOTSTRAP_FALLBACK_ENTRY_LIMIT
        == limits.library.max_entries
    )

    assert job_history.MAX_JOB_ID_LENGTH == limits.jobs.max_job_id_length
    assert job_history.MAX_HISTORY_REMOVE_IDS == limits.jobs.max_history_remove_ids
    assert jobs.MAX_FINISHED_JOBS == limits.jobs.max_finished_jobs
    assert job_api.MAX_WAIT_SECONDS == float(limits.jobs.max_wait_seconds)
    assert job_record.MAX_JOB_EVENTS == limits.jobs.max_job_events
    assert job_logs.DEFAULT_LOG_PREVIEW_TAIL_LINES == limits.jobs.log_preview_tail_lines
