"""API fastp keeps compatible names without replacing another input pair (#3297)."""

import gzip
import json
import os
import random
from pathlib import Path

import pytest

from tests.htslib_helpers import needs_tools, write_read_pairs
from wgsextract_cli import api


def read_pair(folder, run="R1", suffix=".fq", reverse=False):
    sequence = "".join(random.Random(3297).choices("ACGT", k=2000))
    paths = tuple(folder / f"run.{run}.sample_{i}_val_{i}.fq" for i in (1, 2))
    write_read_pairs(sequence, *paths, range(0, 1500, 100))
    renamed = []
    for path in paths:
        dest = path.with_suffix(suffix)
        if suffix.endswith(".gz"):
            dest.write_bytes(gzip.compress(path.read_bytes()))
            path.unlink()
        elif path != dest:
            path.rename(dest)
        renamed.append(dest)
    return tuple(reversed(renamed)) if reverse else tuple(renamed)


def run_pair(pair, outdir):
    return api.qc.fastp(
        api.FastpParams(r1=pair[0], r2=pair[1], outdir=outdir, threads=1),
        check=False,
    )


def snapshot(result):
    paths = [Path(record.path) for record in result.outputs]
    paths.append(Path(result.manifest))
    return {path: path.read_bytes() for path in paths}


def assert_conflict(result, before):
    assert result.status == "failed"
    assert "choose another output folder" in result.error.message
    assert {path: path.read_bytes() for path in before} == before


@needs_tools("fastp")
@pytest.mark.parametrize("suffix", [".fq", ".fastq", ".fq.gz", ".fastq.gz"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("destination", ["explicit", "default", "configured"])
def test_fastp_numeric_run_conflict_preserves_whole_generation(
    tmp_path, monkeypatch, suffix, reverse, destination
):
    first = read_pair(tmp_path, suffix=suffix, reverse=reverse)
    second = read_pair(tmp_path, run="R2", suffix=suffix, reverse=reverse)
    out = tmp_path / "out" if destination == "explicit" else None
    if destination == "configured":
        from wgsextract_cli.core.config import settings

        monkeypatch.setitem(settings, "output_directory", str(tmp_path / "configured"))
    result = run_pair(first, out)
    assert result.status == "ok"
    before = snapshot(result)
    assert len(before) == 5
    mate = 2 if reverse else 1
    assert (
        Path(result.outputs[0].path).name
        == f"run.sample_{mate}_val_{mate}_fp_1.fastq.gz"
    )
    assert_conflict(run_pair(second, out), before)


@needs_tools("fastp")
def test_fastp_same_input_rerun_and_changed_input(tmp_path):
    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    first = run_pair(pair, out)
    assert first.status == "ok"
    second = run_pair(pair, out)
    assert second.status == "ok"
    assert second.manifest == first.manifest
    before = snapshot(second)
    # Preserve size: pathname and file length alone cannot establish ownership.
    data = pair[1].read_bytes()
    info = pair[1].stat()
    pair[1].write_bytes(data.replace(b"A", b"C"))
    os.utime(pair[1], ns=(info.st_atime_ns, info.st_mtime_ns))
    assert_conflict(run_pair(pair, out), before)


@needs_tools("fastp")
@pytest.mark.parametrize("manifest", ["missing", "corrupt", "legacy"])
def test_fastp_unverifiable_existing_generation_preserved(tmp_path, manifest):
    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    first = run_pair(pair, out)
    path = Path(first.manifest)
    if manifest == "missing":
        path.unlink()
    elif manifest == "corrupt":
        path.write_text("{broken", encoding="utf-8")
    else:
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["details"] = None
        path.write_text(json.dumps(doc), encoding="utf-8")
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    assert_conflict(run_pair(pair, out), before)
    assert {p for p in out.rglob("*") if p.is_file()} == set(before)


@needs_tools("fastp")
def test_fastp_ordinary_names_unchanged(tmp_path):
    pair = tuple(
        p.rename(tmp_path / f"sample_R{i}.fq")
        for i, p in enumerate(read_pair(tmp_path), 1)
    )
    result = run_pair(pair, tmp_path / "out")
    assert result.status == "ok"
    assert {Path(r.path).name for r in result.outputs} == {
        "sample_fp_1.fastq.gz",
        "sample_fp_2.fastq.gz",
        "sample_fastp.json",
        "sample_fastp.html",
    }


@needs_tools("fastp")
@pytest.mark.parametrize("after_write", [False, True])
def test_fastp_manifest_failure_rolls_back_all_outputs(
    tmp_path, monkeypatch, after_write
):
    from wgsextract_cli.core.results import CommandResult

    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    before = snapshot(run_pair(pair, out))
    original = CommandResult.write_manifest

    def fail_manifest(result):
        if after_write:
            original(result)
        raise OSError("synthetic manifest failure")

    monkeypatch.setattr(CommandResult, "write_manifest", fail_manifest)
    assert_conflict(run_pair(pair, out), before)


@needs_tools("fastp")
def test_fastp_lock_covers_conflict_decision_and_manifest(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from wgsextract_cli.commands.qc.fastp_publication import FastpPublication
    from wgsextract_cli.core import atomic_output
    from wgsextract_cli.core.results import CommandResult

    held = []
    events = []
    original_lock = atomic_output.publication_lock
    original_check = FastpPublication.check
    original_manifest = CommandResult.write_manifest

    @contextmanager
    def tracked_lock(*args, **kwargs):
        with original_lock(*args, **kwargs):
            held.append(args[0])
            try:
                yield
            finally:
                held.pop()

    def check(publication, manifest, targets):
        assert held
        events.append(("check", held[0]))
        return original_check(publication, manifest, targets)

    def write_manifest(result):
        assert held
        events.append(("manifest", held[0]))
        return original_manifest(result)

    monkeypatch.setattr(atomic_output, "publication_lock", tracked_lock)
    monkeypatch.setattr(FastpPublication, "check", check)
    monkeypatch.setattr(CommandResult, "write_manifest", write_manifest)
    result = run_pair(read_pair(tmp_path), tmp_path / "out")
    assert result.status == "ok"
    assert [event[0] for event in events] == ["check", "manifest"]
    assert events[0][1] == events[1][1]
    assert not held


@needs_tools("fastp")
def test_fastp_legacy_partial_set_preserved(tmp_path):
    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    legacy = out / "run.sample_1_val_1_fastp.html"
    legacy.write_bytes(b"previous report")
    assert_conflict(run_pair(pair, out), {legacy: legacy.read_bytes()})
    assert {p for p in out.rglob("*") if p.is_file()} == {legacy}


@needs_tools("fastp")
def test_fastp_cli_keeps_legacy_overwrite_semantics(tmp_path):
    from tests.cli_helpers import run_cli

    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    args = [
        "qc",
        "fastp",
        "--r1",
        str(pair[0]),
        "--r2",
        str(pair[1]),
        "--threads",
        "1",
        "--outdir",
        str(out),
        "--json",
    ]
    code, stdout, stderr = run_cli(args)
    assert code == 0, stderr
    first = json.loads(stdout)
    pair[1].write_bytes(pair[1].read_bytes().replace(b"A", b"C"))
    code, stdout, stderr = run_cli(args)
    assert code == 0, stderr
    second = json.loads(stdout)
    assert {r["path"] for r in first["outputs"]} == {
        r["path"] for r in second["outputs"]
    }
    assert (
        Path(second["outputs"][0]["path"]).name == "run.R1.sample_val_1_fp_1.fastq.gz"
    )


@needs_tools("fastp")
def test_fastp_result_card_preserved_on_conflict(tmp_path):
    from wgsextract_cli.core import execution_context

    with execution_context.bound(result_card=True):
        first = run_pair(read_pair(tmp_path), tmp_path / "out")
        before = snapshot(first)
        assert len(before) == 6
        assert_conflict(
            run_pair(read_pair(tmp_path, run="R2"), tmp_path / "out"), before
        )


@pytest.mark.skipif(
    os.name == "nt",
    reason="Parent capture uses POSIX paths and LF reads; the hook branch is platform-independent.",
)
def test_runtime_without_publication_hook_keeps_manifest_bytes(tmp_path):
    from wgsextract_cli.api._runtime import execute
    from wgsextract_cli.core.results import current_result

    pair = read_pair(tmp_path)
    output = tmp_path / "out" / "unchanged.txt"

    def impl(params):
        output.write_bytes(b"unchanged output\n")
        current_result().add_output(output, "report")

    result = execute(api.FastqcParams(input=pair[0], outdir=output.parent), impl)
    assert output.read_bytes() == b"unchanged output\n"
    # Captured from parent 6de630a5e307745d60b492ea0b7a1b3d828a6cee.
    # Replace only run-specific values, not field names, order or whitespace.
    text = Path(result.manifest).read_text(encoding="utf-8")
    doc = json.loads(text)
    for key in ("version", "platform", "python", "started", "finished", "elapsed_s"):
        text = text.replace(
            f'"{key}": {json.dumps(doc["provenance"][key])}', f'"{key}": "<{key}>"'
        )
    for record in (*doc["inputs"], *doc["outputs"]):
        text = text.replace(
            f'"mtime": {json.dumps(record["mtime"])}', '"mtime": "<mtime>"'
        )
    text = text.replace(doc["run"]["id"], "<run-id>")
    text = text.replace(str(tmp_path), "<work>")
    expected = Path(__file__).parent / "fixtures/fastp_publication/unhooked-parent.json"
    assert text.encode("utf-8") == expected.read_bytes()


def concurrent_fastp(pair, out, config, barrier, results):
    api.use_config(config)
    barrier.wait(timeout=30)
    result = run_pair(pair, out)
    results.put(
        (
            result.status,
            snapshot(result) if result.status == "ok" else result.error.message,
        )
    )


@needs_tools("fastp")
def test_fastp_concurrent_numeric_runs_have_one_owner(tmp_path):
    import multiprocessing

    import tomli_w

    config = tmp_path / "config.toml"
    config.write_text(
        tomli_w.dumps(
            {
                "state_directory": str(tmp_path / "state"),
                "mygenomes_library": str(tmp_path / "library"),
            }
        ),
        encoding="utf-8",
    )
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=concurrent_fastp,
            args=(
                read_pair(tmp_path, run=run),
                tmp_path / "out",
                config,
                barrier,
                results,
            ),
        )
        for run in ("R1", "R2")
    ]
    try:
        for process in processes:
            process.start()
        outcomes = [results.get(timeout=60) for _ in processes]
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
        assert sorted(status for status, _ in outcomes) == ["failed", "ok"]
        for status, payload in outcomes:
            if status == "ok":
                assert {p: p.read_bytes() for p in payload} == payload
            else:
                assert "choose another output folder" in payload
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        results.close()


@needs_tools("fastp")
def test_fastp_input_changed_during_processing_is_not_published(tmp_path, monkeypatch):
    from wgsextract_cli.commands.qc import commands

    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    before = snapshot(run_pair(pair, out))
    original = commands.run_command

    def change_input(*args, **kwargs):
        result = original(*args, **kwargs)
        pair[0].write_bytes(pair[0].read_bytes().replace(b"A", b"C"))
        return result

    monkeypatch.setattr(commands, "run_command", change_input)
    failed = run_pair(pair, out)
    assert_conflict(failed, before)
    assert "during this run" in failed.error.message


@needs_tools("fastp")
def test_fastp_same_inputs_with_parent_components_rerun(tmp_path):
    pair = read_pair(tmp_path)
    child = tmp_path / "child"
    child.mkdir()
    pair = tuple(child / ".." / path.name for path in pair)
    out = tmp_path / "out"
    first = run_pair(pair, out)
    second = run_pair(pair, out)
    assert first.status == second.status == "ok"
    assert first.manifest == second.manifest


@needs_tools("fastp")
def test_fastp_invalid_destination_preserves_generation(tmp_path):
    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    first = run_pair(pair, out)
    output = Path(first.outputs[0].path)
    output.unlink()
    output.mkdir()
    (output / "keep.txt").write_bytes(b"preserve this folder")
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    assert_conflict(run_pair(pair, out), before)
    assert output.is_dir()


@pytest.mark.parametrize("identity_kind", ["missing_digest", "online_only", "fifo"])
def test_fastp_unverifiable_input_can_publish_only_to_empty_folder(
    tmp_path, monkeypatch, identity_kind
):
    from wgsextract_cli.commands.qc import commands
    from wgsextract_cli.core import step_identity

    pair = read_pair(tmp_path)
    if identity_kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("named pipe requires POSIX")
        pair[0].unlink()
        os.mkfifo(pair[0])
    else:
        monkeypatch.setattr(step_identity, "FULL_DIGEST_LIMIT", 1)
        if identity_kind == "online_only":
            monkeypatch.setattr(step_identity, "is_cloud_offline", lambda info: True)
        else:
            monkeypatch.setattr(step_identity, "file_fingerprint", lambda path: None)

    called = []

    def synthetic_fastp(cmd):
        # Do not drain a FIFO or hydrate a placeholder just to establish identity.
        called.append(cmd)
        for flag in ("-o", "-O", "-h"):
            Path(cmd[cmd.index(flag) + 1]).write_bytes(b"synthetic tool output")
        Path(cmd[cmd.index("-j") + 1]).write_text(
            json.dumps(
                {
                    "summary": {
                        "before_filtering": {"total_reads": 2},
                        "after_filtering": {"total_reads": 2, "q30_rate": 1},
                    }
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(commands, "verify_dependencies", lambda tools: None)
    monkeypatch.setattr(commands, "log_dependency_info", lambda tools: None)
    monkeypatch.setattr(commands, "run_command", synthetic_fastp)
    out = tmp_path / "out"
    first = run_pair(pair, out)
    assert first.status == "ok"
    assert called
    assert not (first.details or {}).get("fastp_inputs")
    before = snapshot(first)
    assert_conflict(run_pair(pair, out), before)


@needs_tools("fastp")
def test_fastp_failed_default_run_removes_empty_folder(tmp_path):
    r1 = tmp_path / "empty.fq"
    r1.write_bytes(b"")
    result = api.qc.fastp(api.FastpParams(r1=r1, threads=1), check=False)
    assert result.status == "failed"
    assert result.outputs == []
    assert not (tmp_path / "WGSEv6").exists()


@needs_tools("fastp")
def test_fastp_failed_run_keeps_failure_card_and_manifest(tmp_path):
    from wgsextract_cli.core import execution_context

    r1 = tmp_path / "empty.fq"
    r1.write_bytes(b"")
    with execution_context.bound(result_card=True):
        result = api.qc.fastp(api.FastpParams(r1=r1, threads=1), check=False)
    assert result.status == "failed"
    assert [record.role for record in result.outputs] == ["result_card"]
    assert Path(result.outputs[0].path).is_file()
    document = json.loads(Path(result.manifest).read_text(encoding="utf-8"))
    assert document["status"] == "failed"
    assert [record["role"] for record in document["outputs"]] == ["result_card"]
    assert not list((tmp_path / "WGSEv6").glob("wgse_fastp_*"))


@needs_tools("fastp")
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_fastp_staged_failure_never_claims_previous_outputs(
    tmp_path, monkeypatch, outcome
):
    from wgsextract_cli.commands.qc import commands
    from wgsextract_cli.core import execution_context
    from wgsextract_cli.core.utils import WGSExtractError

    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    before = snapshot(run_pair(pair, out))
    token = api.CancelToken()

    original = commands.run_fastp

    def fail_after_processing(*args, **kwargs):
        original(*args, **kwargs)
        if outcome == "cancelled":
            token.cancel()
        else:
            raise WGSExtractError("synthetic failure after staging")

    monkeypatch.setattr(commands, "run_fastp", fail_after_processing)
    with execution_context.bound(result_card=True):
        result = api.qc.fastp(
            api.FastpParams(r1=pair[0], r2=pair[1], outdir=out, threads=1),
            cancel=token,
            check=False,
        )
    assert result.status == outcome
    assert result.outputs == []
    assert result.manifest is None
    assert {p: p.read_bytes() for p in before} == before
    assert {p for p in out.rglob("*") if p.is_file()} == set(before)


@needs_tools("fastp")
def test_fastp_single_end_rerun_and_changed_input(tmp_path):
    r1, _ = read_pair(tmp_path)
    params = api.FastpParams(r1=r1, outdir=tmp_path / "out", threads=1)
    first = api.qc.fastp(params)
    second = api.qc.fastp(params)
    assert first.manifest == second.manifest
    assert {r.role for r in second.outputs} == {
        "trimmed_fastq_r1",
        "fastp_report_json",
        "fastp_report_html",
    }
    before = snapshot(second)
    r1.write_bytes(r1.read_bytes().replace(b"A", b"C"))
    assert_conflict(api.qc.fastp(params, check=False), before)


@needs_tools("fastp")
def test_fastp_api_preserves_current_cli_results(tmp_path):
    from tests.cli_helpers import run_cli

    pair = tuple(
        p.rename(tmp_path / f"sample_R{i}.fq")
        for i, p in enumerate(read_pair(tmp_path), 1)
    )
    out = tmp_path / "out"
    code, stdout, stderr = run_cli(
        [
            "qc",
            "fastp",
            "--r1",
            str(pair[0]),
            "--r2",
            str(pair[1]),
            "--threads",
            "1",
            "--outdir",
            str(out),
            "--json",
        ]
    )
    assert code == 0, stderr
    document = json.loads(stdout)
    paths = [Path(record["path"]) for record in document["outputs"]]
    paths.append(Path(document["manifest"]))
    before = {p: p.read_bytes() for p in paths}
    assert_conflict(run_pair(pair, out), before)


@needs_tools("fastp")
@pytest.mark.parametrize("phase", ["lock_wait", "input_verification"])
@pytest.mark.parametrize("check", [False, True])
def test_fastp_cancel_during_publication_preserves_generation(
    tmp_path, monkeypatch, phase, check
):
    from contextlib import ExitStack, contextmanager
    from types import SimpleNamespace

    from wgsextract_cli.commands.qc.fastp_publication import FastpPublication
    from wgsextract_cli.core import atomic_output, file_lock
    from wgsextract_cli.core.operation_signals import EXIT_CANCELLED, Cancelled

    pair = read_pair(tmp_path)
    out = tmp_path / "out"
    before = snapshot(run_pair(pair, out))
    assert len(before) == 5
    token = api.CancelToken()
    original_lock = atomic_output.publication_lock
    original_check = FastpPublication.check

    @contextmanager
    def cancel_while_waiting(*args, **kwargs):
        with ExitStack() as holder, monkeypatch.context() as patch:
            holder.enter_context(original_lock(*args, **kwargs))

            def cancel_and_release(seconds):
                token.cancel()
                holder.close()

            # Cancel on a real contended lock's first retry, without a timed race.
            patch.setattr(
                file_lock,
                "time",
                SimpleNamespace(
                    monotonic=file_lock.time.monotonic, sleep=cancel_and_release
                ),
            )
            with original_lock(*args, **kwargs):
                yield

    def cancel_while_verifying(publication, manifest, targets):
        original_check(publication, manifest, targets)
        token.cancel()

    if phase == "lock_wait":
        monkeypatch.setattr(atomic_output, "publication_lock", cancel_while_waiting)
    else:
        monkeypatch.setattr(FastpPublication, "check", cancel_while_verifying)

    params = api.FastpParams(r1=pair[0], r2=pair[1], outdir=out, threads=1)
    if check:
        with pytest.raises(api.CommandFailed) as caught:
            api.qc.fastp(params, cancel=token)
        result = caught.value.result
        assert isinstance(caught.value.__cause__, Cancelled)
    else:
        result = api.qc.fastp(params, cancel=token, check=False)
    assert token.cancelled
    assert result.status == "cancelled"
    assert result.exit_code == EXIT_CANCELLED
    assert result.error.kind == "cancelled"
    assert "choose another output folder" not in result.error.message
    assert result.outputs == []
    assert result.manifest is None
    assert {p: p.read_bytes() for p in before} == before
    assert {p for p in out.rglob("*") if p.is_file()} == set(before)
