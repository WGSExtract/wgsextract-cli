"""microarray reuses an output only when the inputs that made it are unchanged.

Each output (the combined kit, each vendor kit) has a ``.inputs.json`` sidecar
recording the run's inputs. A rerun with the same inputs reuses it; a changed
reference or option, a newly requested format, or a missing or corrupt sidecar
regenerates exactly what is affected.
"""

import csv
import gzip
import json
import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fakes.in_process_cli import run_cli_in_process
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.microarray_helpers import install_all_sites, kit_text
from tests.prepared_data import cacheable_tool
from tests.test_microarray_library import MARKERS, _library, _sample_bam
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import install_cached_build_parser
from wgsextract_cli.api.microarray import MicroarrayMakeParams
from wgsextract_cli.commands.microarray import reuse
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.results import CommandResult, collecting

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]

V3 = "sample_23andMe_V3.zip"
V5 = "sample_23andMe_V4.zip"
KIT = "sample_CombinedKit.txt"
CALLS = "sample_combined.vcf.gz"


def _resolve_cacheable_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_resolved_tool(
    exe: str, expected: Path | None, env: Mapping[str, str] | None = None
) -> bool:
    if expected is None:
        return False
    path_env = env.get("PATH") if isinstance(env, Mapping) else None
    candidate = (
        shutil.which(exe, path=path_env)
        if os.sep not in exe and "/" not in exe
        else exe
    )
    if not candidate:
        return False
    try:
        return Path(candidate).resolve() == expected
    except OSError:
        return False


def _install_safe_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if not isinstance(proc, _CompletedProcess)
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)


def _run_samtools_pysam_query(
    cmd: list[str],
    samtools_path: Path | None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    """In-process libhts (pysam) handler for read-only samtools BAM header
    and idxstats queries issued repeatedly during microarray runs."""
    if _pysam is None or len(cmd) < 3:
        return None
    if not _matches_resolved_tool(cmd[0], samtools_path, env):
        return None
    args = cmd[1:]

    # samtools view -H [--no-PG] [-T <ref>] <bam_path>
    if len(args) >= 3 and args[0] == "view" and args[1] == "-H":
        idx = 2
        if idx < len(args) and args[idx] == "--no-PG":
            idx += 1
        if idx + 1 < len(args) and args[idx] == "-T":
            idx += 2
        if idx == len(args) - 1:
            target = args[idx]
            if not target.lower().endswith(".bam") or not Path(target).is_file():
                return None
            with _PYSAM_LOCK:
                prev = _pysam.set_verbosity(0)
                try:
                    with _pysam.AlignmentFile(target, "rb") as af:
                        return (0, str(af.header), "")
                except (OSError, ValueError):
                    return None
                finally:
                    _pysam.set_verbosity(prev)

    # samtools idxstats <bam_path>
    if len(args) == 2 and args[0] == "idxstats":
        target = args[1]
        if (
            not target.lower().endswith(".bam")
            or not Path(target).is_file()
            or not Path(f"{target}.bai").is_file()
        ):
            return None
        with _PYSAM_LOCK:
            prev = _pysam.set_verbosity(0)
            try:
                with _pysam.AlignmentFile(target, "rb") as af:
                    stats = af.get_index_statistics()
                    lines = [
                        f"{s.contig}\t{af.get_reference_length(s.contig)}\t{s.mapped}\t{s.unmapped}\n"
                        for s in stats
                    ]
                    lines.append(f"*\t0\t0\t{af.nocoordinate}\n")
                    return (0, "".join(lines), "")
            except (OSError, ValueError):
                return None
            finally:
                _pysam.set_verbosity(prev)

    return None


def _install_fast_microarray_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    if _pysam is None:
        return
    # Pre-resolve before installing any ProcessRegistry.spawn hook so tool
    # discovery never re-enters _pixi_environments' lock during spawn.
    bcftools_path = _resolve_cacheable_tool("bcftools")
    tabix_path = _resolve_cacheable_tool("tabix")
    samtools_path = _resolve_cacheable_tool("samtools")
    if bcftools_path is None and tabix_path is None and samtools_path is None:
        return
    _install_safe_terminate(monkeypatch)
    real_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        env = kwargs.get("env")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            len(cmd_list) >= 2
            and cmd_list[1:] != ["--version"]
            and same_cwd
            and compatible_stdin
        ):
            if _matches_resolved_tool(cmd_list[0], samtools_path, env):
                result = _run_samtools_pysam_query(cmd_list, samtools_path, env)
                if result is not None:
                    code, stdout_text, stderr_text = result
                    text = bool(kwargs.get("text") or kwargs.get("encoding"))
                    stdout_target = kwargs.get("stdout")
                    stderr_target = kwargs.get("stderr")
                    if stderr_target == subprocess.STDOUT:
                        stdout_text += stderr_text
                        stderr_text = ""
                        stderr_target = None
                    out_stream, out_data = _deliver_stream(
                        stdout_target,
                        stdout_text,
                        text=text,
                        fallback_stream=None,
                    )
                    err_stream, err_data = _deliver_stream(
                        stderr_target,
                        stderr_text,
                        text=text,
                        fallback_stream=None,
                    )
                    return _CompletedProcess(
                        cmd_list,
                        code,
                        out_stream,
                        err_stream,
                        stdout_data=out_data,
                        stderr_data=err_data,
                    )
                return real_spawn(self, name, cmd, factory=factory, **kwargs)
            if _matches_resolved_tool(
                cmd_list[0], bcftools_path, env
            ) or _matches_resolved_tool(cmd_list[0], tabix_path, env):
                return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return real_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(autouse=True)
def _fast_microarray_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)
    _install_fast_microarray_runtime(monkeypatch)


def _run_in_process_cli(args: list[str]) -> None:
    """Invoke the CLI entrypoint in-process and require exit code 0."""
    code, stdout, stderr = run_cli_in_process(args)
    assert code == 0, f"CLI exited with {code}:\n{stdout}{stderr}"


def _rebase_sidecar(
    data: Any, src_root: Path, dst_root: Path, *, refresh_stat: bool = True
) -> Any:
    """Rebase absolute paths and file stat stamps inside a copied .inputs.json."""
    src_str = str(src_root.resolve())
    dst_str = str(dst_root.resolve())
    if isinstance(data, list):
        return [
            _rebase_sidecar(item, src_root, dst_root, refresh_stat=refresh_stat)
            for item in data
        ]
    if isinstance(data, dict):
        rebased = {
            key: _rebase_sidecar(val, src_root, dst_root, refresh_stat=refresh_stat)
            for key, val in data.items()
        }
        raw_path = rebased.get("path")
        if isinstance(raw_path, str):
            path_obj = Path(raw_path)
            if path_obj.is_relative_to(src_root.resolve()):
                new_path = dst_root.resolve() / path_obj.relative_to(src_root.resolve())
                rebased["path"] = str(new_path)
            elif raw_path.startswith(src_str):
                rebased["path"] = dst_str + raw_path[len(src_str) :]
            if refresh_stat and "mtime_ns" in rebased and "size" in rebased:
                stat = Path(rebased["path"]).stat()
                rebased["mtime_ns"] = stat.st_mtime_ns
                rebased["size"] = stat.st_size
        return rebased
    return data


@pytest.fixture(scope="module")
def _base_reuse_workspace(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """Build the small library, target, BAM and baseline output once per pytest session."""
    root = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        root = root.parent
    base = root / "microarray_reuse_base"
    marker = base / ".complete"
    seq_file = base / ".seq.txt"
    if marker.is_file() and seq_file.is_file():
        return base, seq_file.read_text(encoding="utf-8")

    root.mkdir(parents=True, exist_ok=True)
    with build_lock(str(base) + ".lock"):
        if marker.is_file() and seq_file.is_file():
            return base, seq_file.read_text(encoding="utf-8")
        staging = root / ".microarray_reuse_base.staging"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.rmtree(base, ignore_errors=True)
        staging.mkdir(parents=True)
        try:
            with pytest.MonkeyPatch.context() as mp:
                install_tool_version_cache(mp)
                _install_fast_microarray_runtime(mp)
                library = staging / "reference"
                fasta, seq = _library(library)
                templates = library / "microarray" / "raw_file_templates"
                for part in ("head", "body"):
                    (templates / part / "23andMe_V4.txt").write_bytes(
                        (templates / part / "23andMe_V3.txt").read_bytes()
                    )
                # Issue 926: the library's genome-wide target, built from its own template.
                # Left to the first run, it took the CLI's packaged chip templates too: 1.6M
                # markers, then a copy for the 5 kb genome's contigs, ~15 MB through bgzip
                # per run; on CI macOS one of those writes failed.
                target = install_all_sites(str(library), "hg19", [str(library)])
                bam = _sample_bam(staging, seq)
                config = staging / "config.toml"
                config.write_text(
                    "threads = 1\n"
                    f'reference_library = "{library.as_posix()}"\n'
                    + state_directory_setting(staging),
                    encoding="utf-8",
                )
                outdir = staging / "out"
                _run_in_process_cli(
                    [
                        "--config",
                        str(config),
                        "microarray",
                        "make",
                        "--formats",
                        "23andme_v3",
                        "--input",
                        bam,
                        "--ref",
                        str(fasta),
                        "--ref-vcf-tab",
                        target,
                        "--outdir",
                        str(outdir),
                    ]
                )
            for sidecar in outdir.glob("*.inputs.json"):
                payload = json.loads(sidecar.read_text(encoding="utf-8"))
                sidecar.write_text(
                    json.dumps(
                        _rebase_sidecar(payload, staging, base, refresh_stat=False)
                    ),
                    encoding="utf-8",
                )
            (staging / ".seq.txt").write_text(seq, encoding="utf-8")
            (staging / ".complete").write_text("ok\n", encoding="utf-8")
            os.replace(staging, base)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    return base, seq_file.read_text(encoding="utf-8")


@pytest.fixture
def run(
    tmp_path: Path,
    _base_reuse_workspace: tuple[Path, str],
) -> Any:
    """``run(*args)`` runs microarray on a small library's sample BAM and
    returns the output directory."""
    base, _ = _base_reuse_workspace
    library = tmp_path / "reference"
    shutil.copytree(base / "reference", library)
    fasta = library / "genomes" / "hg19.fa"
    target = str(library / "microarray" / "all_sites" / "All_SNPs_GRCh37_chr.tab.gz")
    bam_path = tmp_path / "sample.bam"
    shutil.copy2(base / "sample.bam", bam_path)
    shutil.copy2(base / "sample.bam.bai", tmp_path / "sample.bam.bai")
    bam = str(bam_path)
    config = tmp_path / "config.toml"
    config.write_text(
        "threads = 1\n"
        f'reference_library = "{library.as_posix()}"\n'
        + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    outdir = tmp_path / "out"

    def library_cli(*args: str) -> None:
        _run_in_process_cli(["--config", str(config), "library", *args])

    def seed() -> Path:
        shutil.copytree(base / "out", outdir)
        for sidecar in outdir.glob("*.inputs.json"):
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            sidecar.write_text(
                json.dumps(_rebase_sidecar(payload, base, tmp_path)),
                encoding="utf-8",
            )
        return outdir

    def microarray(*args: str, formats: str = "23andme_v3") -> Path:
        _run_in_process_cli(
            [
                "--config",
                str(config),
                "microarray",
                "make",
                "--formats",
                formats,
                "--input",
                bam,
                "--ref",
                str(fasta),
                "--ref-vcf-tab",
                target,
                "--outdir",
                str(outdir),
                *args,
            ]
        )
        return outdir

    microarray.fasta = fasta  # type: ignore[attr-defined]
    microarray.library = library  # type: ignore[attr-defined]
    microarray.bam = bam  # type: ignore[attr-defined]
    microarray.config = config  # type: ignore[attr-defined]
    microarray.library_cli = library_cli  # type: ignore[attr-defined]
    microarray.seed = seed  # type: ignore[attr-defined]
    return microarray


def _stamps(outdir: Path, *names: str) -> dict[str, int]:
    return {name: (outdir / name).stat().st_mtime_ns for name in names}


def _reused(outdir: Path) -> dict[str, bool]:
    """Each output file in the result manifest, and whether it was reused."""
    manifest = json.loads(
        (outdir / "manifests" / "sample_microarray.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    return {
        Path(o["path"]).name: bool(o["metrics"].get("reused"))
        for o in manifest["outputs"]
    }


def _genotypes(path: Path) -> dict[str, str]:
    return {
        line.split("\t")[0]: line.split("\t")[3].strip()
        for line in kit_text(path).splitlines()
        if not line.startswith("#")
    }


def test_unchanged_inputs_reuse_every_output(run: Any) -> None:
    outdir = run()
    assert (outdir / f"{V3}.inputs.json").is_file()
    assert (outdir / f"{KIT}.inputs.json").is_file()
    before = _stamps(outdir, V3, KIT, CALLS)

    run()

    assert _stamps(outdir, V3, KIT, CALLS) == before
    reused = _reused(outdir)
    assert reused[V3] and reused[KIT]
    assert _genotypes(outdir / V3) == {rsid: gt for rsid, _, gt in MARKERS}


def test_a_changed_option_regenerates(run: Any) -> None:
    outdir = run.seed()

    run("--min-dp", "1000")

    # Every marker has 40 reads, so a minimum depth of 1000 no-calls them all.
    assert set(_genotypes(outdir / V3).values()) == {"--"}
    assert not _reused(outdir)[V3]
    sidecar = json.loads((outdir / f"{V3}.inputs.json").read_text(encoding="utf-8"))
    assert sidecar["inputs"]["quality"]["min_dp"] == 1000


@pytest.mark.parametrize("part", ["head", "body"])
def test_issue_1043_changed_template_regenerates_affected_outputs(
    run: Any, part: str
) -> None:
    outdir = run.seed()
    before = _stamps(outdir, KIT, CALLS)
    template = (
        run.library / "microarray" / "raw_file_templates" / part / "23andMe_V3.txt"
    )
    if part == "head":
        template.write_text("# revised vendor header\n", encoding="utf-8")
    else:
        template.write_text(
            template.read_text(encoding="utf-8").replace(
                "rs101\t1\t1000", "rs101\t1\t2000"
            ),
            encoding="utf-8",
        )
    run()
    assert not _reused(outdir)[V3]
    if part == "head":
        assert kit_text(outdir / V3).startswith("# revised vendor header\n")
        assert _stamps(outdir, KIT, CALLS) == before
    else:
        assert _genotypes(outdir / V3)["rs101"] == "CC"
        assert _stamps(outdir, KIT, CALLS) == before


def test_issue_1043_changed_declared_sex_invalidates_reuse(run: Any) -> None:
    outdir = run.seed()
    run.library_cli("facts", "set", "--input", run.bam, "--sex", "Male")
    run()
    assert not _reused(outdir)[KIT]
    assert not _reused(outdir)[V3]


def test_issue_1043_external_effective_sex_invalidates_saved_outputs(
    run: Any, tmp_path: Path
) -> None:
    output = tmp_path / "combined.txt"
    output.write_text("rs1\tX\t100\tAA\n", encoding="utf-8")
    unit = reuse.Unit(reuse.COMBINED, tmp_path / "combined.inputs.json")
    params = MicroarrayMakeParams(input=Path(run.bam))
    result = CommandResult("microarray")
    with collecting(result):
        result.add_output(str(output), "combined_kit")
        result.add_metrics(effective_sex="Male")
        inputs = reuse.run_inputs(
            params,
            input_path=run.bam,
            ref_fasta=str(run.fasta),
            build="hg19",
            ref_vcf_tab=None,
            ploidy_file=None,
            liftover_chain=None,
            sample=None,
        )
        reuse.save(unit, inputs, result.outputs)
        assert reuse.check(unit, inputs).fresh
        result.add_metrics(effective_sex="Female")
        changed = reuse.run_inputs(
            params,
            input_path=run.bam,
            ref_fasta=str(run.fasta),
            build="hg19",
            ref_vcf_tab=None,
            ploidy_file=None,
            liftover_chain=None,
            sample=None,
        )
        assert not reuse.check(unit, changed).fresh


def test_issue_1043_config_quality_changes_invalidate_reuse(run: Any) -> None:
    outdir = run.seed()
    with run.config.open("a", encoding="utf-8") as config:
        config.write("microarray_min_dp = 1000\n")
    run()
    assert set(_genotypes(outdir / V3).values()) == {"--"}
    assert not _reused(outdir)[V3]


def test_issue_1043_ploidy_content_change_with_preserved_stat_recomputes(
    run: Any,
) -> None:
    ploidy = run.library / "custom-ploidy.txt"
    ploidy.write_text("* * * F 2\n* * * M 2\n", encoding="utf-8")
    outdir = run("--ploidy-file", str(ploidy))
    assert _genotypes(outdir / V3)["rs101"] == "AC"
    stat = ploidy.stat()
    ploidy.write_text(
        ploidy.read_text(encoding="utf-8").replace("2", "1"), encoding="utf-8"
    )
    os.utime(ploidy, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    run("--ploidy-file", str(ploidy))
    assert not _reused(outdir)[KIT]
    assert _genotypes(outdir / V3)["rs101"] != "AC"


def test_issue_1043_ncbi36_chain_edit_regenerates_explicit_target_vendor(
    run: Any,
) -> None:
    run.seed()
    templates = run.library / "microarray" / "raw_file_templates"
    (templates / "head" / "FTDNA_V1_Affy.csv").write_text(
        "RSID,CHROMOSOME,POSITION,RESULT\n", encoding="utf-8"
    )
    (templates / "body" / "FTDNA_V1_Affy.csv").write_text(
        "rsNCBI,1,1000\n", encoding="utf-8"
    )
    chain = run.library / "NCBI36_to_GRCh37.chain.gz"
    chain.write_bytes(
        gzip.compress(b"chain 1 chr1 5000 + 0 4000 chr1 5000 + 0 4000 1\n4000\n\n")
    )
    outdir = run(formats="ftdna_v1_affy")
    vendor = outdir / "sample_FTDNA_V1_Affy.zip"
    assert list(csv.reader(kit_text(vendor).splitlines()))[-1][-1] == "AC"
    chain.write_bytes(
        gzip.compress(b"chain 1 chr1 5000 + 0 4000 chr1 5000 + 1000 5000 1\n4000\n\n")
    )
    run(formats="ftdna_v1_affy")
    assert not _reused(outdir)[vendor.name]
    assert list(csv.reader(kit_text(vendor).splitlines()))[-1][-1] == "CC"


def test_issue_1042_outputs_from_old_projection_policy_are_regenerated(
    run: Any,
) -> None:
    outdir = run.seed()
    for name in (KIT, V3):
        sidecar = outdir / f"{name}.inputs.json"
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        saved["schema"] = "wgsextract.microarray-inputs/1"
        sidecar.write_text(json.dumps(saved), encoding="utf-8")
    run()
    assert not _reused(outdir)[KIT]
    assert not _reused(outdir)[V3]


def test_a_changed_reference_regenerates(run: Any) -> None:
    outdir = run.seed()
    before = _stamps(outdir, V3, KIT)
    stat = run.fasta.stat()
    os.utime(run.fasta, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))

    run()

    after = _stamps(outdir, V3, KIT)
    assert all(after[name] != before[name] for name in before)
    reused = _reused(outdir)
    assert not reused[V3] and not reused[KIT]


def test_a_new_format_generates_only_that_format(run: Any) -> None:
    outdir = run.seed()
    before = _stamps(outdir, V3, KIT, CALLS)

    run(formats="23andme_v3,23andme_v4")

    # Converted from the kept combined kit: no genotypes were called again.
    assert _stamps(outdir, V3, KIT, CALLS) == before
    assert _genotypes(outdir / V5) == {rsid: gt for rsid, _, gt in MARKERS}
    # This fixture installs the same markers for both vendor formats.
    assert _genotypes(outdir / V5) == _genotypes(outdir / V3)
    reused = _reused(outdir)
    assert reused[V3] and reused[KIT] and not reused[V5]
    assert (outdir / f"{V5}.inputs.json").is_file()

    run(formats="23andme_v3,23andme_v4")
    assert _reused(outdir)[V5]


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_a_missing_or_corrupt_sidecar_regenerates(run: Any, damage: str) -> None:
    outdir = run.seed()
    before = _stamps(outdir, V3, KIT)
    sidecar = outdir / f"{V3}.inputs.json"
    if damage == "missing":
        sidecar.unlink()
    else:
        sidecar.write_text("{not json", encoding="utf-8")

    run()

    after = _stamps(outdir, V3, KIT)
    assert after[V3] != before[V3]
    assert after[KIT] == before[KIT]  # its own sidecar is intact
    assert not _reused(outdir)[V3]
    assert (
        json.loads(sidecar.read_text(encoding="utf-8"))["inputs"]["unit"]
        == "23andMe_V3"
    )


def test_issue_853_reused_hg38_outputs_keep_the_liftover_counts(
    tmp_path: Path,
    _base_reuse_workspace: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 853: a rerun that reuses hg38 vendor kits still reports how the
    liftover placed the sites, including the ambiguous one it left out."""
    base, seq = _base_reuse_workspace
    library = tmp_path / "reference"
    shutil.copytree(base / "reference", library)
    identity = "chain 1 chr1 5000 + 0 5000 chr1 5000 + 0 5000 1\n5000\n\n"
    (library / "GRCh37_to_GRCh38.chain.gz").write_bytes(
        gzip.compress(identity.encode())
    )
    # rs103 (chr1:3000) gets a second hg19 placement.
    (library / "microarray" / "GRCh38_to_GRCh37.chain.gz").write_bytes(
        gzip.compress(
            (
                identity
                + "chain 1 chr1 5000 + 2990 3010 chr1 5000 + 4000 4020 2\n20\n\n"
            ).encode()
        )
    )
    fasta = write_fasta(
        library / "genomes" / "hs38.fa", {"chr1": seq}, assembly="GRCh38"
    )
    target = install_all_sites(
        library, "hg38", lift_to_hg38=str(library / "GRCh37_to_GRCh38.chain.gz")
    )
    bam_path = tmp_path / "sample.bam"
    shutil.copy2(base / "sample.bam", bam_path)
    shutil.copy2(base / "sample.bam.bai", tmp_path / "sample.bam.bai")
    bam = str(bam_path)
    config = tmp_path / "config.toml"
    config.write_text(
        "threads = 1\n"
        f'reference_library = "{library.as_posix()}"\n'
        + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    manifests = []
    for _ in range(2):
        _run_in_process_cli(
            [
                "--config",
                str(config),
                "microarray",
                "make",
                "--formats",
                "23andme_v3",
                "--input",
                bam,
                "--ref",
                str(fasta),
                "--outdir",
                str(outdir),
                "--ref-vcf-tab",
                target,
            ]
        )
        manifests.append(
            json.loads(
                (outdir / "manifests" / "sample_microarray.manifest.json").read_text(
                    encoding="utf-8"
                )
            )
        )

    assert _genotypes(outdir / V3) == {"rs101": "AC", "rs102": "CC", "rs103": "--"}
    assert _reused(outdir)[V3]
    for manifest in manifests:
        metrics = manifest["metrics"]
        assert (metrics["liftover_lifted"], metrics["liftover_ambiguous"]) == (2, 1)
        assert [
            w["details"]
            for w in manifest["warnings"]
            if w["code"] == "liftover_ambiguous"
        ] == [{"ambiguous": 1, "collision": 0}]


@pytest.mark.parametrize("damage", [{"role": None}, {"metrics": 5}])
def test_m28_invalid_output_record_regenerates(tmp_path, damage):
    from wgsextract_cli.commands.microarray import reuse
    from wgsextract_cli.core.results import FileRecord

    output = tmp_path / "kit.txt"
    output.write_text("rs1\t1\t1\tAA\n")
    unit = reuse.Unit("kit", tmp_path / "kit.inputs.json")
    reuse.save(unit, {}, [FileRecord(path=str(output), kind="tsv", role="microarray")])
    saved = json.loads(unit.sidecar.read_text())
    saved["outputs"][0].update(damage)
    unit.sidecar.write_text(json.dumps(saved))
    assert not reuse.check(unit, {}).fresh


def test_m28_sidecar_staging_is_unique(tmp_path, monkeypatch):
    from wgsextract_cli.commands.microarray import reuse
    from wgsextract_cli.core.results import FileRecord

    output = tmp_path / "kit.txt"
    output.write_text("rs1\t1\t1\tAA\n")
    unit = reuse.Unit("kit", tmp_path / "kit.inputs.json")
    record = FileRecord(path=str(output), kind="tsv", role="microarray")
    replace = os.replace
    staged = []

    def interleave(path, target):
        staged.append(path)
        if len(staged) == 1:
            reuse.save(unit, {"second": True}, [record])
        return replace(path, target)

    monkeypatch.setattr(os, "replace", interleave)
    reuse.save(unit, {}, [record])
    assert len(set(staged)) == 2
    assert reuse.check(unit, {}).fresh


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode and umask semantics")
@pytest.mark.parametrize("existing", [False, True])
def test_m28_sidecar_preserves_shared_permissions(tmp_path, existing):
    from wgsextract_cli.commands.microarray import reuse
    from wgsextract_cli.core.results import FileRecord

    output = tmp_path / "kit.txt"
    output.write_text("rs1\t1\t1\tAA\n")
    unit = reuse.Unit("kit", tmp_path / "kit.inputs.json")
    if existing:
        unit.sidecar.write_text("{}")
        unit.sidecar.chmod(0o640)
    expected_mode = 0o640 if existing else output.stat().st_mode & 0o777
    reuse.save(unit, {}, [FileRecord(path=str(output), kind="tsv", role="microarray")])
    assert unit.sidecar.stat().st_mode & 0o777 == expected_mode
    assert reuse.check(unit, {}).fresh
