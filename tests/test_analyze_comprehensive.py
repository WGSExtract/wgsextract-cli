import functools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import (
    needs_htslib,
    reference_for_vcf,
    sam_to_bam,
    write_fasta,
)
from tests.lineage_test_helpers import snp_bam_sample
from tests.prepared_data import cacheable_tool
from tests.smoke_utils import (
    REPO_ROOT,
    ensure_fake_data,
    yleaf_tables_cached,
)
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_index_text,
    read_vcf_calls,
    read_vcf_ids,
    run_cli_in_process,
)
from tests.vcf_pipeline_helpers import (
    in_process_cli_children as in_process_cli_children,
)
from wgsextract_cli.api._specs.analyze import AnalyzeComprehensiveParams
from wgsextract_cli.api.analyze import comprehensive
from wgsextract_cli.cli import parser as cli_parser
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.config import scoped_config, settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.pixi_lock import file_stamp
from wgsextract_cli.core.utils import run_command

pytestmark = [
    pytest.mark.shared_fake_data,
    pytest.mark.usefixtures("reuse_tool_versions", "in_process_cli_children"),
]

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


@pytest.fixture(scope="module")
def _analyze_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("analyze-xdg-cache")


@pytest.fixture(autouse=True)
def _share_analyze_xdg_cache(
    monkeypatch: pytest.MonkeyPatch, _analyze_xdg_cache: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_analyze_xdg_cache))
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


def _write_vcf(
    path: Path,
    rows: list[tuple[int, str, str, str]],
    info_ids: list[str] | None = None,
    *,
    header: str = "",
) -> str:
    info_defs = "".join(
        f'##INFO=<ID={tag},Number=.,Type=String,Description="d">\n'
        for tag in (info_ids or [])
    )
    text = (
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=10000>\n"
        + info_defs
        + (header + "\n" if header else "")
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        + "".join(
            f"chr1\t{pos}\t{vid}\tA\tG\t{qual}\tPASS\t{info}\n"
            for pos, vid, qual, info in rows
        )
    )
    return fast_bgzip_index_text(path, text)


@needs_htslib
def test_1900_comprehensive_refuses_another_persons_vcf_column_for_cram(tmp_path):
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "A" * 50})
    bam = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:50",
            "@RG\tID:run\tSM:CHILD",
            "read\t0\tchr1\t1\t60\t5M\t*\t0\t0\tAAAAA\tIIIII\tRG:Z:run",
        ],
        tmp_path / "reads.bam",
    )  # fmt: skip
    cram = tmp_path / "reads.cram"
    run_command(["samtools", "view", "-C", "-T", ref, "-o", cram, bam])
    vcf = tmp_path / "family.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=50>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tCHILD\tMOTHER\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\t.\tGT\t0/0\t1/1\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    code, _, stderr = run_cli_in_process([
        "analyze", "comprehensive", "--input", str(cram), "--ref", str(ref),
        "--vcf-inputs", str(vcf), "--sample", "MOTHER", "--outdir", str(out),
    ])  # fmt: skip
    assert code != 0
    assert "MOTHER" in stderr and "CHILD" in stderr
    assert not (out / "analyze.steps.json").exists()


@needs_htslib
def test_1223_same_named_vcfs_keep_their_own_results_on_resume(tmp_path: Path) -> None:
    out = tmp_path / "out"
    source_ids = {}
    for folder, name, positions in (
        (tmp_path / "caller-a", "calls.vcf.gz", [100]),
        (tmp_path / "caller-b", "calls.vcf.gz", [200, 300]),
        (out / "work_snp-indel_calls-3", "calls-1.vcf.gz", [400]),
        (out, "significant_snp-indel_calls-2.vcf.gz", [500]),
    ):
        folder.mkdir(parents=True, exist_ok=True)
        records = [(pos, f"call{pos}", "50", ".") for pos in positions]
        source_ids[_write_vcf(folder / name, records)] = [r[1] for r in records]

    clinvar = _write_vcf(
        tmp_path / "clinvar.vcf.gz",
        [
            (pos, f"cv{pos}", ".", "CLNSIG=Pathogenic")
            for pos in (100, 200, 300, 400, 500)
        ],
        ["CLNSIG"],
        header='##INFO=<ID=CLNDN,Number=.,Type=String,Description="d">',
    )
    lib = tmp_path / "lib"
    reference_for_vcf(lib / "genomes" / "hg38.fa.gz", clinvar)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"reference_library = '{lib}'\nclinvar_vcf_path = '{clinvar}'\n"
        + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    linked_output = out / "significant_snp-indel_calls-4.vcf.gz"
    if os.name != "nt":
        linked_output.symlink_to(next(iter(source_ids)))
    results = []
    for vcfs in (list(source_ids), list(reversed(source_ids))):
        code, stdout, stderr = run_cli_in_process([
            "--config", str(cfg), "analyze", "comprehensive", "--outdir", str(out / ".." / "out"),
            "--threads", "1", "--vcf-inputs", *vcfs,
        ])  # fmt: skip
        assert code == 0, stderr
        manifest = json.loads(
            (out / "manifests" / "analyze.manifest.json").read_text(encoding="utf-8")
        )
        significant = [
            record
            for record in manifest["outputs"]
            if record["role"] == "significant_variants"
        ]
        assert len(significant) == len(source_ids)
        paths = {
            record["metrics"]["source_vcf"]: record["path"] for record in significant
        }
        assert {
            source: read_vcf_ids(path) for source, path in paths.items()
        } == source_ids
        assert {source: read_vcf_ids(source) for source in vcfs} == source_ids
        if os.name != "nt":
            assert linked_output.is_symlink()
            assert str(linked_output) not in paths.values()
        independent_source = str(out / "work_snp-indel_calls-3" / "calls-1.vcf.gz")
        assert (
            Path(paths[independent_source]).name
            == "significant_snp-indel_calls-1.vcf.gz"
        )
        for source, path in paths.items():
            basename = Path(source).name
            label = source if basename == "calls.vcf.gz" else basename
            _, marker, summary = stdout.partition(f"[SNP-INDEL] {label}\n")
            assert marker
            section = summary.split("----------------", 1)[0]
            assert f"Significant variants: {len(source_ids[source])}" in section
            assert f"Results file: {path}" in section
        steps = manifest["details"]["steps"]
        assert len({step["step"] for step in steps}) == 2 * len(source_ids)
        results.append((paths, manifest["metrics"]["steps_run"]))
    assert results[0][0] == results[1][0]
    assert [ran for _, ran in results] == [2 * len(source_ids), 0]


@needs_htslib
def test_1223_existing_annotation_folder_cannot_contain_an_input(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    folder = out / "work_snp-indel_calls"
    folder.mkdir(parents=True)
    inside = _write_vcf(folder / "nested.vcf.gz", [(100, "nested", "50", ".")])
    calls = _write_vcf(tmp_path / "calls.vcf.gz", [(200, "calls", "50", ".")])

    code, _, stderr = run_cli_in_process([
        "analyze", "comprehensive", "--outdir", str(out), "--vcf-inputs", calls, inside,
    ])  # fmt: skip
    assert code == 2
    assert str(folder) in stderr and "--outdir" in stderr
    assert read_vcf_ids(inside) == ["nested"]
    assert not (out / "analyze.steps.json").exists()


@pytest.fixture(scope="module")
def _test_1220_template(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    root = tmp_path_factory.mktemp("analyze-1220")
    sample = snp_bam_sample(root, "@RG\tID:rg\tSM:sample_b", snps=(1550,))
    b_call = sample.calls[0]
    sequence = Path(sample.ref).read_text(encoding="utf-8").splitlines()[1]
    a_ref = sequence[999]
    a_alt = "C" if a_ref == "A" else "A"
    a_call = ("chr1", "1000", a_ref, a_alt, "1/1")

    header = "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=3000>\n"
    columns = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO"

    def sample_vcf(name: str, call: tuple[str, ...]) -> Path:
        chrom, pos, ref, alt, gt = call
        text = (
            header
            + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
            + f"{columns}\tFORMAT\t{name}\n"
            + f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t99\tPASS\t.\tGT\t{gt}\n"
        )
        return Path(fast_bgzip_index_text(root / f"{name}.vcf.gz", text))

    configured_vcf = sample_vcf("sample_a", a_call)
    explicit_vcf = sample_vcf("sample_b", b_call)
    clinvar_text = (
        header
        + '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="Significance">\n'
        + columns
        + "\n"
        + "".join(
            f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t.\tPASS\tCLNSIG=Pathogenic\n"
            for chrom, pos, ref, alt, _ in (a_call, b_call)
        )
    )
    clinvar = Path(fast_bgzip_index_text(root / "clinvar.vcf.gz", clinvar_text))
    hg38_ref = write_fasta(
        root / "hg38.fa",
        {"chr1": sequence, "chrM": "A" * 100},
        assembly="GRCh38",
    )
    sam = run_command(
        [get_tool_path("samtools"), "view", "-h", sample.bam],
        capture_output=True,
    ).stdout.splitlines()
    sam.insert(2, "@SQ\tSN:chrM\tLN:100")
    bam = Path(sam_to_bam(sam, root / "sample_b.bam"))
    return {
        "a_call": a_call,
        "b_call": b_call,
        "ref": Path(sample.ref),
        "hg38_ref": hg38_ref,
        "bam": bam,
        "configured_vcf": configured_vcf,
        "explicit_vcf": explicit_vcf,
        "clinvar": clinvar,
    }


def _copy_with_sidecars(source: Path, dest_dir: Path, suffixes: tuple[str, ...]) -> str:
    dest = dest_dir / source.name
    shutil.copyfile(source, dest)
    for suffix in suffixes:
        src_sidecar = Path(f"{source}{suffix}")
        if src_sidecar.is_file():
            shutil.copyfile(src_sidecar, Path(f"{dest}{suffix}"))
    if source.suffix == ".fa":
        src_dict = source.with_suffix(".dict")
        if src_dict.is_file():
            shutil.copyfile(src_dict, dest.with_suffix(".dict"))
    return str(dest)


@needs_htslib
@pytest.mark.parametrize(
    "selection", ["bam", "configured", "configured-pair", "bam-and-vcf"]
)
def test_1220_comprehensive_keeps_configured_vcf_out_of_explicit_bam_run(
    tmp_path: Path, selection: str, _test_1220_template: dict[str, object]
) -> None:
    a_call = _test_1220_template["a_call"]
    b_call = _test_1220_template["b_call"]
    configured_vcf = _copy_with_sidecars(
        Path(str(_test_1220_template["configured_vcf"])), tmp_path, (".tbi",)
    )
    clinvar = _copy_with_sidecars(
        Path(str(_test_1220_template["clinvar"])), tmp_path, (".tbi",)
    )
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"reference_library = {json.dumps(str(tmp_path))}\n"
        + f"clinvar_vcf_path = {json.dumps(clinvar)}\n"
        + f"vcf_input_paths = [{json.dumps(configured_vcf)}]\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    args = []
    expected_inputs = set()
    if selection != "configured":
        # A non-rCRS chrM skips mitochondrial classification.
        reference = _copy_with_sidecars(
            Path(str(_test_1220_template["hg38_ref"])), tmp_path, (".fai",)
        )
        bam = _copy_with_sidecars(
            Path(str(_test_1220_template["bam"])), tmp_path, (".bai",)
        )
        expected_inputs.add(("input", bam))
        with config.open("a", encoding="utf-8") as stream:
            stream.write(f"input_path = {json.dumps(bam)}\n")
        if selection != "configured-pair":
            args += ["--input", bam]
    else:
        reference = _copy_with_sidecars(
            Path(str(_test_1220_template["ref"])), tmp_path, (".fai",)
        )
    if selection == "bam-and-vcf":
        explicit_vcf = _copy_with_sidecars(
            Path(str(_test_1220_template["explicit_vcf"])), tmp_path, (".tbi",)
        )
        args += ["--vcf-inputs", explicit_vcf]
        expected_inputs.add(("vcf_input", explicit_vcf))
    elif selection in {"configured", "configured-pair"}:
        expected_inputs.add(("vcf_input", configured_vcf))

    code, stdout, stderr = run_cli_in_process([
        "--config", str(config), "analyze", "comprehensive", "--ref", reference,
        "--threads", "1", "--outdir", str(outdir), *args,
    ])  # fmt: skip
    assert code == 0, stdout + stderr
    manifest = json.loads(
        (outdir / "manifests" / "analyze.manifest.json").read_text(encoding="utf-8")
    )
    assert {(r["role"], r["path"]) for r in manifest["inputs"]} == expected_inputs
    # #1182: an external VCF naming another sample than the reads is warned
    # about, not refused: its sample column may only be named differently.
    warned = {w["code"] for w in manifest["warnings"]}
    assert ("sample_mismatch" in warned) == (selection == "configured-pair")
    # Review of #1372: the findings are made from the calls alone, so they
    # don't pass for calls made from these reads (see sample_mismatch).
    for record in manifest["outputs"]:
        if record["role"] == "significant_variants":
            sources = {s["path"] for s in record["artifact"]["sources"]}
            assert sources == {record["metrics"]["source_vcf"]}
    findings = [
        call
        for record in manifest["outputs"]
        if record["role"] == "significant_variants"
        for call in read_vcf_calls(record["path"])
    ]
    assert findings == [
        a_call if selection in {"configured", "configured-pair"} else b_call
    ]
    assert (outdir / "sample_b_snp.vcf.gz").exists() == (selection == "bam")


class TestAnalyzeComprehensive(unittest.TestCase):
    def setUp(self):
        self.outdir = str(REPO_ROOT / "out" / "tests" / "analyze_comprehensive")
        if os.path.exists(self.outdir):
            shutil.rmtree(self.outdir)
        os.makedirs(self.outdir, exist_ok=True)

        self.fake_data_dir = str(REPO_ROOT / "out" / "fake_30x")
        self.bam = os.path.join(self.fake_data_dir, "fake.bam")
        self.vcf = os.path.join(self.fake_data_dir, "fake.vcf.gz")

    def test_analyze_comprehensive_bam_only(self):
        """Test analyze comprehensive with only a BAM file."""
        if not yleaf_tables_cached("hg38"):
            self.skipTest("Native Yleaf reference tables are not cached")
        ensure_fake_data(self.fake_data_dir)
        # This will trigger variant calling (snp/indel)

        args = [
            "analyze",
            "comprehensive",
            "--input",
            self.bam,
            "--outdir",
            self.outdir,
            "--debug",
        ]

        # We need a reference for variant calling
        # For smoke tests, we can't easily download a full hg38,
        # but the fake data command might have generated a mini-ref if we were lucky.
        # Actually, fake-data doesn't generate a ref FASTA.

        # If we don't have a ref, it might fail.
        # Let's try with --skip-calling just to check the other parts
        args.append("--skip-calling")

        rc, stdout, stderr = run_cli_in_process(args)

        # Even if it fails due to missing tools in this environment,
        # we want to see it try.
        print(stdout)
        print(stderr)

        # Basic check: did it run 'info' and 'qc'?
        self.assertIn("STAGE: BAM/CRAM Metrics & Lineage", stdout)
        self.assertIn("Starting Comprehensive Analysis", stdout)

    def test_analyze_comprehensive_vcf_inputs(self):
        """Test analyze comprehensive with multiple VCF inputs."""
        vcf1 = self.vcf
        if not (os.path.exists(vcf1) and os.path.exists(vcf1 + ".tbi")):
            input_tmp = tempfile.TemporaryDirectory(prefix="wgse-analyze-vcf-")
            self.addCleanup(input_tmp.cleanup)
            vcf1 = _write_vcf(
                Path(input_tmp.name) / "fake.vcf.gz",
                [(100, "v1", "50", "."), (200, "v2", "50", ".")],
            )
        # Create a second dummy VCF
        vcf2 = os.path.join(self.outdir, "fake2.vcf.gz")
        shutil.copy(vcf1, vcf2)
        if os.path.exists(vcf1 + ".tbi"):
            shutil.copy(vcf1 + ".tbi", vcf2 + ".tbi")

        args = [
            "analyze",
            "comprehensive",
            "--vcf-inputs",
            vcf1,
            vcf2,
            "--outdir",
            self.outdir,
            "--debug",
        ]

        rc, stdout, stderr = run_cli_in_process(args)
        print(stdout)
        print(stderr)

        self.assertEqual(rc, 0, stderr)
        self.assertIn("Processing Input VCFs (2 files)", stdout)
        # The test environment has no annotation databases, so discovery is
        # skipped rather than reporting a misleading "0 significant variants".
        self.assertIn("no annotation data is installed", stdout + stderr)
        self.assertFalse(
            os.path.exists(
                os.path.join(self.outdir, "significant_snp-indel_fake.vcf.gz")
            )
        )


@needs_htslib
def test_config_only_vcf_on_readonly_storage_returns_output_not_writable(
    tmp_path: Path,
) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows chmod does not revoke directory writes")
    lab = tmp_path / "lab"
    lab.mkdir()
    vcf = _write_vcf(lab / "calls.vcf.gz", [(100, "call100", "50", ".")])
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        f"vcf_input_paths = [{json.dumps(vcf)}]\n" + state_directory_setting(tmp_path),
        encoding="utf-8",
    )
    lab.chmod(0o555)
    try:
        with scoped_config(cfg):
            outcome = comprehensive(AnalyzeComprehensiveParams(), check=False)
        assert outcome.status == "failed"
        assert outcome.error is not None
        assert outcome.error.code == "output_not_writable"
        assert "isn't writable" in outcome.error.message
        assert not (lab / "WGSEv6").exists()

        code, _, stderr = run_cli_in_process(
            ["--config", str(cfg), "analyze", "comprehensive"]
        )
        assert code != 0
        assert "isn't writable" in stderr
        assert not (lab / "WGSEv6").exists()
    finally:
        lab.chmod(0o755)


if __name__ == "__main__":
    unittest.main()
