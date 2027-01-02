"""Published read alignments survive failed reruns and input collisions (#3298).

Mapping/setup, variant tools and orphan-container probes are doubled;
publication and journals are real.
"""

import json
import sys
from pathlib import Path

import pytest

from wgsextract_cli import api
from wgsextract_cli.commands.alignment import output
from wgsextract_cli.commands.reads import align, pet
from wgsextract_cli.core import (
    containers,
    dependency_checks,
    process_registry,
    tool_versions,
)
from wgsextract_cli.core.alignment._index_sidecars import alignment_sidecars
from wgsextract_cli.core.alignment.samtools_commands import written_index
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal
from wgsextract_cli.core.utils import WGSExtractError


@pytest.fixture
def mapping(tmp_path, monkeypatch):
    state = {"failure": None, "calls": 0}
    ref = tmp_path / "ref.fa"
    ref.write_text(">synthetic\nACGT\n", encoding="utf-8")
    reads = []
    for run in ("R1", "R2"):
        pair = []
        for mate in (1, 2):
            path = tmp_path / f"run.{run}.sample_{mate}_val_{mate}.fq"
            path.write_text(f"@{run}/{mate}\nACGT\n+\nIIII\n", encoding="utf-8")
            pair.append(path)
        reads.append(pair)

    def pipeline(stages, **kwargs):
        state["calls"] += 1
        operand = next(str(x) for x in stages[-1] if "##idx##" in str(x))
        path, index = operand.split("##idx##")
        if state["failure"] == "before":
            raise OSError("synthetic mapping failure")
        Path(path).write_bytes(f"alignment {state['calls']}".encode())
        Path(index).write_bytes(f"index {state['calls']}".encode())
        if state["failure"] == "after":
            raise OSError("synthetic mapping failure")
        if state["failure"] == "drift":
            reads[0][0].write_text("@changed\nTGCA\n+\nIIII\n", encoding="utf-8")
        if after_mapping := state.get("after_mapping"):
            after_mapping()

    def record(path, *args):
        current_result().add_output(path, "alignment")
        current_result().add_output(written_index(path), "alignment_index")

    def human(job, *, before_write=None):
        path = align.aligned_output_path(job.outdir, job.r1, job.r2, job.format)
        output.run_streamed_alignment(
            ["synthetic", Path(job.r1), *([Path(job.r2)] if job.r2 else [])],
            path,
            threads="1",
            memory="32M",
            fmt=job.format,
            ref=str(ref),
            duplicates=None,
            staged_mode=state.get("staged", False),
            index_suffixes=(".bwt",),
            expected_reads=2,
            before_write=before_write,
            **{
                name: getattr(job, name)
                for name in ("before_replace", "finalize")
                if hasattr(job, name)
            },
        )
        record(path)

    def variants(stages, **kwargs):
        stage = stages[-1]
        Path(stage[stage.index("-o") + 1]).write_bytes(b"variants")

    def forbidden(*args, **kwargs):
        raise AssertionError(f"unexpected tool launch: {args}")

    monkeypatch.setattr(output, "run_pipeline", pipeline)
    for name in (
        "verify_dependencies",
        "log_dependency_info",
        "check_mapping_memory",
        "ensure_bwa_index",
        "warn_alignment_sort_space",
    ):
        monkeypatch.setattr(pet, name, lambda *a, **kw: None)
    monkeypatch.setattr(pet, "short_read_aligner", lambda *a, **kw: "bwa")
    # samblaster ships in the Windows dev env, where choosing it probes
    # `samblaster --version`; keep the duplicate marker host-independent.
    monkeypatch.setattr(pet, "duplicate_marker", lambda paired: "markdup")
    monkeypatch.setattr(pet, "fastq_input_reads", lambda *a, **kw: None)
    monkeypatch.setattr(pet, "short_read_sort_memory", lambda a, m: m)
    monkeypatch.setattr(pet, "record_alignment", record)
    monkeypatch.setattr(pet, "run_pipeline", variants)
    monkeypatch.setattr(
        pet,
        "run_command",
        lambda argv, **kw: Path(str(argv[-1]) + ".csi").write_bytes(b"index"),
    )
    monkeypatch.setattr(pet, "warn_if_no_variants", lambda *a, **kw: 1)
    monkeypatch.setattr(align, "align_bwa", human)
    monkeypatch.setattr(align, "record_alignment", record)
    monkeypatch.setattr(tool_versions, "tool_version", lambda tool: "synthetic")
    monkeypatch.setattr(dependency_checks, "get_tool_version", lambda tool: "synthetic")
    monkeypatch.setattr(containers, "tagged_containers", lambda tags: [])
    monkeypatch.setattr(process_registry, "launch_program", forbidden)

    def invoke(species="human", fmt="BAM", *, run=0, atomic=False, **overrides):
        config = tmp_path / "config.toml"
        config.write_text(
            f'atomic_outputs = {str(atomic).lower()}\nresult_card = false\nnetwork_mode = "off"\n',
            encoding="utf-8",
        )
        api.use_config(config)
        params = {
            "r1": reads[run][0],
            "r2": reads[run][1],
            "ref": ref,
            "species": species,
            "format": fmt,
            "outdir": tmp_path / "out",
            "threads": 1,
            "memory": "32M",
        }
        if species == "human":
            params.update(aligner="bwa", platform="illumina")
        return api.reads.align(
            api.ReadsAlignParams(**(params | overrides)), check=False
        )

    state.update(invoke=invoke, reads=reads, ref=ref)
    return state


def published(tmp_path, species, fmt):
    suffix = "aligned" if species == "human" else species
    return tmp_path / "out" / f"run.sample_1_val_1_{suffix}.{fmt.lower()}"


def snapshot(path):
    return {p: p.read_bytes() for p in (path, *alignment_sidecars(path)) if p.exists()}


@pytest.mark.parametrize("species", ["dog", "human"])
@pytest.mark.parametrize("fmt", ["BAM", "CRAM"])
@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("failure", ["before", "after"])
def test_align_failed_rerun_and_retry_preserve_published_set(
    tmp_path, mapping, species, fmt, atomic, failure
):
    invoke = mapping["invoke"]
    first = invoke(species, fmt, atomic=atomic)
    assert first.exit_code == 0, first.to_json()
    path = published(tmp_path, species, fmt)
    for index in alignment_sidecars(path):
        if not index.exists():
            index.write_bytes(b"old alternate index")
    before = snapshot(path)
    mapping["failure"] = failure
    for _ in range(2):
        result = invoke(
            species,
            fmt,
            atomic=atomic,
            **({"restart": True} if species == "human" else {}),
        )
        assert result.exit_code != 0
        assert "synthetic mapping failure" in result.error.message
        assert snapshot(path) == before
    mapping["failure"] = None
    result = invoke(
        species, fmt, atomic=atomic, **({"restart": True} if species == "human" else {})
    )
    assert result.exit_code == 0, result.to_json()
    assert path.read_bytes() != before[path]
    assert any(
        "replace" in w.message.lower() and "preserved" in w.message.lower()
        for w in result.warnings
    )


@pytest.mark.parametrize("species", ["dog", "human"])
@pytest.mark.parametrize(
    "change", ["different", "changed", "legacy", "corrupt", "output", "index-only"]
)
def test_align_occupied_destination_requires_verified_same_inputs(
    tmp_path, mapping, species, change
):
    invoke = mapping["invoke"]
    assert invoke(species).exit_code == 0
    path = published(tmp_path, species, "BAM")
    if change == "changed":
        mapping["reads"][0][0].write_text("@changed\nTGCA\n+\nIIII\n", encoding="utf-8")
    if change in ("legacy", "corrupt"):
        for record in path.parent.rglob("*.json"):
            if change == "legacy":
                record.unlink()
            else:
                record.write_text("broken", encoding="utf-8")
    if change == "output":
        path.write_bytes(b"unrelated output")
    if change == "index-only":
        path.unlink()
    before = snapshot(path)
    calls = mapping["calls"]
    result = invoke(species, run=1 if change == "different" else 0)
    assert result.exit_code != 0
    assert "another output folder" in result.error.message
    assert snapshot(path) == before
    assert mapping["calls"] == calls


@pytest.mark.parametrize("species", ["dog", "human"])
def test_align_unchanged_rerun_keeps_destination(tmp_path, mapping, species):
    assert mapping["invoke"](species).exit_code == 0
    path = published(tmp_path, species, "BAM")
    result = mapping["invoke"](species)
    assert result.exit_code == 0, result.to_json()
    assert path.exists()


@pytest.mark.parametrize("backend", ["gpu", "pbmm2"])
def test_align_double_setup_failure_preserves_published_file(
    tmp_path, mapping, monkeypatch, backend
):
    assert mapping["invoke"](r2=None).exit_code == 0
    path = tmp_path / "out" / "run.R1.sample_1_val_1_aligned.bam"
    before = snapshot(path)

    # Exercise run()'s real early before_write call and backend setup, not a
    # doubled dispatcher. Single-end reads are accepted by both source paths.
    def fail(*args, **kwargs):
        raise OSError("synthetic setup failure")

    from wgsextract_cli.commands.alignment import preparation

    monkeypatch.setattr(preparation, "verify_dependencies", fail)
    options = {"gpu": True} if backend == "gpu" else {"aligner": "pbmm2"}
    for _ in range(2):
        params = api.ReadsAlignParams(
            r1=mapping["reads"][0][0],
            ref=mapping["ref"],
            outdir=path.parent,
            platform="illumina",
            threads=1,
            memory="32M",
            **options,
        )
        with pytest.raises(OSError, match="synthetic setup failure"):
            align.run_align(params)
        assert snapshot(path) == before


def test_align_preexisting_running_journal_cleans_partials_not_final(tmp_path, mapping):
    assert mapping["invoke"]().exit_code == 0
    path = published(tmp_path, "human", "BAM")
    journal = Path(str(path) + ".steps.json")
    doc = json.loads(journal.read_text(encoding="utf-8"))
    doc["steps"]["align"]["status"] = "running"
    journal.write_text(json.dumps(doc), encoding="utf-8")
    partial = path.with_name(".run.stale.partial.sample_1_val_1_aligned.bam")
    partial.write_bytes(b"incomplete")
    before = snapshot(path)
    mapping["failure"] = "after"
    result = mapping["invoke"]()
    assert result.exit_code != 0
    assert snapshot(path) == before
    assert not partial.exists()


def test_step_journal_default_restart_still_removes_interrupted_output(tmp_path):
    path = tmp_path / "result.bam"
    step = Step("align", outputs=[path])
    with StepJournal.for_output(path, "test", ResumePolicy()) as journal:
        journal.start(journal.decide(step))
    path.write_bytes(b"partial result")
    with StepJournal.for_output(path, "test", ResumePolicy()) as journal:
        journal.start(journal.decide(step))
        assert not path.exists()


@pytest.mark.parametrize("running", [False, True])
def test_align_legacy_journal_requires_a_verified_completion(
    tmp_path, mapping, running
):
    assert mapping["invoke"]().exit_code == 0
    path = published(tmp_path, "human", "BAM")
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    provenance.unlink()
    journal = Path(str(path) + ".steps.json")
    if running:
        doc = json.loads(journal.read_text(encoding="utf-8"))
        doc["steps"]["align"]["status"] = "running"
        journal.write_text(json.dumps(doc), encoding="utf-8")
        before = snapshot(path)
        result = mapping["invoke"]()
        assert result.exit_code != 0
        assert "another output folder" in result.error.message
        assert snapshot(path) == before
        return
    # A valid legacy completion can resume without writing new provenance.
    assert mapping["invoke"]().exit_code == 0
    assert not provenance.exists()
    mapping["failure"] = "before"
    before = snapshot(path)
    for _ in range(2):
        result = mapping["invoke"](restart=True)
        assert result.exit_code != 0
        assert "synthetic mapping failure" in result.error.message
        assert snapshot(path) == before
        assert not provenance.exists()
    mapping["failure"] = None
    assert mapping["invoke"](restart=True).exit_code == 0
    assert provenance.is_file()


@pytest.mark.parametrize("species", ["dog", "human"])
def test_align_failed_attempt_cannot_change_published_input_ownership(
    tmp_path, mapping, species
):
    assert mapping["invoke"](species).exit_code == 0
    path = published(tmp_path, species, "BAM")
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    saved = provenance.read_bytes()
    mapping["failure"] = "after"
    result = mapping["invoke"](
        species, **({"restart": True} if species == "human" else {})
    )
    assert result.exit_code != 0
    assert provenance.read_bytes() == saved
    before = snapshot(path)
    calls = mapping["calls"]
    result = mapping["invoke"](species, run=1)
    assert result.exit_code != 0
    assert "another output folder" in result.error.message
    assert mapping["calls"] == calls
    assert snapshot(path) == before
    assert provenance.read_bytes() == saved


@pytest.mark.parametrize("species", ["human", "dog"])
@pytest.mark.parametrize("move_outputs", [False, True])
def test_align_same_inputs_can_move_without_losing_ownership(
    tmp_path, mapping, species, move_outputs
):
    assert mapping["invoke"](species).exit_code == 0
    path = published(tmp_path, species, "BAM")
    moved = tmp_path / "moved"
    moved.mkdir()
    r1, r2 = mapping["reads"][0]
    ref = mapping["ref"]
    for source in (r1, r2, ref):
        source.rename(moved / source.name)
    outdir = path.parent
    if move_outputs:
        outdir = outdir.rename(moved / "out")
    result = mapping["invoke"](
        species,
        r1=moved / r1.name,
        r2=moved / r2.name,
        ref=moved / ref.name,
        outdir=outdir,
    )
    assert result.exit_code == 0, result.to_json()
    assert (outdir / path.name).exists()
    assert mapping["calls"] == (1 if species == "human" else 2)


def test_pet_mapping_retry_cleans_stale_partials_under_ownership_lock(
    tmp_path, mapping
):
    assert mapping["invoke"]("dog").exit_code == 0
    path = published(tmp_path, "dog", "BAM")
    before = snapshot(path)
    partial = path.with_name(".run.killed.partial.sample_1_val_1_dog.bam")
    index = Path(str(partial) + ".bai")
    partial.write_bytes(b"killed mapping")
    index.write_bytes(b"killed index")
    mapping["failure"] = "before"
    result = mapping["invoke"]("dog")
    assert result.exit_code != 0
    assert "synthetic mapping failure" in result.error.message
    assert snapshot(path) == before
    assert not partial.exists()
    assert not index.exists()


@pytest.mark.parametrize("species", ["human", "dog"])
def test_align_drift_during_first_mapping_never_becomes_legacy_ownership(
    tmp_path, mapping, species
):
    mapping["failure"] = "drift"
    first = mapping["invoke"](species)
    assert first.exit_code == 0, first.to_json()
    warnings = {w.code: w for w in first.warnings}
    assert "alignment_ownership_unverified" in warnings
    warning = warnings["alignment_ownership_unverified"]
    assert "written" in warning.message
    assert "cannot be reused or replaced in this output folder" in warning.message
    path = published(tmp_path, species, "BAM")
    if species == "human":
        journal = json.loads(
            Path(str(path) + ".steps.json").read_text(encoding="utf-8")
        )
        assert journal["steps"]["align"]["status"] == "running"
    assert not list((path.parent / "manifests").glob("*.alignment-inputs.json"))
    mapping["failure"] = None
    result = mapping["invoke"](species)
    assert result.exit_code != 0
    assert "another output folder" in result.error.message


def test_align_missing_reads_do_not_create_requested_folder(tmp_path, mapping):
    outdir = tmp_path / "not-created"
    with pytest.raises(WGSExtractError, match="--r1 file not found"):
        align.run_align(
            api.ReadsAlignParams(
                r1=tmp_path / "missing.fq",
                ref=mapping["ref"],
                outdir=outdir,
            )
        )
    assert not outdir.exists()


def test_align_competing_owner_reports_output_not_guard(tmp_path, monkeypatch):
    from wgsextract_cli.commands.alignment import destination
    from wgsextract_cli.core.atomic_output import publication_lock

    monkeypatch.setattr(
        destination, "publication_lock", lambda path: publication_lock(path, timeout=0)
    )
    output_path = tmp_path / "aligned.bam"
    with destination.alignment_destination(output_path, {}):
        with pytest.raises(
            WGSExtractError, match="Another wgsextract run is writing.*aligned.bam"
        ):
            with destination.alignment_destination(output_path, {}):
                pytest.fail("a second owner entered the publication scope")


def test_align_unverifiable_stream_preserves_occupied_output(tmp_path, mapping):
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("requires POSIX FIFOs")
    assert mapping["invoke"]().exit_code == 0
    path = published(tmp_path, "human", "BAM")
    before = snapshot(path)
    r1 = mapping["reads"][0][0]
    r1.unlink()
    os.mkfifo(r1)
    result = mapping["invoke"]()
    assert result.exit_code != 0
    assert "another output folder" in result.error.message
    assert snapshot(path) == before
    assert mapping["calls"] == 1


@pytest.mark.parametrize("species", ["human", "dog"])
@pytest.mark.parametrize("role", ["fastq_r1", "reference"])
@pytest.mark.parametrize("change", ["localized", "size", "mtime", "unreadable"])
def test_align_placeholder_localized_during_mapping_requires_stable_metadata(
    tmp_path, mapping, monkeypatch, species, role, change
):
    import os

    from wgsextract_cli.core import step_identity

    source = mapping["reads"][0][0] if role == "fastq_r1" else mapping["ref"]
    original = source.stat()
    real_fingerprint = step_identity.file_fingerprint
    observations = []

    def placeholder_fingerprint(path):
        if Path(path) == source:
            local = mapping["calls"] > 0 and change != "unreadable"
            observations.append(local)
            if not local:
                return None
        return real_fingerprint(path)

    # Exercise the shipped sampled-identity path with tiny synthetic files,
    # rather than creating or downloading a real cloud placeholder over 64 MiB.
    monkeypatch.setattr(step_identity, "FULL_DIGEST_LIMIT", 0)
    monkeypatch.setattr(step_identity, "file_fingerprint", placeholder_fingerprint)

    def finish_mapping():
        if change == "size":
            source.write_bytes(source.read_bytes() + b"\n")
            os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        elif change == "mtime":
            os.utime(
                source, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000)
            )

    mapping["after_mapping"] = finish_mapping
    first = mapping["invoke"](species)
    assert first.exit_code == 0, first.to_json()
    assert observations[0] is False
    path = published(tmp_path, species, "BAM")
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    if change == "localized":
        assert observations[-1] is True
        assert not any(
            w.code == "alignment_ownership_unverified" for w in first.warnings
        )
        saved = json.loads(provenance.read_text(encoding="utf-8"))
        recorded = next(item for item in saved["inputs"] if item["role"] == role)
        assert recorded["fingerprint"] == real_fingerprint(source)
        assert recorded["fingerprint"] is not None
        assert recorded["size"] == original.st_size
        assert recorded["mtime_ns"] == original.st_mtime_ns
        again = mapping["invoke"](species)
        assert again.exit_code == 0, again.to_json()
        assert mapping["calls"] == (1 if species == "human" else 2)
    else:
        assert not provenance.exists()
        warnings = {w.code: w for w in first.warnings}
        assert "alignment_ownership_unverified" in warnings
        assert (
            "cannot be reused or replaced in this output folder"
            in warnings["alignment_ownership_unverified"].message
        )
        if species == "human":
            journal = json.loads(
                Path(str(path) + ".steps.json").read_text(encoding="utf-8")
            )
            assert journal["steps"]["align"]["status"] == "running"
        again = mapping["invoke"](species)
        assert again.exit_code != 0
        assert "another output folder" in again.error.message
        assert mapping["calls"] == 1


@pytest.mark.parametrize("species", ["human", "dog"])
def test_align_first_stream_warns_that_output_cannot_be_reused(
    tmp_path, mapping, species
):
    import os

    if not hasattr(os, "mkfifo"):
        pytest.skip("requires POSIX FIFOs")
    r1 = mapping["reads"][0][0]
    r1.unlink()
    os.mkfifo(r1)
    first = mapping["invoke"](species)
    assert first.exit_code == 0, first.to_json()
    path = published(tmp_path, species, "BAM")
    assert path.is_file()
    warnings = {w.code: w for w in first.warnings}
    assert "alignment_ownership_unverified" in warnings
    warning = warnings["alignment_ownership_unverified"]
    assert "was written" in warning.message
    assert "cannot be reused or replaced in this output folder" in warning.message
    assert "Choose another output folder" in warning.message
    before = snapshot(path)
    again = mapping["invoke"](species)
    assert again.exit_code != 0
    assert "the inputs cannot be verified" in again.error.message
    assert snapshot(path) == before
    assert mapping["calls"] == 1


@pytest.mark.parametrize("species", ["human", "dog"])
@pytest.mark.parametrize("fmt", ["BAM", "CRAM"])
@pytest.mark.parametrize("role", ["fastq_r1", "fastq_r2", "reference"])
@pytest.mark.parametrize("change", ["content", "missing"])
def test_align_rerun_input_drift_preserves_alignment_indexes_and_provenance(
    tmp_path, mapping, species, fmt, role, change
):
    invoke = mapping["invoke"]
    assert invoke(species, fmt).exit_code == 0
    path = published(tmp_path, species, fmt)
    for index in alignment_sidecars(path):
        if not index.exists():
            index.write_bytes(b"old alternate index")
    before = snapshot(path)
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    saved = provenance.read_bytes()
    source = {
        "fastq_r1": mapping["reads"][0][0],
        "fastq_r2": mapping["reads"][0][1],
        "reference": mapping["ref"],
    }[role]

    def change_input():
        if change == "missing":
            source.unlink()
        else:
            source.write_bytes(b"changed during mapping")

    mapping["after_mapping"] = change_input
    result = invoke(species, fmt, **({"restart": True} if species == "human" else {}))
    assert result.exit_code != 0, result.to_json()
    reason = (
        "the inputs cannot be verified"
        if change == "missing"
        else f"input {role} is different, changed or unverifiable"
    )
    assert reason in result.error.message
    assert "Existing files were preserved" in result.error.message
    assert snapshot(path) == before
    assert provenance.read_bytes() == saved
    assert mapping["calls"] == 2
    assert not list(path.parent.glob("*.partial*"))
    if species == "human":
        journal = json.loads(
            Path(str(path) + ".steps.json").read_text(encoding="utf-8")
        )
        assert journal["steps"]["align"]["status"] == "running"
        assert journal["steps"]["align"]["last_complete"]["status"] == "complete"


@pytest.mark.parametrize("check", ["discarded", "remapped"])
def test_align_staged_drift_discards_checkpoints_before_restored_input_retry(
    tmp_path, mapping, monkeypatch, check
):
    import hashlib
    import os

    from wgsextract_cli.core import staged_alignment

    mapping["staged"] = True
    workspaces = []

    def staged_pipeline(stages, *, description, stderr_dir, **kwargs):
        workspace = Path(stderr_dir)
        workspaces.append(workspace)
        if description.startswith("Staged ") and description.endswith(" alignment"):
            mapping["calls"] += 1
            if mapping["failure"] == "drift":
                mapping["reads"][0][0].write_bytes(b"changed during mapping")
            command = stages[-1]
            Path(command[command.index("-o") + 1]).write_bytes(
                f"staged alignment {mapping['calls']}".encode()
            )
        elif description == "Staged duplicate marking/sorting":
            part = workspace / "part.bam"
            part.write_bytes((workspace / "unsorted.bam").read_bytes())
            (workspace / "parts.json").write_text(
                json.dumps(
                    {
                        "parts": [
                            {
                                "name": part.name,
                                "sha256": hashlib.sha256(part.read_bytes()).hexdigest(),
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
        else:
            assert description == "Staged merge"
            command = stages[0]
            staged = Path(command[command.index("--output") + 1])
            staged.write_bytes((workspace / "part.bam").read_bytes())
            Path(written_index(staged)).write_bytes(b"staged index")

    remove_tree = output.shutil.rmtree

    def remove_workspace(directory, *args, **kwargs):
        if mapping["failure"] == "drift" and Path(directory) == workspaces[-1]:
            assert not (Path(directory) / "alignment.json").exists()
            assert not (Path(directory) / "parts.json").exists()
        return remove_tree(directory, *args, **kwargs)

    monkeypatch.setattr(output.shutil, "rmtree", remove_workspace)
    monkeypatch.setattr(staged_alignment, "get_tool_path", lambda tool: tool)
    monkeypatch.setattr(staged_alignment, "run_pipeline", staged_pipeline)
    monkeypatch.setattr(staged_alignment, "run_command", lambda *a, **kw: None)
    assert mapping["invoke"]().exit_code == 0
    path = published(tmp_path, "human", "BAM")
    for index in alignment_sidecars(path):
        if not index.exists():
            index.write_bytes(b"old alternate index")
    before = snapshot(path)
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    saved_provenance = provenance.read_bytes()
    source = mapping["reads"][0][0]
    original, stat = source.read_bytes(), source.stat()
    mapping["failure"] = "drift"
    refused = mapping["invoke"](restart=True)
    assert refused.exit_code != 0, refused.to_json()
    assert (
        "input fastq_r1 is different, changed or unverifiable" in refused.error.message
    )
    assert snapshot(path) == before
    assert provenance.read_bytes() == saved_provenance
    workspace = workspaces[-1]
    retained = workspace.exists()

    source.write_bytes(original)
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    mapping["failure"] = None
    retry = mapping["invoke"](restart=True)
    assert retry.exit_code == 0, retry.to_json()
    if check == "discarded":
        assert not retained, "refused staged alignment retained reusable checkpoints"
        assert not any(w.code == "staged_alignment_retained" for w in refused.warnings)
    else:
        assert mapping["calls"] == 3, "restored inputs resumed the refused mapping"
        assert path.read_bytes() == b"staged alignment 3"
    assert not workspace.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="pbmm2 has no Windows build")
def test_align_pbmm2_input_drift_preserves_alignment_and_indexes(
    tmp_path, mapping, monkeypatch
):
    from wgsextract_cli.commands.alignment import backends, preparation

    assert mapping["invoke"](r2=None).exit_code == 0
    path = tmp_path / "out" / "run.R1.sample_1_val_1_aligned.bam"
    for index in alignment_sidecars(path):
        if not index.exists():
            index.write_bytes(b"old alternate index")
    before = snapshot(path)
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    saved = provenance.read_bytes()
    calls = []

    def map_pbmm2(command):
        assert command[:2] == ["pbmm2", "align"]
        calls.append(command[4])
        Path(command[4]).write_bytes(b"new pbmm2 alignment")
        mapping["reads"][0][0].write_bytes(b"changed during mapping")

    monkeypatch.setattr(preparation, "verify_dependencies", lambda *a: None)
    monkeypatch.setattr(preparation, "log_dependency_info", lambda *a: None)
    monkeypatch.setattr(backends, "run_command", map_pbmm2)
    monkeypatch.setattr(backends, "check_primary_reads", lambda *a, **kw: None)
    monkeypatch.setattr(
        output,
        "run_sam_index",
        lambda path, *, index, **kw: Path(index).write_bytes(b"new pbmm2 index"),
    )
    result = mapping["invoke"](r2=None, aligner="pbmm2", platform="hifi", restart=True)
    assert result.exit_code != 0, result.to_json()
    assert (
        "input fastq_r1 is different, changed or unverifiable" in result.error.message
    )
    assert len(calls) == 1
    assert snapshot(path) == before
    assert provenance.read_bytes() == saved
    assert not list(path.parent.glob("*.partial*"))


@pytest.mark.parametrize("species", ["human", "dog"])
@pytest.mark.parametrize("fmt", ["BAM", "CRAM"])
@pytest.mark.parametrize("atomic", [False, True])
def test_align_provenance_write_failure_restores_published_generation(
    tmp_path, mapping, monkeypatch, species, fmt, atomic
):
    from wgsextract_cli.commands.alignment import destination

    invoke = mapping["invoke"]
    assert invoke(species, fmt, atomic=atomic).exit_code == 0
    path = published(tmp_path, species, fmt)
    for index in alignment_sidecars(path):
        if not index.exists():
            index.write_bytes(b"old alternate index")
    before = snapshot(path)
    provenance = path.parent / "manifests" / (path.name + ".alignment-inputs.json")
    saved = provenance.read_bytes()
    attempts = []

    def fail_provenance_write(target, data):
        assert target == provenance
        # Fail after the new alignment and index have replaced the old set.
        assert path.read_bytes() != before[path]
        assert (
            Path(written_index(path)).read_bytes() != before[Path(written_index(path))]
        )
        attempts.append(target)
        raise OSError("synthetic provenance write failure")

    with monkeypatch.context() as patch:
        patch.setattr(destination, "atomic_write", fail_provenance_write)
        result = invoke(
            species,
            fmt,
            atomic=atomic,
            **({"restart": True} if species == "human" else {}),
        )
    assert result.exit_code != 0, result.to_json()
    assert "synthetic provenance write failure" in result.error.message
    assert attempts == [provenance]
    assert snapshot(path) == before
    assert provenance.read_bytes() == saved
    assert not list(path.parent.glob("*.partial*"))
    # The restored ownership must still authorize the next same-input rerun.
    retry = invoke(
        species,
        fmt,
        atomic=atomic,
        **({"restart": True} if species == "human" else {}),
    )
    assert retry.exit_code == 0, retry.to_json()
    assert path.read_bytes() != before[path]
    assert provenance.read_bytes() != saved
