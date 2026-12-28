"""Safety regressions for command-name migration: UNC filtering, crash-safe digest
journaling, and checksum-protected bundle preservation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli import api
from wgsextract_cli import main as cli_main
from wgsextract_cli.core import _command_migration_rewrite as rewrite_mod
from wgsextract_cli.core.command_migration import (
    DIGEST_JOURNAL_FILENAME,
    MARKER_FILENAME,
    RENAMED_COMMANDS,
    ensure_migrated,
    migrate_paths,
    migrate_workspace,
)
from wgsextract_cli.core.file_lock import exclusive_lock
from wgsextract_cli.core.folder_scope import is_network_path
from wgsextract_cli.core.personal_report import SCHEMA_ID as REPORT_SCHEMA
from wgsextract_cli.core.results import SCHEMA_ID as RESULT_SCHEMA
from wgsextract_cli.server import job_record


def _retired_for(current: str) -> str:
    return next(old for old, new in RENAMED_COMMANDS.items() if new == current)


def _manifest(command: str) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "command": command,
        "status": "ok",
        "exit_code": 0,
        "inputs": [{"path": "/tmp/sample.cram", "kind": "cram", "role": "input"}],
        "outputs": [],
        "metrics": {},
        "warnings": [],
        "resources": [],
        "provenance": {"version": "0.14.0", "finished": "2026-12-01T00:00:00+00:00"},
    }


def test_migration_rejects_network_roots_lexically_before_filesystem_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Configured UNC/device paths in library, output, server_allowed_paths,
    excludes, users_workspace or extra_roots must be rejected lexically before
    any exists()/stat()/resolve() call touches the filesystem."""
    local_root = tmp_path / "local_results"
    local_root.mkdir()
    local_manifest = local_root / "sample.manifest.json"
    local_manifest.write_text(
        json.dumps(_manifest(_retired_for("health hla"))), encoding="utf-8"
    )
    state_dir = tmp_path / "state"

    unc_lib = r"\\fileserver\share\mygenomes"
    unc_out = "//fileserver/share/output"
    unc_allowed = r"\\?\UNC\fileserver\share\allowed"
    unc_ref = r"\\fileserver\share\refs"
    unc_extra = Path("//fileserver/share/extra")
    unc_workspace = Path(r"\\fileserver\share\workspace")

    probed_network_paths: list[str] = []
    real_exists = Path.exists
    real_is_dir = Path.is_dir
    real_resolve = Path.resolve
    real_stat = os.stat
    real_lstat = os.lstat

    def _guard_path(raw: object) -> None:
        if isinstance(raw, (str, os.PathLike)):
            text = os.fspath(raw)
            if is_network_path(text):
                probed_network_paths.append(text)
                raise AssertionError(
                    f"Filesystem probe attempted on network path: {text}"
                )

    def _checked_exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        _guard_path(self)
        return real_exists(self, *args, **kwargs)

    def _checked_is_dir(self: Path, *args: Any, **kwargs: Any) -> bool:
        _guard_path(self)
        return real_is_dir(self, *args, **kwargs)

    def _checked_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        _guard_path(self)
        return real_resolve(self, *args, **kwargs)

    def _checked_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        _guard_path(path)
        return real_stat(path, *args, **kwargs)

    def _checked_lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        _guard_path(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: unc_workspace,
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {
            "mygenomes_library": unc_lib,
            "output_directory": unc_out,
            "server_allowed_paths": [unc_allowed, str(local_root)],
            "reference_library": unc_ref,
        },
    )
    monkeypatch.setattr(Path, "exists", _checked_exists)
    monkeypatch.setattr(Path, "is_dir", _checked_is_dir)
    monkeypatch.setattr(Path, "resolve", _checked_resolve)
    monkeypatch.setattr(os, "stat", _checked_stat)
    monkeypatch.setattr(os, "lstat", _checked_lstat)

    with caplog.at_level(logging.WARNING):
        auto_summary = ensure_migrated(extra_roots=[unc_extra], state_dir=state_dir)
    assert auto_summary is not None
    assert auto_summary.rewritten == 1
    assert auto_summary.missing_roots == ()
    assert not probed_network_paths
    assert not any("Skipping network/device path" in r.message for r in caplog.records)
    assert (
        json.loads(local_manifest.read_text(encoding="utf-8"))["command"]
        == "health hla"
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        explicit_summary = migrate_workspace(
            [unc_extra, local_root],
            library=Path(unc_lib),
            state_dir=state_dir,
        )
    assert explicit_summary.missing_roots == ()
    assert not probed_network_paths
    warnings = [
        r.message for r in caplog.records if "Skipping network/device path" in r.message
    ]
    assert len(warnings) == 2
    assert any(unc_lib in msg for msg in warnings)
    assert any(str(unc_extra) in msg for msg in warnings)


def test_mapped_network_drive_resolving_to_unc_preserves_sha256sums_and_runs_pass3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a mapped network drive (e.g. ``Z:\\lib`` on Windows) passes the
    lexical check but ``Path.resolve()`` returns a UNC-recognised path,
    ``SHA256SUMS`` protection and Pass 3 cohort repair must still work."""
    mapped_drive_letter = tmp_path / "Z_drive"
    mapped_drive_letter.mkdir()
    resolved_unc_root = (tmp_path / "nas_share").resolve()
    bundle = resolved_unc_root / "signed_bundle"
    bundle.mkdir(parents=True)
    later_out = tmp_path / "local_out"
    state_dir = tmp_path / "state"

    retired_cmd = _retired_for("ancestry admixture")
    protected_manifest = bundle / "protected.manifest.json"
    protected_manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")
    protected_orig_bytes = protected_manifest.read_bytes()
    assert api.sign.create(api.sign.SignCreateParams(paths=(bundle,))).status == "ok"

    unprotected_manifest = resolved_unc_root / "unprotected.manifest.json"
    unprotected_manifest.write_text(
        json.dumps(_manifest(retired_cmd)), encoding="utf-8"
    )

    # Cohort on the mapped drive referencing a local manifest that appears in a later pass.
    ancestry_path = later_out / "alice.ancestry.manifest.json"
    ancestry_raw = json.dumps(_manifest(retired_cmd)).encode("utf-8")
    orig_ancestry_sha = hashlib.sha256(ancestry_raw).hexdigest()
    cohort_file = resolved_unc_root / "family.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {
                            "path": str(ancestry_path),
                            "sha256": orig_ancestry_sha,
                        },
                    },
                    {
                        "id": "p2",
                        "ancestry": {
                            "path": str(ancestry_path),
                            "sha256": "0" * 64,
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # Simulate Windows mapped-drive behaviour: Z_drive resolves to resolved_unc_root,
    # and is_network_path flags resolved_unc_root (like \\server\share\...) while
    # leaving the configured mapped_drive_letter path accepted lexically.
    real_resolve = Path.resolve
    unc_prefix = str(resolved_unc_root)

    def _simulated_resolve(self: Path, *args: Any, **kwargs: Any) -> Path:
        if self == mapped_drive_letter:
            return resolved_unc_root
        return real_resolve(self, *args, **kwargs)

    def _simulated_is_network(text: str) -> bool:
        if text == unc_prefix or text.startswith(unc_prefix + os.sep):
            return True
        return is_network_path(text)

    monkeypatch.setattr(Path, "resolve", _simulated_resolve)
    monkeypatch.setattr(rewrite_mod, "is_network_path", _simulated_is_network)
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {
            "mygenomes_library": str(mapped_drive_letter),
            "output_directory": str(later_out),
        },
    )

    # Pass 1/2: mapped drive migrates; SHA256SUMS protects the signed bundle manifest.
    first = ensure_migrated(state_dir=state_dir)
    assert first is not None
    assert first.rewritten == 1
    assert first.skipped == 1
    assert protected_manifest.read_bytes() == protected_orig_bytes
    assert (
        json.loads(unprotected_manifest.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )
    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert unc_prefix in marker_doc["migrated_roots"]

    # Later, local output_directory appears; Pass 3 rescans the already-migrated
    # mapped-drive root (recorded as resolved UNC) and repairs the valid cohort binding.
    later_out.mkdir(parents=True)
    ancestry_path.write_bytes(ancestry_raw)

    second = ensure_migrated(state_dir=state_dir)
    assert second is not None
    assert second.rewritten == 2  # alice.ancestry.manifest.json + family.cohort.json
    new_ancestry_sha = hashlib.sha256(ancestry_path.read_bytes()).hexdigest()
    repaired = json.loads(cohort_file.read_text(encoding="utf-8"))
    assert repaired["participants"][0]["ancestry"]["sha256"] == new_ancestry_sha
    assert repaired["participants"][1]["ancestry"]["sha256"] == "0" * 64
    assert protected_manifest.read_bytes() == protected_orig_bytes


@pytest.mark.parametrize(
    ("first_mode", "retry_mode"),
    [
        ("auto", "auto"),
        ("explicit", "auto"),
        ("explicit", "explicit"),
    ],
)
def test_interrupted_migration_recovers_checksum_journal_for_cohort_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_mode: str,
    retry_mode: str,
) -> None:
    """If migration crashes after replacing a manifest but before publishing the
    marker, the pre-rewrite digest journal lets the retry repair valid cohort
    SHA-256 bindings while keeping tampered hashes untouched."""
    lib = tmp_path / "mygenomes"
    cohort_dir = tmp_path / "cohorts"
    state_dir = tmp_path / "state"
    lib.mkdir()
    cohort_dir.mkdir()

    ancestry = lib / "a_ancestry.manifest.json"
    relate = lib / "z_relate.manifest.json"
    ancestry.write_text(
        json.dumps(_manifest(_retired_for("ancestry admixture"))), encoding="utf-8"
    )
    relate.write_text(
        json.dumps(_manifest(_retired_for("ancestry relate"))), encoding="utf-8"
    )
    orig_ancestry_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    orig_relate_sha = hashlib.sha256(relate.read_bytes()).hexdigest()

    cohort_file = cohort_dir / "family.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {
                            "path": str(ancestry),
                            "sha256": orig_ancestry_sha,
                        },
                    },
                    {
                        "id": "p2",
                        "ancestry": {"path": str(ancestry), "sha256": "0" * 64},
                    },
                ],
                "relatedness": {
                    "result": {"path": str(relate), "sha256": orig_relate_sha}
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(lib), "output_directory": str(cohort_dir)},
    )

    # Interrupt immediately after replacing a_ancestry.manifest.json (before marker write).
    real_replace = os.replace
    interrupted = False

    def _crash_after_first_replace(
        src: Any, dst: Any, *args: Any, **kwargs: Any
    ) -> None:
        nonlocal interrupted
        real_replace(src, dst, *args, **kwargs)
        if not interrupted and Path(dst).resolve() == ancestry.resolve():
            interrupted = True
            raise RuntimeError("simulated interruption after first manifest rewrite")

    monkeypatch.setattr(os, "replace", _crash_after_first_replace)
    with pytest.raises(RuntimeError, match="simulated interruption"):
        if first_mode == "auto":
            ensure_migrated(state_dir=state_dir)
        else:
            migrate_workspace([lib, cohort_dir], library=lib, state_dir=state_dir)

    assert interrupted
    assert (
        json.loads(ancestry.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )
    assert not (state_dir / MARKER_FILENAME).exists()
    journal_path = state_dir / DIGEST_JOURNAL_FILENAME
    assert journal_path.is_file()
    new_ancestry_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    assert new_ancestry_sha != orig_ancestry_sha
    assert orig_ancestry_sha in journal_path.read_text(encoding="utf-8")

    # Retry succeeds, repairs both cohort bindings via journal + new rewrite, and cleans up journal.
    monkeypatch.setattr(os, "replace", real_replace)
    if retry_mode == "auto":
        retry_summary = ensure_migrated(state_dir=state_dir)
    else:
        retry_summary = migrate_workspace(
            [lib, cohort_dir], library=lib, state_dir=state_dir
        )
    assert retry_summary is not None
    assert retry_summary.rewritten == 2  # z_relate.manifest.json + family.cohort.json
    assert not journal_path.exists()

    new_relate_sha = hashlib.sha256(relate.read_bytes()).hexdigest()
    repaired = json.loads(cohort_file.read_text(encoding="utf-8"))
    assert repaired["participants"][0]["ancestry"]["sha256"] == new_ancestry_sha
    assert repaired["participants"][1]["ancestry"]["sha256"] == "0" * 64
    assert repaired["relatedness"]["result"]["sha256"] == new_relate_sha

    marker_doc = json.loads((state_dir / MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker_doc["migrated_digests"][orig_ancestry_sha] == new_ancestry_sha
    assert marker_doc["migrated_digests"][orig_relate_sha] == new_relate_sha


def test_interrupted_explicit_migration_with_existing_marker_repairs_cohort_on_auto_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a marker already lists both roots and an explicit migration crashes
    after rewriting a manifest, the next automatic start recovers the digest
    journal and rescans cohorts even though no unmigrated roots remain."""
    cohort_dir = tmp_path / "cohorts"
    manifest_dir = tmp_path / "manifests"
    state_dir = tmp_path / "state"
    cohort_dir.mkdir()
    manifest_dir.mkdir()

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings",
        {"mygenomes_library": str(cohort_dir), "output_directory": str(manifest_dir)},
    )
    # Seed marker with both roots already recorded.
    assert ensure_migrated(state_dir=state_dir) is not None

    # Drop in a retired manifest and a cohort referencing it, then crash explicit migrate mid-pass.
    ancestry = manifest_dir / "alice.ancestry.manifest.json"
    ancestry.write_text(
        json.dumps(_manifest(_retired_for("ancestry admixture"))), encoding="utf-8"
    )
    orig_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    cohort_file = cohort_dir / "family.cohort.json"
    cohort_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.cohort/1",
                "participants": [
                    {
                        "id": "p1",
                        "ancestry": {"path": str(ancestry), "sha256": orig_sha},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    real_replace = os.replace

    def _crash_after_ancestry(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        real_replace(src, dst, *args, **kwargs)
        if Path(dst).resolve() == ancestry.resolve():
            raise RuntimeError("interrupted after ancestry rewrite")

    monkeypatch.setattr(os, "replace", _crash_after_ancestry)
    with pytest.raises(RuntimeError, match="interrupted after ancestry rewrite"):
        migrate_workspace([manifest_dir], state_dir=state_dir)

    monkeypatch.setattr(os, "replace", real_replace)
    recovered = ensure_migrated(state_dir=state_dir)
    assert recovered is not None
    assert recovered.rewritten == 1
    new_sha = hashlib.sha256(ancestry.read_bytes()).hexdigest()
    repaired = json.loads(cohort_file.read_text(encoding="utf-8"))
    assert repaired["participants"][0]["ancestry"]["sha256"] == new_sha
    assert not (state_dir / DIGEST_JOURNAL_FILENAME).exists()


def test_sign_verify_skips_automatic_migration_and_protected_bundles_stay_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``sign verify`` must not run automatic migration, and migration itself
    must preserve manifests covered by ``SHA256SUMS`` (or ``<sums>`` + ``.sig``)
    while still migrating unprotected working copies."""
    output_dir = tmp_path / "results"
    bundle = output_dir / "signed_bundle"
    working = output_dir / "working_copy"
    bundle.mkdir(parents=True)
    working.mkdir(parents=True)
    state_dir = tmp_path / "state"

    retired_cmd = _retired_for("ancestry admixture")
    bundle_manifest = bundle / "alice.ancestry.manifest.json"
    bundle_manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")
    bundle_orig_bytes = bundle_manifest.read_bytes()

    working_manifest = working / "alice.ancestry.manifest.json"
    working_manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")

    # Create a real SHA256SUMS manifest covering the bundle.
    created = api.sign.create(api.sign.SignCreateParams(paths=(bundle,)))
    assert created.status == "ok"
    sums_path = bundle / "SHA256SUMS"
    assert sums_path.is_file()

    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"output_directory": str(output_dir)}
    )

    # Running `wgsextract sign verify` via main() skips automatic migration completely.
    cli_main.main(["sign", "verify", str(sums_path)])
    assert not (state_dir / MARKER_FILENAME).exists()
    assert bundle_manifest.read_bytes() == bundle_orig_bytes
    assert (
        json.loads(working_manifest.read_text(encoding="utf-8"))["command"]
        == retired_cmd
    )

    # Automatic migration preserves the SHA256SUMS-protected original and migrates the working copy.
    capsys.readouterr()
    summary = ensure_migrated(state_dir=state_dir)
    assert summary is not None
    assert summary.rewritten == 1
    assert summary.skipped == 1
    assert str(bundle_manifest) in summary.skipped_files
    assert "checksum-protected" in capsys.readouterr().err
    assert bundle_manifest.read_bytes() == bundle_orig_bytes
    assert (
        json.loads(working_manifest.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )

    # Bundle still passes `sign verify` after migration.
    verified = api.sign.verify(api.sign.SignVerifyParams(manifest=sums_path))
    assert verified.status == "ok"

    # Explicit migration over a subdirectory under an ancestor SHA256SUMS also preserves it.
    nested_bundle = tmp_path / "ancestor_bundle"
    nested_sub = nested_bundle / "sub"
    nested_sub.mkdir(parents=True)
    nested_manifest = nested_sub / "nested.manifest.json"
    nested_manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")
    nested_bytes = nested_manifest.read_bytes()
    assert (
        api.sign.create(
            api.sign.SignCreateParams(paths=(nested_bundle,), outdir=nested_bundle)
        ).status
        == "ok"
    )
    assert (nested_bundle / "SHA256SUMS").is_file()

    sub_summary = migrate_paths([nested_sub])
    assert sub_summary.rewritten == 0
    assert sub_summary.skipped == 1
    assert nested_manifest.read_bytes() == nested_bytes

    # Custom-named checksum manifest paired with a .sig file is also honoured.
    custom_dir = tmp_path / "custom_signed"
    custom_dir.mkdir()
    custom_manifest = custom_dir / "custom.manifest.json"
    custom_manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")
    custom_bytes = custom_manifest.read_bytes()
    custom_sha = hashlib.sha256(custom_bytes).hexdigest()
    (custom_dir / "release.sums").write_text(
        f"{custom_sha}  custom.manifest.json\n", encoding="utf-8"
    )
    (custom_dir / "release.sums.sig").write_text(
        "-----BEGIN SSH SIGNATURE-----\n", encoding="utf-8"
    )

    custom_summary = migrate_paths([custom_dir])
    assert custom_summary.rewritten == 0
    assert custom_summary.skipped == 1
    assert custom_manifest.read_bytes() == custom_bytes


def test_explicit_job_file_path_respects_server_owner_lock_and_excludes_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit migration path inside ``state/server/jobs`` (or any other
    excluded directory) must be rejected by ``_resolve_root`` so it cannot
    bypass the server's ``owner.guard`` lock."""
    state_dir = tmp_path / "state"
    jobs_dir = state_dir / "server" / "jobs"
    jobs_dir.mkdir(parents=True)
    retired_cmd = _retired_for("health hla")
    retired_op = retired_cmd.replace(" ", "/")
    job_file = jobs_dir / "job-live.json"
    job_file.write_text(
        json.dumps(
            {
                "schema": "wgsextract.job/1",
                "id": "job-live",
                "op": retired_op,
                "kind": "job",
                "params": {},
                "status": "succeeded",
                "created": "2026-12-01T00:00:00+00:00",
                "result": _manifest(retired_cmd),
            }
        ),
        encoding="utf-8",
    )
    job_orig_bytes = job_file.read_bytes()

    temp_dir = tmp_path / "tmp_excluded"
    nested_temp_manifest = temp_dir / "sub" / "temp.manifest.json"
    nested_temp_manifest.parent.mkdir(parents=True)
    nested_temp_manifest.write_text(
        json.dumps(_manifest(retired_cmd)), encoding="utf-8"
    )
    temp_orig_bytes = nested_temp_manifest.read_bytes()

    monkeypatch.setattr(
        "wgsextract_cli.core.last_run.state_directory", lambda: state_dir
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"temp_directory": str(temp_dir)}
    )

    # Direct migrate_paths excludes descendants of exclude_dirs as well.
    direct = migrate_paths(
        [job_file, nested_temp_manifest], exclude_dirs=[jobs_dir, temp_dir]
    )
    assert direct.scanned == 0
    assert direct.rewritten == 0
    assert job_file.read_bytes() == job_orig_bytes
    assert nested_temp_manifest.read_bytes() == temp_orig_bytes

    # While a server holds owner.guard, passing state/server/jobs/<id>.json explicitly
    # must not rewrite the job file in Pass 2.
    with exclusive_lock(jobs_dir / "owner", timeout=0):
        locked_summary = migrate_workspace(
            [job_file, nested_temp_manifest], state_dir=state_dir
        )
        assert locked_summary.rewritten == 0
        assert locked_summary.skipped_roots == (str(jobs_dir.resolve()),)
        assert job_file.read_bytes() == job_orig_bytes
        assert nested_temp_manifest.read_bytes() == temp_orig_bytes

        cli_result = api.library.migrate(
            api.library.LibraryMigrateParams(paths=(job_file,))
        )
        assert cli_result.status == "ok"
        assert cli_result.details is not None
        assert cli_result.details["rewritten"] == 0
        assert cli_result.details["skipped_roots"] == [str(jobs_dir.resolve())]
        assert job_file.read_bytes() == job_orig_bytes

    # Once the server releases owner.guard, Pass 1 migrates the job record normally,
    # while descendants of temp_directory remain excluded.
    unlocked_summary = migrate_workspace(
        [job_file, nested_temp_manifest], state_dir=state_dir
    )
    assert unlocked_summary.rewritten == 1
    assert unlocked_summary.skipped_roots == ()
    assert json.loads(job_file.read_text(encoding="utf-8"))["op"] == "health/hla"
    assert nested_temp_manifest.read_bytes() == temp_orig_bytes


def test_digest_journal_write_failure_skips_manifest_instead_of_replacing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If appending/fsyncing the digest journal fails with OSError, migration
    must skip the manifest rather than replacing it without a recovery record."""
    lib = tmp_path / "mygenomes"
    lib.mkdir()
    state_dir = tmp_path / "state"
    retired_cmd = _retired_for("ancestry admixture")
    manifest = lib / "alice.ancestry.manifest.json"
    manifest.write_text(json.dumps(_manifest(retired_cmd)), encoding="utf-8")
    orig_bytes = manifest.read_bytes()

    monkeypatch.setattr(
        "wgsextract_cli.core.users_workspace.users_workspace",
        lambda: tmp_path / "workspace",
    )
    monkeypatch.setattr(
        "wgsextract_cli.core.config.settings", {"mygenomes_library": str(lib)}
    )

    journal_path = state_dir / DIGEST_JOURNAL_FILENAME
    journal_streams: list[Any] = []
    real_open = Path.open
    real_fsync = os.fsync

    def _tracking_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        stream = real_open(self, *args, **kwargs)
        if self == journal_path and args and "a" in str(args[0]):
            journal_streams.append(stream)
        return stream

    def _failing_journal_fsync(fd: int) -> None:
        if any(
            not stream.closed and stream.fileno() == fd for stream in journal_streams
        ):
            raise OSError("simulated journal fsync failure")
        real_fsync(fd)

    monkeypatch.setattr(Path, "open", _tracking_open)
    monkeypatch.setattr(os, "fsync", _failing_journal_fsync)

    with caplog.at_level(logging.WARNING):
        failed_summary = ensure_migrated(state_dir=state_dir)

    assert failed_summary is not None
    assert failed_summary.rewritten == 0
    assert failed_summary.skipped == 1
    assert (state_dir / MARKER_FILENAME).is_file()
    assert str(manifest) in failed_summary.skipped_files
    assert manifest.read_bytes() == orig_bytes
    messages = "\n".join(r.message for r in caplog.records)
    assert "Could not append command migration digest journal" in messages
    assert "Could not rewrite" in messages

    # Once journal writes succeed, explicit migration rewrites the manifest cleanly.
    monkeypatch.setattr(Path, "open", real_open)
    monkeypatch.setattr(os, "fsync", real_fsync)
    recovered = migrate_workspace([lib], state_dir=state_dir)
    assert recovered.rewritten == 1
    assert recovered.skipped == 0
    assert (
        json.loads(manifest.read_text(encoding="utf-8"))["command"]
        == "ancestry admixture"
    )


def test_migrate_rewrites_report_missing_command_prefixes_in_all_locations(
    tmp_path: Path,
) -> None:
    """Migration rewrites retired ``missing[*].command`` prefixes while preserving
    arguments in standalone reports, report result manifests and saved report jobs."""
    retired_callability = _retired_for("health callability")
    retired_acmg = _retired_for("health acmg")
    retired_cyp2d6 = _retired_for("health cyp2d6")
    retired_pgx = _retired_for("health pgx")

    standalone = tmp_path / "personal.report.json"
    standalone.write_text(
        json.dumps(
            {
                "schema": REPORT_SCHEMA,
                "sections": {
                    "exon_callability": {
                        "missing": [
                            {
                                "what": "Exon callability",
                                "command": f'wgsextract {retired_callability} --vcf-input "my sample.vcf.gz" --panel acmg',
                            },
                            {
                                "what": "Bare command without args",
                                "command": f"wgsextract {retired_acmg}",
                            },
                            {
                                "what": "Without binary prefix",
                                "command": f"{retired_cyp2d6} -i sample.cram",
                            },
                            {
                                "what": "Non-renamed command",
                                "command": "wgsextract inspect --detailed -i sample.cram",
                            },
                            {
                                "what": "Non-boundary prefix",
                                "command": f"wgsextract {retired_acmg}-extra --vcf-input a.vcf.gz",
                            },
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result_manifest = tmp_path / "report.manifest.json"
    result_manifest.write_text(
        json.dumps(
            {
                **_manifest("report make"),
                "details": {
                    "schema": REPORT_SCHEMA,
                    "sections": {
                        "exon_callability": {
                            "missing": [
                                {
                                    "what": "Exon callability",
                                    "command": f"wgsextract {retired_callability} --vcf-input sample.vcf.gz",
                                }
                            ]
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    saved_job = tmp_path / "job-report.json"
    job_invocation = {
        "argv": ["wgsextract", "report", "make", "--workspace", "/tmp/sample"],
        "shell": "posix",
        "command": "wgsextract report make --workspace /tmp/sample",
    }
    saved_job.write_text(
        json.dumps(
            {
                "schema": job_record.RECORD_SCHEMA,
                "id": "job-report",
                "op": "report/make",
                "kind": "job",
                "params": {"workspace": "/tmp/sample"},
                "status": "succeeded",
                "created": "2026-12-01T00:00:00+00:00",
                "invocation": job_invocation,
                "result": {
                    **_manifest("report make"),
                    "details": {
                        "schema": REPORT_SCHEMA,
                        "sections": {
                            "pharmacogenomics": {
                                "missing": [
                                    {
                                        "what": "PharmCAT diplotypes",
                                        "command": f"wgsextract {retired_pgx} --vcf-input sample.vcf.gz",
                                    }
                                ]
                            }
                        },
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    first = migrate_paths([tmp_path])
    assert first.scanned == 3
    assert first.rewritten == 3
    assert first.skipped == 0

    standalone_missing = json.loads(standalone.read_text(encoding="utf-8"))["sections"][
        "exon_callability"
    ]["missing"]
    assert [m["command"] for m in standalone_missing] == [
        'wgsextract health callability --vcf-input "my sample.vcf.gz" --panel acmg',
        "wgsextract health acmg",
        "health cyp2d6 -i sample.cram",
        "wgsextract inspect --detailed -i sample.cram",
        f"wgsextract {retired_acmg}-extra --vcf-input a.vcf.gz",
    ]

    manifest_missing = json.loads(result_manifest.read_text(encoding="utf-8"))[
        "details"
    ]["sections"]["exon_callability"]["missing"]
    assert (
        manifest_missing[0]["command"]
        == "wgsextract health callability --vcf-input sample.vcf.gz"
    )

    loaded_job = job_record.read_record(saved_job)
    assert loaded_job is not None
    assert loaded_job.op == "report/make"
    assert loaded_job.invocation == job_invocation
    assert loaded_job.result is not None
    job_missing = loaded_job.result["details"]["sections"]["pharmacogenomics"][
        "missing"
    ]
    assert (
        job_missing[0]["command"] == "wgsextract health pgx --vcf-input sample.vcf.gz"
    )

    second = migrate_paths([tmp_path])
    assert second.scanned == 3
    assert second.rewritten == 0
    assert second.unchanged == 3
