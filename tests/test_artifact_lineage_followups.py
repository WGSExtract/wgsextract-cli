"""#1379: run lineage pilot follow-ups. Server read scope in subprocesses
and index sidecars, index parser bounds, calling ancestry through VCF
transformations, cancelled steps, chain-annotate's annotator runs and
non-regular manifest candidates."""

from __future__ import annotations

import contextlib
import functools
import gzip
import json
import os
import shutil
import struct
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import (
    _CompletedProcess,
    _deliver_stream,
    install_in_process_cli_children,
)
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.lineage_test_helpers import (
    prepared_called_snps,
    run_cli_in_process,
    snp_bam_sample,
)
from tests.prepared_data import cacheable_tool, copy_prepared
from tests.test_artifact_lineage import (
    _VALIDATOR,
    _bam,
    _call_snps,
    _calls_with_manifest_outside,
    _clinvar_config,
    _error_code,
    _manifest,
    _other_vcf,
    _output,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_REAL_BUILD_PARSER = cli_parser.build_parser
_PIXI_INFO_CACHE: dict[object, tuple[int, str, str]] = {}


@functools.lru_cache(maxsize=16)
def _cached_lazy_parser(
    settings_key: tuple[tuple[str, str], ...],
) -> tuple[Any, Any]:
    del settings_key
    return _REAL_BUILD_PARSER(lazy=True)


def _pixi_info_cache_key(
    cmd: list[str],
    cwd: str | os.PathLike[str] | None,
    env: Mapping[str, str] | None,
) -> tuple[object, ...] | None:
    if len(cmd) < 3 or cmd[1] != "info" or cmd[2] != "--json":
        return None
    rest = cmd[3:]
    manifest: Path | None = None
    if rest:
        if len(rest) == 2 and rest[0] == "--manifest-path":
            manifest = Path(rest[1]).absolute()
        else:
            return None
    effective_env = env if env is not None else os.environ
    exe = cmd[0]
    candidate = (
        shutil.which(exe, path=effective_env.get("PATH"))
        if os.sep not in exe and "/" not in exe
        else exe
    )
    if not candidate or not cacheable_tool(candidate):
        return None
    resolved = Path(candidate).resolve()
    if resolved.name.lower() not in {"pixi", "pixi.exe"}:
        return None
    files: list[Path] = [resolved]
    roots: list[Path]
    if manifest is not None:
        files.append(manifest)
        roots = [manifest.parent]
        cwd_key: str | None = None
    else:
        cwd_path = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        cwd_key = str(cwd_path)
        roots = [cwd_path, *cwd_path.parents]
        if inherited := effective_env.get("PIXI_PROJECT_MANIFEST"):
            inherited_path = Path(inherited).absolute()
            files.append(inherited_path)
            roots.append(inherited_path.parent)
    for root in roots:
        files.extend(
            root / name
            for name in (
                "pixi.toml",
                "pyproject.toml",
                "pixi.lock",
                ".pixi/config.toml",
            )
        )
    home = Path(
        effective_env.get("HOME")
        or effective_env.get("USERPROFILE")
        or str(Path.home())
    )
    config_candidates = [
        home / ".pixi" / "config.toml",
        home / ".config" / "pixi" / "config.toml",
        Path("/etc/pixi/config.toml"),
    ]
    if appdata := effective_env.get("APPDATA"):
        config_candidates.append(Path(appdata).absolute() / "pixi" / "config.toml")
    if programdata := effective_env.get("PROGRAMDATA"):
        config_candidates.append(Path(programdata).absolute() / "pixi" / "config.toml")
    if cfg := effective_env.get("PIXI_CONFIG_FILE"):
        config_candidates.append(Path(cfg).absolute())
    if pixi_home := effective_env.get("PIXI_HOME"):
        config_candidates.append(Path(pixi_home).absolute() / "config.toml")
    if xdg_cfg := effective_env.get("XDG_CONFIG_HOME"):
        config_candidates.append(Path(xdg_cfg).absolute() / "pixi" / "config.toml")
    files.extend(config_candidates)
    existing_stamps = tuple(
        (path, stamp)
        for path in dict.fromkeys(files)
        if (stamp := file_stamp(path)) is not None
    )
    overrides = tuple(
        sorted(
            (k, v)
            for k, v in effective_env.items()
            if k
            in {
                "PIXI_NO_CONFIG",
                "PIXI_CONFIG_FILE",
                "PIXI_HOME",
                "PIXI_PROJECT_MANIFEST",
            }
            or k.startswith("CONDA_OVERRIDE_")
        )
    )
    return (resolved, manifest, cwd_key, existing_stamps, overrides)


def _install_pixi_info_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        command: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd = [os.fspath(part) for part in command]
        stdin = kwargs.get("stdin")
        env = kwargs.get("env")
        cwd = kwargs.get("cwd")
        if stdin in (None, subprocess.DEVNULL):
            key = _pixi_info_cache_key(
                cmd, cwd, env if isinstance(env, Mapping) else None
            )
            if key is not None:
                cached = _PIXI_INFO_CACHE.get(key)
                if cached is None:
                    try:
                        proc = subprocess.run(
                            cmd,
                            cwd=cwd,
                            env=dict(env) if isinstance(env, Mapping) else None,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                        )
                    except OSError:
                        return prev_spawn(
                            self, name, command, factory=factory, **kwargs
                        )
                    cached = (proc.returncode, proc.stdout, proc.stderr)
                    if proc.returncode == 0:
                        _PIXI_INFO_CACHE[key] = cached
                code, stdout_text, stderr_text = cached
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                stdout_target = kwargs.get("stdout")
                stderr_target = kwargs.get("stderr")
                if stderr_target == subprocess.STDOUT:
                    stdout_text += stderr_text
                    stderr_text = ""
                    stderr_target = None
                out_stream, out_data = _deliver_stream(
                    stdout_target, stdout_text, text=text, fallback_stream=None
                )
                err_stream, err_data = _deliver_stream(
                    stderr_target, stderr_text, text=text, fallback_stream=None
                )
                return _CompletedProcess(
                    cmd,
                    code,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
        return prev_spawn(self, name, command, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_lineage_followups(monkeypatch: pytest.MonkeyPatch) -> None:
    install_in_process_cli_children(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    _install_pixi_info_cache(monkeypatch)

    def _build_parser(*, lazy: bool = False) -> tuple[Any, Any]:
        if not lazy:
            return _REAL_BUILD_PARSER(lazy=False)
        key = tuple(
            sorted((k, repr(v)) for k, v in settings.items() if k != "state_directory")
        )
        return _cached_lazy_parser(key)

    monkeypatch.setattr(cli_parser, "build_parser", _build_parser)


@pytest.fixture(scope="module")
def _other_bam_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("lineage-other-bam")
    return Path(_bam(root / "other.bam", 3000, sample="NA12878"))


def _copy_other_bam(template: Path, dest: Path) -> str:
    copy_prepared(template, dest)
    bai = Path(f"{template}.bai")
    if bai.is_file():
        copy_prepared(bai, Path(f"{dest}.bai"))
    return str(dest)


def _filter(vcf: Path, outdir: Path) -> Path:
    code, _, stderr = run_cli_in_process([
        "vcf", "filter", "--vcf-input", str(vcf), "--expr", "QUAL>0",
        "--outdir", str(outdir),
    ])  # fmt: skip
    assert code == 0, stderr
    return outdir / "filtered.vcf.gz"


@needs_htslib
@pytest.mark.parametrize("called_here", [True, False])
def test_1379_filtered_calls_of_another_person_are_refused_like_the_calls(
    tmp_path: Path, called_here: bool, _other_bam_template: Path
) -> None:
    # #1379: a VCF filtered from wgsextract's calls keeps the reads' sample,
    # so another person's reads are refused, not only warned about. Filtered
    # from a VCF nobody recorded, a name mismatch still only warns.
    _sample, calls = prepared_called_snps(tmp_path)
    vcf = calls / "s_snp.vcf.gz"
    if not called_here:
        (calls / "manifests" / "s_snp.vcf.manifest.json").unlink()
    filtered = _filter(vcf, tmp_path / "filtered")
    artifact = _output(_manifest(filtered.parent / "manifests" / "filtered.vcf.manifest.json"),
                       "filtered_vcf")["artifact"]  # fmt: skip
    assert [Path(r["path"]).name for r in artifact["called_from"]] == (
        ["s.bam"] if called_here else []
    )
    other = _copy_other_bam(_other_bam_template, tmp_path / "other.bam")
    code, stdout, _ = run_cli_in_process([
        "--json", "analyze", "comprehensive", "--dry-run", "--input", other,
        "--vcf-inputs", str(filtered), "--outdir", str(tmp_path / "a"),
    ])  # fmt: skip
    document = json.loads(stdout)
    if called_here:
        assert code == 1
        assert document["error"]["code"] == "sample_mismatch"
    else:
        assert code == 0, stdout
        assert "sample_mismatch" in {w["code"] for w in document["warnings"]}


@needs_htslib
def test_1379_renamed_samples_lose_their_calling_ancestry(tmp_path: Path) -> None:
    # #1379: only a transformation that keeps the calls' samples carries the
    # reads they were called from; a renamed sample may be anyone's.
    from wgsextract_cli.core.results import CommandResult

    _sample, calls = prepared_called_snps(tmp_path)
    vcf = calls / "s_snp.vcf.gz"
    names = tmp_path / "names.txt"
    names.write_text("NA12878\n", encoding="utf-8")
    renamed = tmp_path / "renamed.vcf.gz"
    run_command(
        ["bcftools", "reheader", "-s", str(names), "-o", str(renamed), str(vcf)]
    )
    kept = tmp_path / "kept.vcf.gz"
    run_command(["bcftools", "view", "-Oz", "-o", str(kept), str(vcf)])
    result = CommandResult(command="vcf filter")
    result.add_input(vcf, "vcf_input")
    result.add_output(renamed, "renamed_vcf")
    result.add_output(kept, "kept_vcf")
    result.finalize(probe_tools=False)
    document = json.loads(result.to_json())
    assert [Path(r["path"]).name for r in
            _output(document, "kept_vcf")["artifact"]["called_from"]] == ["s.bam"]  # fmt: skip
    assert _output(document, "renamed_vcf")["artifact"]["called_from"] == []


@needs_htslib
def test_1379_a_server_jobs_steps_never_read_a_manifest_outside_its_folders(
    tmp_path: Path,
) -> None:
    # #1379: analyze's steps run as subprocesses, which kept no read scope
    # and followed the input's manifest link out of the server's folders.
    from tests.server_helpers import _serve
    from wgsextract_cli.core.config import get_config_path, reload_settings

    sample, calls = prepared_called_snps(tmp_path)
    allowed = tmp_path / "allowed"
    vcf = _calls_with_manifest_outside(tmp_path, sample, allowed, calls=calls)
    config = _clinvar_config(allowed, sample)
    get_config_path().write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    reload_settings()
    analysis = allowed / "analysis"
    with _serve(tmp_path, [allowed]) as client:
        status, job = client.request(
            "POST",
            "/ops/analyze/comprehensive?wait=600",
            {"vcf_inputs": [str(vcf)], "outdir": str(analysis), "threads": 1},
        )
    assert status == 200 and job["status"] == "succeeded", job
    documents = [_manifest(p) for p in analysis.rglob("*.manifest.json")]
    steps = [d for d in documents if d["run"]["parent"]]
    assert {d["command"] for d in steps} >= {"annotate chain"}
    for document in steps:
        for record in document["inputs"]:
            if record["path"] == str(vcf):
                assert record["artifact"]["origin"] == "external"
                assert record["artifact"]["producer"] is None


@needs_htslib
def test_1379_an_index_link_out_of_the_read_scope_is_not_inspected(
    tmp_path: Path,
) -> None:
    # #1379: a .csi beside the input linking out of a server job's folders
    # (here another file's index) was opened to judge the input's index.
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.results import CommandResult

    sample, calls = prepared_called_snps(tmp_path)
    allowed = tmp_path / "allowed"
    vcf = _calls_with_manifest_outside(tmp_path, sample, allowed, calls=calls)
    Path(f"{vcf}.csi").symlink_to(f"{_other_vcf(tmp_path)}.csi")

    def index(scope: Any) -> dict[str, Any]:
        result = CommandResult(command="vcf filter")
        with scope:
            result.add_input(vcf, "vcf_input")
            result.finalize(probe_tools=False)
        return dict(json.loads(result.to_json())["inputs"][0]["artifact"]["index"])

    assert index(contextlib.nullcontext())["state"] == "mismatched"
    assert index(read_scope.limited_to_folders([allowed])) == {
        "path": f"{vcf}.tbi",
        "state": "ready",
    }


def _negative_bin_count(index: Path) -> None:
    """Rewrite the first reference's bin count as -1."""
    data = index.read_bytes()
    bai = data.startswith(b"BAI\x01")
    raw = bytearray(data if bai else gzip.decompress(data))
    at = 8  # magic, n_ref
    if not bai:
        (names,) = struct.unpack_from("<i", raw, 32)
        at = 36 + names
    struct.pack_into("<i", raw, at, -1)
    index.write_bytes(bytes(raw) if bai else gzip.compress(bytes(raw)))


@needs_htslib
@pytest.mark.parametrize("kind", ["bai", "tbi"])
def test_1379_an_index_with_a_negative_count_is_refused(
    tmp_path: Path, kind: str
) -> None:
    # #1379: a crafted index with n_bin = -1 read as ready.
    if kind == "bai":
        sample = snp_bam_sample(tmp_path / "in")
        _negative_bin_count(Path(f"{sample.bam}.bai"))
        argv = ["call", "small", "--input", sample.bam, "--ref", sample.ref,
                "--ploidy", "2", "--region", "chr1:500-2500"]  # fmt: skip
    else:
        _sample, calls = prepared_called_snps(tmp_path)
        _negative_bin_count(calls / "s_snp.vcf.gz.tbi")
        argv = ["analyze", "comprehensive", "--vcf-inputs",
                str(calls / "s_snp.vcf.gz")]  # fmt: skip
    code, stdout, _ = run_cli_in_process(
        ["--json", *argv, "--outdir", str(tmp_path / "out")]
    )
    assert code == 1
    assert _error_code(stdout) == "index_mismatch"


@needs_htslib
def test_1379_chain_annotate_lists_its_annotators_runs(tmp_path: Path) -> None:
    # #1379: the annotators' manifests go with the intermediates, so only
    # chain-annotate's own manifest can name their runs.
    sample, calls = prepared_called_snps(tmp_path)
    config = _clinvar_config(tmp_path, sample)
    out = tmp_path / "out"
    code, _, stderr = run_cli_in_process([
        "--config", str(config), "annotate", "chain", "--annotations", "clinvar",
        "--input", str(calls / "s_snp.vcf.gz"), "--outdir", str(out),
    ])  # fmt: skip
    assert code == 0, stderr
    assert not list(out.glob("chain_step_*"))
    document = _manifest(out / "manifests" / "chain_annotated.vcf.manifest.json")
    [child] = document["run"]["children"]
    assert child["step"] == "clinvar" and child["command"] == "annotate clinvar"
    assert child["status"] == "ok" and child["run"]
    assert child["run"] != document["run"]["id"]
    # Annotated from the calls: still the reads' calls.
    annotated = _output(document, "annotated_vcf")["artifact"]
    assert [Path(r["path"]).name for r in annotated["called_from"]] == ["s.bam"]


@needs_htslib
def test_1379_resumed_chain_keeps_the_annotators_original_run(tmp_path: Path) -> None:
    sample, calls = prepared_called_snps(tmp_path)
    config = _clinvar_config(tmp_path, sample)
    out = tmp_path / "out"
    argv = [
        "--config", str(config), "annotate", "chain", "--annotations", "clinvar",
        "--input", str(calls / "s_snp.vcf.gz"), "--outdir", str(out),
    ]  # fmt: skip
    manifest = out / "manifests" / "chain_annotated.vcf.manifest.json"
    code, _, stderr = run_cli_in_process([*argv, "--keep-intermediates"])
    assert code == 0, stderr
    [original] = _manifest(manifest)["run"]["children"]

    code, _, stderr = run_cli_in_process(argv)
    assert code == 0, stderr
    [reused] = _manifest(manifest)["run"]["children"]
    assert reused["status"] == "reused"
    assert reused["run"] and reused["run"] == original["run"]
    assert reused["command"] == "annotate clinvar"
    assert not list(out.glob("chain_step_*"))


@needs_htslib
def test_1379_a_cancelled_analysis_lists_its_interrupted_step_as_cancelled(
    tmp_path: Path,
) -> None:
    # #1379: a step interrupted before its command left a result was listed
    # as failed, though the run itself was cancelled.
    from wgsextract_cli import api
    from wgsextract_cli.api.analyze import AnalyzeComprehensiveParams

    sample, calls = prepared_called_snps(tmp_path)
    config = _clinvar_config(tmp_path, sample)
    token = api.CancelToken()

    def cancel_as_a_step_starts(event: Any) -> None:
        if event.stage == "step":
            token.cancel()  # before the step's command starts

    with api.scoped_config(config):
        result = api.analyze.comprehensive(
            AnalyzeComprehensiveParams(
                vcf_inputs=(calls / "s_snp.vcf.gz",), outdir=tmp_path / "a", threads=1
            ),
            progress=cancel_as_a_step_starts,
            cancel=token,
            check=False,
        )
    assert result.status == "cancelled"
    [step] = result.run.children
    assert step.step.startswith("annotate:") and step.status == "cancelled"
    # Its command never started: no run did the step's work, this one included.
    assert (step.run, step.command) == (None, "annotate chain")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_1379_a_pipe_named_like_a_manifest_never_blocks_the_result(
    tmp_path: Path,
) -> None:
    # #1379: the producer lookup opened every *.manifest.json beside an input.
    from wgsextract_cli.core.results import CommandResult

    vcf = tmp_path / "calls.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    (tmp_path / "manifests").mkdir()
    os.mkfifo(tmp_path / "manifests" / "calls.vcf.manifest.json")
    os.mkfifo(tmp_path / "manifests" / "other.manifest.json")
    os.mkfifo(tmp_path / "legacy.manifest.json")  # beside it, as earlier releases wrote
    result = CommandResult(command="vcf filter")
    result.add_input(vcf, "vcf_input")
    finalize = threading.Thread(
        target=result.finalize, kwargs={"probe_tools": False}, daemon=True
    )
    finalize.start()
    finalize.join(30)
    assert not finalize.is_alive()
    assert json.loads(result.to_json())["inputs"][0]["artifact"]["origin"] == "external"


@needs_htslib
def test_1379_reads_vouch_only_for_vcfs_named_by_their_sample(tmp_path: Path) -> None:
    # Review of #1427: `call phase` writes the reads' phasing into another
    # VCF's sample; that sample name isn't the reads' to vouch for.
    from wgsextract_cli.core.results import CommandResult

    sample, calls = prepared_called_snps(tmp_path)
    (calls / "manifests" / "s_snp.vcf.manifest.json").unlink()  # an external VCF
    vcf = calls / "s_snp.vcf.gz"
    names = tmp_path / "names.txt"
    names.write_text("lab-id-7\n", encoding="utf-8")
    lab = tmp_path / "lab.vcf.gz"
    run_command(["bcftools", "reheader", "-s", str(names), "-o", str(lab), str(vcf)])
    run_command(["tabix", "-p", "vcf", str(lab)])
    phased = tmp_path / "phased.vcf.gz"
    run_command(["bcftools", "view", "-Oz", "-o", str(phased), str(lab)])
    named = tmp_path / "named.vcf.gz"
    run_command(["bcftools", "view", "-Oz", "-o", str(named), str(vcf)])
    result = CommandResult(command="call phase")
    result.add_input(sample.bam, "input")
    result.add_input(lab, "vcf_input")
    result.add_output(phased, "phased_vcf")
    result.add_output(named, "named_vcf")
    result.finalize(probe_tools=False)
    document = json.loads(result.to_json())
    assert _output(document, "phased_vcf")["artifact"]["called_from"] == []
    called = _output(document, "named_vcf")["artifact"]["called_from"]
    assert [Path(r["path"]).name for r in called] == ["s.bam"]


@needs_htslib
def test_1379_a_malformed_manifest_beside_calls_only_loses_their_producer(
    tmp_path: Path, _other_bam_template: Path
) -> None:
    # Review of #1427: a manifest whose outputs isn't a list crashed the
    # producer lookup, and with it analyze's sample check.
    _sample, calls = prepared_called_snps(tmp_path)
    (calls / "manifests" / "s_snp.vcf.manifest.json").write_text(
        json.dumps({"schema": "wgsextract.result/1", "outputs": 1}), encoding="utf-8"
    )
    other = _copy_other_bam(_other_bam_template, tmp_path / "other.bam")
    code, stdout, _ = run_cli_in_process([
        "--json", "analyze", "comprehensive", "--dry-run", "--input", other,
        "--vcf-inputs", str(calls / "s_snp.vcf.gz"), "--outdir", str(tmp_path / "a"),
    ])  # fmt: skip
    assert code == 0, stdout
    document = json.loads(stdout)
    assert "sample_mismatch" in {w["code"] for w in document["warnings"]}
    assert document["inputs"][1]["artifact"]["origin"] == "external"


@needs_htslib
def test_1379_an_external_vcf_annotated_from_recorded_calls_stays_external(
    tmp_path: Path,
) -> None:
    # Review of #1427: annotating copies IDs, not genotypes, from --ann-vcf;
    # the output's sample is still the external input's.
    _sample, calls = prepared_called_snps(tmp_path)
    external = tmp_path / "external"
    external.mkdir()
    for name in ("s_snp.vcf.gz", "s_snp.vcf.gz.tbi"):
        (external / name).write_bytes((calls / name).read_bytes())
    out = tmp_path / "out"
    code, _, stderr = run_cli_in_process([
        "annotate", "custom", "--vcf-input", str(external / "s_snp.vcf.gz"),
        "--ann-vcf", str(calls / "s_snp.vcf.gz"), "--cols", "ID", "--outdir", str(out),
    ])  # fmt: skip
    assert code == 0, stderr
    manifest = next(out.glob("manifests/*.manifest.json"))
    annotated = _output(_manifest(manifest), "annotated")["artifact"]
    assert annotated["samples"] == ["S"] and annotated["called_from"] == []


@needs_htslib
@pytest.mark.parametrize(
    ("field", "value", "origin"),
    [
        (
            "producer",
            {"run": 123, "root": None, "command": "x", "step": None},
            "external",
        ),
        ("producer", None, "external"),  # its history explicitly unknown
        ("called_from", [{"path": None, "role": []}], "recorded"),
    ],
)
def test_1379_a_neighbouring_manifest_is_trusted_only_when_well_formed(
    tmp_path: Path,
    field: str,
    value: Any,
    origin: str,
    _other_bam_template: Path,
) -> None:
    # Review of #1427: malformed producers and ancestry were copied into the
    # next result (breaking its schema) or turned a warning into a refusal,
    # and a producer recorded as unknown credited the manifest's own run.
    _sample, calls = prepared_called_snps(tmp_path)
    path = calls / "manifests" / "s_snp.vcf.manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    _output(document, "snps")["artifact"][field] = value
    path.write_text(json.dumps(document), encoding="utf-8")
    other = _copy_other_bam(_other_bam_template, tmp_path / "other.bam")
    code, stdout, _ = run_cli_in_process([
        "--json", "analyze", "comprehensive", "--dry-run", "--input", other,
        "--vcf-inputs", str(calls / "s_snp.vcf.gz"), "--outdir", str(tmp_path / "a"),
    ])  # fmt: skip
    assert code == 0, stdout
    result = json.loads(stdout)
    _VALIDATOR.validate(result)
    assert "sample_mismatch" in {w["code"] for w in result["warnings"]}
    vcf = next(r for r in result["inputs"] if r["role"] == "vcf_input")["artifact"]
    assert vcf["origin"] == origin and vcf["called_from"] == []


@needs_htslib
def test_1379_a_workflows_filtered_calls_keep_their_steps_reads(
    tmp_path: Path,
) -> None:
    # Review of #1427: analyze's significant variants are filtered from the
    # VCF its calling step wrote (this run's, retained); they keep its reads.
    from wgsextract_cli.core.artifacts import artifact_from_dict
    from wgsextract_cli.core.results import CommandResult

    result = CommandResult(command="analyze comprehensive")
    sample = snp_bam_sample(tmp_path / "in")
    calls = tmp_path / "calls"
    lineage = ["--parent-run", result.run.id, "--root-run", result.run.id]
    assert _call_snps(sample, calls, *lineage, "--run-step", "call")[0] == 0
    step = _output(_manifest(calls / "manifests" / "s_snp.vcf.manifest.json"), "snps")
    vcf = calls / "s_snp.vcf.gz"
    significant = tmp_path / "significant.vcf.gz"
    run_command(["bcftools", "view", "-Oz", "-o", str(significant), str(vcf)])
    # As analyze carries a step's output (record_step_result).
    result.add_output(vcf, "snps", artifact=artifact_from_dict(step["artifact"]))
    result.add_output(significant, "significant_variants", sources=[vcf])
    result.finalize(probe_tools=False)
    document = json.loads(result.to_json())
    assert _output(document, "snps")["artifact"]["origin"] == "this_run"
    called = _output(document, "significant_variants")["artifact"]["called_from"]
    assert [Path(r["path"]).name for r in called] == ["s.bam"]


@needs_htslib
def test_1379_calls_from_reads_without_a_sample_name_vouch_for_nothing(
    tmp_path: Path,
) -> None:
    # Review of #1427: bcftools names an SM-less BAM's sample after the file,
    # which says nothing about whose reads they are.
    from wgsextract_cli.core.results import CommandResult

    _sample, calls = prepared_called_snps(tmp_path)
    lines = ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:3000"]
    bam = sam_to_bam(lines, tmp_path / "nosm.bam")
    result = CommandResult(command="call small")
    result.add_input(bam, "input")
    result.add_output(calls / "s_snp.vcf.gz", "snps")
    result.finalize(probe_tools=False)
    document = json.loads(result.to_json())
    assert _output(document, "snps")["artifact"]["called_from"] == []
