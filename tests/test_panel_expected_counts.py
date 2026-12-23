"""Expected synonymous count matching in research panel calibration."""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.htslib_helpers import bgzip_index, needs_htslib
from tests.prepared_data import cacheable_tool
from tests.process_memory import module_cache
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core import panel as panel_module
from wgsextract_cli.core import process_registry
from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.panel_calibration import Opportunity, matched_null

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

FIXTURES = Path(__file__).parent / "fixtures" / "panel"

_TEST_GENES = (b"MTHFR", b"AGRN", b"SAMD11", b"PLEKHN1")
_ANNOTATIONS_CACHE: dict[str, panel_module.Annotations] = module_cache(__name__)
_ORIG_LOAD_ANNOTATIONS = panel_module.load_annotations.__wrapped__


class _FilteredBytesResource:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read_bytes(self) -> bytes:
        return self._payload


class _FilteredFilesRoot:
    def __init__(self, real_root: Any, target: str, payload: bytes) -> None:
        self._real_root = real_root
        self._target = target
        self._payload = payload

    def joinpath(self, *descendants: str) -> Any:
        if len(descendants) == 1 and descendants[0] == self._target:
            return _FilteredBytesResource(self._payload)
        return self._real_root.joinpath(*descendants)


def _load_panel_expected_annotations(build: str) -> panel_module.Annotations:
    """Invoke the real ``panel.load_annotations`` parser on the shipped gene
    table filtered to contigs, headers, and the genes used by this module."""
    cached = _ANNOTATIONS_CACHE.get(build)
    if cached is not None:
        return cached
    target = f"assets/panel/genes_{build}.tsv.gz"
    real_files = resources.files
    real_root = real_files("wgsextract_cli")
    raw = gzip.decompress(real_root.joinpath(target).read_bytes())
    filtered = b"".join(
        line
        for line in raw.splitlines(keepends=True)
        if line.startswith((b"#", b"chrom\t"))
        or any(gene in line for gene in _TEST_GENES)
    )
    payload = gzip.compress(filtered, compresslevel=1)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            panel_module.resources,
            "files",
            lambda pkg: (
                _FilteredFilesRoot(real_root, target, payload)
                if pkg == "wgsextract_cli"
                else real_files(pkg)
            ),
        )
        result = _ORIG_LOAD_ANNOTATIONS(build)
    _ANNOTATIONS_CACHE[build] = result
    return result


@pytest.fixture(scope="module", autouse=True)
def _fast_panel_annotations() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(panel_module, "load_annotations", _load_panel_expected_annotations)
        yield


_PYSAM_LOCK = threading.Lock()
_PYSAM_SENTINEL = object()
_PYSAM_MOD: Any = _PYSAM_SENTINEL


def _get_pysam() -> Any | None:
    global _PYSAM_MOD
    if _PYSAM_MOD is _PYSAM_SENTINEL:
        try:
            import pysam as mod
        except ImportError:  # pragma: no cover - Windows/minimal fallback
            _PYSAM_MOD = None
        else:
            _PYSAM_MOD = mod
    return _PYSAM_MOD


class _ContextCompletedProcess(_CompletedProcess):
    """Popen-compatible shim supporting ``with popen(...) as proc:``."""

    def __enter__(self) -> _ContextCompletedProcess:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.stdout is not None and hasattr(self.stdout, "close"):
            self.stdout.close()
        if self.stderr is not None and hasattr(self.stderr, "close"):
            self.stderr.close()


def _resolve_pinned_tool(tool: str) -> Path | None:
    configured = get_tool_path(tool)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _matches_tool(exe: str, expected: Path | None, path_env: str) -> bool:
    if expected is None:
        return False
    try:
        candidate = (
            shutil.which(exe, path=path_env)
            if os.sep not in exe and "/" not in exe
            else exe
        )
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


def _same_cwd(cwd: Any) -> bool:
    if cwd is None:
        return True
    if not isinstance(cwd, str) or not cwd:
        return False
    candidate = Path(cwd)
    try:
        if not candidate.is_dir():
            return False
        return candidate.resolve() == Path.cwd().resolve()
    except OSError:
        return False


def _verified_vcf_readable(target: str) -> bool:
    if not target or target.startswith("-") or not Path(target).is_file():
        return False
    try:
        with open(target, "rb") as fh:
            magic = fh.read(4)
    except OSError:
        return False
    if magic[:2] == b"\x1f\x8b":
        return is_bgzf(target)
    if magic[:3] == b"BCF":
        return False
    return magic.startswith(b"#")


def _pysam_errors(pysam: Any) -> tuple[type[BaseException], ...]:
    samtools_err = getattr(pysam, "SamtoolsError", None)
    if isinstance(samtools_err, type) and issubclass(samtools_err, BaseException):
        return (OSError, ValueError, samtools_err)
    return (OSError, ValueError)


def _parse_single_region(region: str) -> tuple[str, int, int] | None:
    if not region or "," in region or ":" not in region:
        return None
    contig, coords = region.split(":", 1)
    if not contig or "-" not in coords:
        return None
    start_s, end_s = coords.split("-", 1)
    if not (
        start_s.isascii()
        and start_s.isdigit()
        and not start_s.startswith("0")
        and end_s.isascii()
        and end_s.isdigit()
        and not end_s.startswith("0")
    ):
        return None
    start, end = int(start_s), int(end_s)
    if start < 1 or end < start:
        return None
    return contig, start, end


def _run_panel_expected_bcftools_op(
    cmd: Sequence[Any],
    *,
    bcftools_expected: Path | None,
    path_env: str,
) -> tuple[int, str, str] | None:
    pysam = _get_pysam()
    if pysam is None or len(cmd) < 3 or not isinstance(cmd[0], str):
        return None
    exe = cmd[0]
    if not _matches_tool(exe, bcftools_expected, path_env):
        return None
    str_args: list[str] = []
    for part in cmd[1:]:
        raw = os.fspath(part) if isinstance(part, os.PathLike) else part
        if not isinstance(raw, str):
            return None
        str_args.append(raw)

    # Always delegate plain `bcftools view -h`, `bcftools index`, and `bcftools annotate`.
    # Handle `bcftools view --no-version <vcf>` (single-sample VCF full dump).
    if len(str_args) == 3 and str_args[0] == "view" and str_args[1] == "--no-version":
        target = str_args[2]
        if not _verified_vcf_readable(target):
            return None
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.VariantFile(target) as vf:
                    if len(vf.header.samples) != 1:
                        return None
                    parts = [str(vf.header)]
                    parts.extend(str(rec) for rec in vf)
                    return (0, "".join(parts), "")
            except _pysam_errors(pysam):
                return None
            finally:
                pysam.set_verbosity(prev)

    # Handle `bcftools view --no-version -H --samples-file <file> --no-update
    # --regions-overlap 1 -r <single_region> <bgzf_vcf>`.
    if (
        len(str_args) == 11
        and str_args[0] == "view"
        and str_args[1] == "--no-version"
        and str_args[2] == "-H"
        and str_args[3] == "--samples-file"
        and str_args[5] == "--no-update"
        and str_args[6] == "--regions-overlap"
        and str_args[7] == "1"
        and str_args[8] == "-r"
    ):
        samples_path, region_spec, target = str_args[4], str_args[9], str_args[10]
        parsed = _parse_single_region(region_spec)
        if (
            parsed is None
            or not _verified_vcf_readable(target)
            or not is_bgzf(target)
            or not (Path(f"{target}.tbi").is_file() or Path(f"{target}.csi").is_file())
        ):
            return None
        if not Path(samples_path).is_file():
            return None
        try:
            selected = [
                line.strip()
                for line in Path(samples_path).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        except OSError:
            return None
        if len(selected) != 1:
            return None
        contig, start, end = parsed
        with _PYSAM_LOCK:
            prev = pysam.set_verbosity(0)
            try:
                with pysam.VariantFile(target) as vf:
                    if (
                        len(vf.header.samples) != 1
                        or vf.header.samples[0] != selected[0]
                    ):
                        return None
                    if contig not in vf.header.contigs:
                        return None
                    lines = [str(rec) for rec in vf.fetch(contig, start - 1, end)]
                    return (0, "".join(lines), "")
            except _pysam_errors(pysam):
                return None
            finally:
                pysam.set_verbosity(prev)

    return None


@pytest.fixture(autouse=True)
def _fast_panel_expected_runtime(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    bcftools_expected = _resolve_pinned_tool("bcftools")
    trusted: list[Any] = []
    if _get_pysam() is not None and bcftools_expected is not None:
        prev_spawn = process_registry.ProcessRegistry.spawn

        def _spawn(
            self: process_registry.ProcessRegistry,
            key: str,
            command: Sequence[Any],
            *,
            new_group: bool = True,
            factory: Any = None,
            **kwargs: Any,
        ) -> Any:
            if (
                factory is None
                and not kwargs.get("shell")
                and kwargs.get("executable") is None
                and isinstance(command, Sequence)
                and not isinstance(command, (str, bytes))
                and len(command) >= 3
                and isinstance(command[0], str)
                and kwargs.get("stdin") in (None, subprocess.DEVNULL)
                and kwargs.get("stderr") != subprocess.STDOUT
                and _same_cwd(kwargs.get("cwd"))
            ):
                env = kwargs.get("env")
                if isinstance(env, Mapping) and isinstance(env.get("PATH"), str):
                    result = _run_panel_expected_bcftools_op(
                        command,
                        bcftools_expected=bcftools_expected,
                        path_env=env["PATH"],
                    )
                    if result is not None:
                        rc, out_text, err_text = result
                        is_text = bool(
                            kwargs.get("text")
                            or kwargs.get("universal_newlines")
                            or kwargs.get("encoding")
                            or kwargs.get("errors")
                        )
                        stdout_stream, stdout_data = _deliver_stream(
                            kwargs.get("stdout"),
                            out_text,
                            text=is_text,
                            fallback_stream=sys.stdout,
                        )
                        stderr_stream, stderr_data = _deliver_stream(
                            kwargs.get("stderr"),
                            err_text,
                            text=is_text,
                            fallback_stream=sys.stderr,
                        )
                        return _ContextCompletedProcess(
                            [str(part) for part in command],
                            rc,
                            stdout=stdout_stream,
                            stderr=stderr_stream,
                            stdout_data=stdout_data,
                            stderr_data=stderr_data,
                        )
            return prev_spawn(
                self, key, command, new_group=new_group, factory=factory, **kwargs
            )

        monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)
        trusted.append(_spawn)

    install_session_probe_cache(
        monkeypatch, tmp_path_factory, trusted_spawns=tuple(trusted)
    )


_AUDIT_PANEL: dict[str, Any] = {
    "schema": "wgsextract.panel/1",
    "id": "test-panel",
    "name": "Synthetic assay",
    "version": "1",
    "build": "GRCh38",
    "defaults": {
        "max_af": 0.01,
        "qualify": [
            {"impacts": ["HIGH"]},
            {"impacts": ["MODERATE"], "min_revel": 0.5, "min_cadd_phred": 20},
        ],
    },
    "groups": [{"id": "group", "genes": ["MTHFR"], "recessive": ["MTHFR"]}],
    "sites": [
        {"id": "reference", "locus": "GRCh38:chr1:11796325:G>A"},
        {"id": "gap", "locus": "GRCh38:chr1:11796340:G>A"},
        {"id": "low", "locus": "GRCh38:chr1:11796335:C>A"},
    ],
    "haplotypes": [
        {
            "id": "phase",
            "gene": "MTHFR",
            "sites": ["GRCh38:chr1:11796321:G", "GRCh38:chr1:11796322:C"],
            "alleles": {"left": ["A", "C"], "right": ["G", "T"]},
        }
    ],
}

_AUDIT_VCF_BYTES = (
    b"##fileformat=VCFv4.2\n"
    b"##contig=<ID=chr1,length=248956422>\n"
    b'##INFO=<ID=CSQ,Number=.,Type=String,Description="Format: Allele|Consequence|IMPACT|SYMBOL">\n'
    b'##INFO=<ID=GNOMAD_AF,Number=A,Type=Float,Description="Frequency">\n'
    b'##INFO=<ID=REVEL,Number=A,Type=Float,Description="REVEL">\n'
    b'##INFO=<ID=CADD_PHRED,Number=A,Type=Float,Description="CADD">\n'
    b'##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
    b'##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
    b'##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
    b'##FORMAT=<ID=MIN_DP,Number=1,Type=Integer,Description="Minimum depth">\n'
    b'##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">\n'
    b'##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phase Set">\n'
    b"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tTEST\n"
    b"chr1\t11796321\t.\tG\tA\t50\tPASS\tCSQ=A|stop_gained|HIGH|MTHFR;GNOMAD_AF=nan\tGT:DP:GQ:AD:PS\t1|0:30:60:15,15:1\n"
    b"chr1\t11796322\t.\tC\tT\t50\tPASS\tCSQ=T|missense_variant|MODERATE|MTHFR;REVEL=0.9;CADD_PHRED=25;GNOMAD_AF=0.001\tGT:DP:GQ:AD:PS\t0|1:30:60:15,15:1\n"
    b"chr1\t11796323\t.\tA\tT\t50\tPASS\tCSQ=T|missense_variant|MODERATE|MTHFR;CADD_PHRED=25\tGT:DP:GQ\t1/1:30:60\n"
    b"chr1\t11796324\t.\tC\tT\t50\tPASS\tCSQ=T|missense_variant|MODERATE|MTHFR;CADD_PHRED=1\tGT:DP:GQ\t1/1:30:60\n"
    b"chr1\t11796331\t.\tG\tT\t50\tPASS\tCSQ=T|stop_gained|HIGH|MTHFR;GNOMAD_AF=0.1\tGT:DP:GQ\t1/1:30:60\n"
)


def _write_json(tmp_path: Path, document: dict[str, Any]) -> Path:
    import json

    path = tmp_path / "panel.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _audit_vcf_and_panel(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path]:
    """Copy a cached BGZF+tabix audit VCF and write the synthetic panel JSON."""
    from tests.vep_pgs_helpers import shared_basetemp_cache

    digest = hashlib.sha256(_AUDIT_VCF_BYTES).hexdigest()[:16]
    cache_dir = (
        shared_basetemp_cache(tmp_path_factory, "panel-expected-counts-vcf") / digest
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_gz = cache_dir / "audit.vcf.gz"
    cached_tbi = cache_dir / "audit.vcf.gz.tbi"
    ready = cache_dir / ".ready"
    if not (ready.is_file() and cached_gz.is_file() and cached_tbi.is_file()):
        with build_lock(str(cache_dir / "build.lock")):
            if not (ready.is_file() and cached_gz.is_file() and cached_tbi.is_file()):
                stage = cache_dir / f".stage-{os.getpid()}"
                if stage.exists():
                    shutil.rmtree(stage)
                stage.mkdir(parents=True)
                try:
                    raw_vcf = stage / "audit.vcf"
                    raw_vcf.write_bytes(_AUDIT_VCF_BYTES)
                    pysam = _get_pysam()
                    if pysam is not None:
                        with _PYSAM_LOCK:
                            staged_gz = stage / "audit.vcf.gz"
                            pysam.tabix_compress(
                                str(raw_vcf), str(staged_gz), force=True
                            )
                            pysam.tabix_index(str(staged_gz), preset="vcf", force=True)
                    else:
                        staged_gz = Path(bgzip_index(raw_vcf))
                    os.replace(staged_gz, cached_gz)
                    os.replace(Path(f"{staged_gz}.tbi"), cached_tbi)
                    ready_tmp = cache_dir / f".ready.{os.getpid()}.tmp"
                    ready_tmp.write_bytes(b"ok\n")
                    os.replace(ready_tmp, ready)
                finally:
                    shutil.rmtree(stage, ignore_errors=False)

    dest_gz = tmp_path / "audit.vcf.gz"
    dest_tbi = tmp_path / "audit.vcf.gz.tbi"
    shutil.copy2(cached_gz, dest_gz)
    shutil.copy2(cached_tbi, dest_tbi)
    return _write_json(tmp_path, _AUDIT_PANEL), dest_gz


def test_1429_matching_expected_counts_can_change_the_underpowered_state() -> None:
    targets = [f"target_{i}" for i in range(10)]
    low = [f"low_{i}" for i in range(20)]
    high = [f"high_{i}" for i in range(20)]
    genes = targets + low + high
    opportunities = {
        gene: Opportunity("1", "autosomal", gene, 100, ((1, 100),), 100, 0)
        for gene in genes
    }
    counts = {**dict.fromkeys(targets, 1), **dict.fromkeys(high, 2)}
    expected = {**dict.fromkeys(targets + low, 5.0), **dict.fromkeys(high, 100.0)}

    def compare(covariate: dict[str, float] | None) -> dict[str, Any]:
        return matched_null(
            targets,
            set(targets),
            opportunities,
            counts,
            bins=2,
            null_sets=100,
            seed=1429,
            basis="callable_cds_bp",
            expected_syn=covariate,
        )

    baseline, joint = compare(None), compare(expected)
    assert baseline["state"] == joint["state"] == "calibrated"
    assert baseline["observed_allele_copies"] == joint["observed_allele_copies"] == 10
    assert baseline["underpowered"] is False and joint["underpowered"] is True
    assert joint["observed_expected_syn"] == joint["null_mean_expected_syn"] == 50
    assert joint["null_histogram"] == {0: 100}
    assert joint["upper_tail_p"] == pytest.approx(1 / 101)
    mismatched = compare({**expected, **dict.fromkeys(targets, 19.0)})
    assert mismatched["reason"] == "outside_control_expected_syn_range"
    assert "upper_tail_p" not in mismatched


@needs_htslib
def test_1429_gnomad_expected_counts_are_not_fetched_without_consent(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    panel, vcf = _audit_vcf_and_panel(tmp_path, tmp_path_factory)
    library = tmp_path / "library"
    library.mkdir()
    exons = tmp_path / "model.tsv"
    exons.write_text(
        "#contig\tchr1\t248956422\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        "MTHFR\tNM_005957.5\tMANE Select\t+\t1\t1\tchr1\t11796321\t11796330\t11796321\t11796330\t\n",
        encoding="utf-8",
    )
    result = api.health.panel_audit(
        api.HealthPanelAuditParams(
            panel=panel,
            vcf_input=vcf,
            exons=exons,
            ref=library,
            research_panel=True,
            gnomad_expected=True,
            outdir=tmp_path / "protected",
        ),
        check=False,
    )
    assert result.exit_code == 3
    assert (
        result.error and "gnomad-v4.1-mane-expected-syn.tsv.gz" in result.error.message
    )
    assert "--download" in result.error.message
    assert not list(library.iterdir())


@needs_htslib
def test_1429_cached_expected_counts_compare_only_exact_transcript_matches(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    import json

    panel, vcf = _audit_vcf_and_panel(tmp_path, tmp_path_factory)
    document = json.loads(panel.read_text(encoding="utf-8"))
    document["groups"][0]["genes"].append("AGRN")
    panel = _write_json(tmp_path, document)
    library = tmp_path / "library"
    cache = library / "panel"
    cache.mkdir(parents=True)
    asset = FIXTURES / "gnomad-v4.1-mane-expected-syn.tsv.gz"
    shutil.copyfile(asset, cache / asset.name)
    exons = tmp_path / "model.tsv"
    exons.write_text(
        "#contig\tchr1\t248956422\n"
        "gene\ttranscript\ttag\tstrand\texon\texons\tchrom\tstart\tend\tcds_start\tcds_end\tlimitations\n"
        + "".join(
            f"{name}\t{transcript}\tMANE Select\t+\t1\t1\tchr1\t{start}\t{start + 9}\t"
            f"{start}\t{start + 9}\t\n"
            for name, transcript, start in (
                ("MTHFR", "NM_005957.5", 11796321),
                ("AGRN", "NM_198576.9999", 1020125),
                ("SAMD11", "NM_001385641.1", 923930),
                ("PLEKHN1", "NM_032129.3", 966482),
            )
        ),
        encoding="utf-8",
    )

    def audit(expected: bool) -> dict[str, Any]:
        result = api.health.panel_audit(
            api.HealthPanelAuditParams(
                panel=panel,
                vcf_input=vcf,
                exons=exons,
                ref=library,
                research_panel=True,
                null_sets=100,
                gnomad_expected=expected,
                outdir=tmp_path / ("paired" if expected else "cds-only"),
            )
        )
        report = next(o for o in result.outputs if o.role == "panel_audit")
        data = json.loads(Path(report.path).read_text(encoding="utf-8"))
        return data["groups"][0]["calibration"]

    baseline, augmented = audit(False), audit(True)
    comparison = augmented.pop("expected_count_comparison")
    assert augmented == baseline and baseline["target_genes"] == 2
    assert comparison["missing_target_expected_count"] == ["AGRN"]
    cds, joint = (
        comparison["cds_only_on_common_genes"],
        comparison["cds_and_expected_syn"],
    )
    assert cds["state"] == joint["state"] == "calibrated"
    assert cds["target_genes"] == joint["target_genes"] == 1
    assert cds["control_genes"] == joint["control_genes"] == 2
    assert (
        cds["observed_expected_syn"]
        == joint["observed_expected_syn"]
        == pytest.approx(353.39)
    )
