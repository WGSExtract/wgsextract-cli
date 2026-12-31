import gzip
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.build_microarray_chm13_map import write_site_map
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.microarray_helpers import microarray_params
from tests.path_budget import utf16_len
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.commands.microarray import chm13 as command
from wgsextract_cli.core import aadr_resources, library_cache, process_registry
from wgsextract_cli.core.config import settings
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.microarray import aadr
from wgsextract_cli.core.microarray.chm13 import CHM13Catalogue, ReferenceContig
from wgsextract_cli.core.microarray.site_map import SiteProjection, load_site_map
from wgsextract_cli.core.results import CommandResult, collecting

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - fallback when pysam unavailable
    _pysam = None

_PYSAM_LOCK = threading.Lock()

pytestmark = [
    pytest.mark.skipif(
        not all(
            shutil.which(tool) for tool in ("bcftools", "samtools", "tabix", "bgzip")
        ),
        reason="native variant tools required",
    ),
    pytest.mark.usefixtures("reuse_tool_versions"),
]


def _install_guarded_fast_htslib(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any]:
    """Route deterministic bcftools/tabix/bgzip metadata and target-indexing
    calls through libhts (pysam), filtering pid <= 0 at terminate_trees first."""
    from wgsextract_cli.core import utils as core_utils

    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
    for mod in list(sys.modules.values()):
        if getattr(mod, "terminate_trees", None) is real_terminate:
            monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

    resolved_tools: dict[str, Path] = {}
    for tool_name in ("bcftools", "tabix", "bgzip"):
        configured = get_tool_path(tool_name)
        if configured and Path(configured).is_file():
            with suppress(OSError):
                resolved_tools[tool_name] = Path(configured).resolve()
    if not resolved_tools:
        return real_terminate, _safe_terminate

    real_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _completed(cmd_list: list[str], kwargs: dict[str, Any]) -> Any:
        text = bool(kwargs.get("text") or kwargs.get("encoding"))
        out_stream, out_data = _deliver_stream(
            kwargs.get("stdout"), "", text=text, fallback_stream=None
        )
        stderr_target = kwargs.get("stderr")
        if stderr_target == subprocess.STDOUT:
            stderr_target = None
        err_stream, err_data = _deliver_stream(
            stderr_target, "", text=text, fallback_stream=None
        )
        return _CompletedProcess(
            cmd_list,
            0,
            out_stream,
            err_stream,
            stdout_data=out_data,
            stderr_data=err_data,
        )

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if (
            not isinstance(cmd, (list, tuple))
            or len(cmd) < 2
            or kwargs.get("shell")
            or "--version" in cmd[1:]
        ):
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        exe = str(cmd[0])
        if not Path(exe).is_absolute() and kwargs.get("env") is not None:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        resolved = shutil.which(exe) if "/" not in exe and "\\" not in exe else exe
        if not resolved:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        try:
            exe_path = Path(resolved).resolve()
        except OSError:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)

        cwd = kwargs.get("cwd")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = kwargs.get("stdin") in (None, subprocess.DEVNULL)
        cmd_list = [str(part) for part in cmd]
        args = cmd_list[1:]

        if _pysam is not None and same_cwd and compatible_stdin:
            if (
                exe_path == resolved_tools.get("bgzip")
                and len(args) == 2
                and args[0] == "-f"
            ):
                plain = Path(args[1])
                if plain.is_file():
                    with _PYSAM_LOCK:
                        prev = _pysam.set_verbosity(0)
                        try:
                            _pysam.tabix_compress(str(plain), f"{plain}.gz", force=True)
                            plain.unlink()
                            return _completed(cmd_list, kwargs)
                        except (OSError, ValueError):
                            pass
                        finally:
                            _pysam.set_verbosity(prev)
            if (
                exe_path == resolved_tools.get("tabix")
                and len(args) == 7
                and args[:6] == ["-s", "1", "-b", "2", "-e", "2"]
            ):
                target = Path(args[6])
                if target.is_file() and not Path(f"{target}.tbi").exists():
                    with _PYSAM_LOCK:
                        prev = _pysam.set_verbosity(0)
                        try:
                            _pysam.tabix_index(
                                str(target),
                                seq_col=0,
                                start_col=1,
                                end_col=1,
                                force=False,
                            )
                            return _completed(cmd_list, kwargs)
                        except (OSError, ValueError):
                            pass
                        finally:
                            _pysam.set_verbosity(prev)

        if exe_path not in (
            resolved_tools.get("bcftools"),
            resolved_tools.get("tabix"),
        ):
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)
    return real_terminate, _safe_terminate


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real_terminate, safe_terminate = _install_guarded_fast_htslib(monkeypatch)
    try:
        yield
    finally:
        for mod_name, mod in list(sys.modules.items()):
            if (
                mod is not None
                and (
                    mod_name == "wgsextract_cli"
                    or mod_name.startswith("wgsextract_cli.")
                )
                and getattr(mod, "terminate_trees", None) is safe_terminate
            ):
                mod.terminate_trees = real_terminate  # type: ignore[attr-defined]


_NATIVE_TEMPLATE_NAMES = (
    "input.fa",
    "input.fa.fai",
    "map",
    "All_SNPs_GRCh37_chr.tab.gz",
)


def _populate_native_library(root: Path) -> None:
    fasta = root / "input.fa"
    fasta.write_text(">chr1\n" + "A" * 100 + "\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(fasta)], check=True)
    write_site_map(
        [
            SiteProjection(
                "chr1",
                position,
                "chr1",
                position + 10,
                position == 10,
                "mapped",
                "ref_different" if position == 10 else "ref_equal",
            )
            for position in range(10, 15)
        ],
        {"chr1": 100},
        {"chr1": 100},
        root / "map",
        {},
    )
    all_sites = root / "All_SNPs_GRCh37_chr.tab.gz"
    all_sites.write_bytes(gzip.compress(b"#CHROM\tPOS\tID\n"))


def _native_library(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory | None = None,
) -> Path:
    """An all-A chr1 whose sites rs10..rs14 sit at native positions 20..24."""
    if tmp_path_factory is None:
        _populate_native_library(tmp_path)
    else:
        template = atomic_fixture_cache(
            shared_basetemp_cache(tmp_path_factory, "microarray-chm13-integration"),
            b"native-library-v1",
            source_files=(Path(__file__),),
            tools=("samtools",),
            names=_NATIVE_TEMPLATE_NAMES,
            build=_populate_native_library,
        )
        for name in _NATIVE_TEMPLATE_NAMES:
            src = template / name
            dst = tmp_path / name
            if src.is_dir():
                shutil.copytree(src, dst, copy_function=shutil.copy2)
            else:
                shutil.copy2(src, dst)

    fasta = tmp_path / "input.fa"
    manifest = tmp_path / "map" / "manifest.json"
    all_sites = tmp_path / "All_SNPs_GRCh37_chr.tab.gz"

    def catalogue(*, cache_dir: Path | None) -> CHM13Catalogue:
        return CHM13Catalogue(
            load_site_map(manifest, cache_dir=cache_dir),
            {"chr1": ReferenceContig(100, hashlib.md5(b"A" * 100).hexdigest())},
            {"chr1": 100},
            (),
            "",
            "",
            "",
            cache_key="toy",
        )

    # The pinned CHM13 site map, the installed vendor templates and the AADR
    # panel are multi-GB downloads; stand in for them with this toy chr1.
    monkeypatch.setattr(command, "load_chm13_catalogue", catalogue)
    monkeypatch.setattr(
        command, "validate_chm13_reference", lambda *_args: {"chr1": "chr1"}
    )
    # Bootstrap v1's GRCh37 all-sites target names no toy site; AADR does.
    monkeypatch.setattr(command, "all_sites_target", lambda *_args: str(all_sites))

    def markers(_panel, _reflib_dir=None):
        for position in range(10, 15):
            ref, alt = ("C", "T") if position == 10 else ("A", "G")
            yield aadr.AADRMarker(f"rs{position}", "1", "0", position, ref, alt, True)

    aadr_file = aadr_resources.aadr_ho_1240k_path(str(tmp_path))
    aadr_file.parent.mkdir(parents=True, exist_ok=True)
    aadr_file.write_bytes(gzip.compress(b"# toy aadr\n"))
    monkeypatch.setattr(
        aadr_resources,
        "AADR_HO_1240K_SHA256",
        hashlib.sha256(aadr_file.read_bytes()).hexdigest(),
    )
    monkeypatch.setattr(aadr, "aadr_markers", markers)
    monkeypatch.setattr(command, "aadr_markers", markers)
    return fasta


def test_2609_chm13_marker_ids_come_from_the_bootstrap_not_chains(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2609: CHM13 runs read the site map's marker IDs from bootstrap v1's
    GRCh37 all-sites target; a library without bootstrap v1 is refused."""
    from wgsextract_cli.core.microarray import all_sites
    from wgsextract_cli.core.utils import UsageError

    _native_library(tmp_path, monkeypatch, tmp_path_factory)
    catalogue = command.load_chm13_catalogue(cache_dir=None)
    (tmp_path / "All_SNPs_GRCh37_chr.tab.gz").write_bytes(
        gzip.compress(
            "".join(f"1\t{p}\trs{p}\n" for p in range(10, 15)).encode(), mtime=0
        )
    )
    ids = command._marker_ids(
        catalogue, SimpleNamespace(root=str(tmp_path)), include_aadr=False
    )
    assert ids == {("chr1", p): f"rs{p}" for p in range(10, 15)}

    with pytest.raises(UsageError, match="data get bootstrap"):
        all_sites.all_sites_target(str(tmp_path / "empty"), "GRCh37", None)


@pytest.mark.parametrize("chrom", ["chr1", "1"])
def test_native_vcf_quality_and_unsupported_masks_survive_canonical_aadr_export(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    chrom: str,
) -> None:
    fasta = _native_library(tmp_path, monkeypatch, tmp_path_factory)
    source = tmp_path / "sample.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID={chrom},length=100>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(
            f"{chrom}\t{position}\t.\tA\t{alt}\t.\tPASS\t.\tGT:DP:GQ\t{gt}:{dp}:30\n"
            for position, alt, gt, dp in (
                (20, "G", "0/1", 10),
                (21, "G", "0/1", 1),
                (22, "G", "0/1", 10),
                (22, "G", "0/0", 10),
                (23, "AT", "0/0", 10),
            )
        ),
        encoding="utf-8",
    )
    out = tmp_path / "outputs"
    args = microarray_params(
        input=str(source),
        region=None,
        ref_vcf_tab=None,
        ploidy_file=None,
        formats="aadr_1240k",
        min_dp=5,
        min_gq=0,
        assume_hom_ref=True,
        exclude_filtered=False,
        call_reasons=True,
        strand_ambiguous="keep",
        resolve_rsids=False,
        parallel=False,
    )
    result = CommandResult(command="microarray")
    with collecting(result):
        returned = command.run_chm13(
            args, SimpleNamespace(root=str(tmp_path)), str(fasta), str(out), "1"
        )
    combined = next(out.glob("CHM13_*/*_CombinedKit.txt"))
    assert returned == combined
    roles = {Path(record.path).name: record.role for record in result.outputs}
    assert roles == {
        "sample_CHM13_report.json": "chm13_report",
        combined.name: "combined_kit",
        "sample_AADR_1240k.zip": "aadr",
    }
    assert [
        line.split("\t")[3]
        for line in combined.read_text(encoding="utf-8").splitlines()[1:]
    ] == [
        "CT",
        "--",
        "--",
        "--",
        "--",
    ]
    with zipfile.ZipFile(out / "sample_AADR_1240k.zip") as zf:
        assert zf.read("sample_AADR_1240k.geno").decode("utf-8").splitlines() == list(
            "19999"
        )
    # Without a configured library nothing is cached, least of all beside --ref.
    assert not list(tmp_path.rglob("sites-v1-*.bin"))
    report = json.loads((out / "sample_CHM13_report.json").read_text(encoding="utf-8"))
    assert report["call_reasons"] == {
        "called": 1,
        "low_dp": 1,
        "conflicting_duplicate": 1,
        "unsupported_indel": 1,
        "missing_dp": 1,
    }
    assert not Path(str(source) + ".tbi").exists()
    manifest = tmp_path / "known-indels.csv"
    manifest.write_text(
        "Name,SNP,GenomeBuild,Chr,MapInfo,SourceSeq\n"
        "rs10,[I/D],37,1,10,unverified context\n"
        "rs14,[D/I],37,1,invalid,unverified context\n",
        encoding="utf-8",
    )
    args = replace(args, min_dp=0)
    command.run_chm13(
        args,
        SimpleNamespace(root=str(tmp_path)),
        str(fasta),
        str(out),
        "1",
        indel_bindings={"23andMe_V5": str(manifest)},
    )
    with zipfile.ZipFile(out / "sample_AADR_1240k.zip") as zf:
        assert zf.read("sample_AADR_1240k.geno").decode("utf-8").splitlines() == list(
            "91999"
        )
    masked_report = json.loads(
        (out / "sample_CHM13_report.json").read_text(encoding="utf-8")
    )
    assert masked_report["asset_summary"]["manifest_indel_ids"] == 2
    assert masked_report["asset_summary"]["quarantined_asset_sites"] == 2
    args = replace(args, min_dp=5)
    original = combined.read_bytes()
    records = source.read_text(encoding="utf-8").splitlines(keepends=True)
    insertion = next(
        index for index, line in enumerate(records) if line.startswith(f"{chrom}\t20\t")
    )
    records.insert(
        insertion,
        f"{chrom}\t19\t.\tAAA\tA\t.\tPASS\t.\tGT:DP:GQ\t0/1:10:30\n",
    )
    source.write_text("".join(records), encoding="utf-8")
    command.run_chm13(
        args, SimpleNamespace(root=str(tmp_path)), str(fasta), str(out), "1"
    )
    assert combined.read_bytes() == original
    with zipfile.ZipFile(out / "sample_AADR_1240k.zip") as zf:
        assert zf.read("sample_AADR_1240k.geno").decode("utf-8").splitlines() == list(
            "99999"
        )
    updated = json.loads((out / "sample_CHM13_report.json").read_text(encoding="utf-8"))
    assert updated["call_reasons"]["unsupported_indel"] == 3
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "\t20\t.\tA\tG\t", "\t20\t.\tC\tG\t"
        ),
        encoding="utf-8",
    )
    with pytest.raises(subprocess.CalledProcessError):
        command.run_chm13(
            args, SimpleNamespace(root=str(tmp_path)), str(fasta), str(out), "1"
        )


def test_native_imputed_vcf_leaves_low_confidence_and_absent_sites_uncalled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = _native_library(tmp_path, monkeypatch)
    source = tmp_path / "sample.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        "##wgsextract_imputation=<Tool=GLIMPSE2>\n"
        '##FILTER=<ID=ImpLowConf,Description="low">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t21\t.\tA\tG\t.\tImpLowConf\t.\tGT\t0/1\n"
        "chr1\t22\t.\tA\tG\t.\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    args = microarray_params(
        input=str(source),
        formats="aadr_1240k",
        min_dp=0,
        min_gq=0,
        assume_hom_ref=True,
        exclude_filtered=False,
        resolve_rsids=False,
    )
    combined = command.run_chm13(
        args,
        SimpleNamespace(root=str(tmp_path)),
        str(fasta),
        str(tmp_path / "out"),
        "1",
    )
    rows = combined.read_text(encoding="utf-8").splitlines()[1:]
    assert [row.split("\t")[3] for row in rows] == ["--", "--", "AG", "--", "--"]


def _deep_library(root: Path, length: int) -> Path:
    """A reference library under ``root`` whose absolute path is ``length``
    UTF-16 units long, as Windows counts it."""
    library = root
    while (missing := length - utf16_len(str(library.absolute())) - 1) > 0:
        # Never leave a single character, which needs a separator too.
        library /= "d" * (missing if missing <= 40 else min(40, missing - 2))
    library.mkdir(parents=True)
    assert utf16_len(str(library.absolute())) == length
    return library


def _run_gvcf(
    tmp_path: Path, fasta: Path, out: Path
) -> tuple[list[str], CommandResult]:
    source = tmp_path / "sample.g.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Block end">\n'
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        "chr1\t1\t.\tA\t<*>\t.\t.\tEND=21\tGT\t0/0\n"
        "chr1\t22\t.\tA\tG,<*>\t.\tPASS\t.\tGT\t0/1\n"
        "chr1\t23\t.\tA\t<*>\t.\t.\tEND=23\tGT\t./.\n",
        encoding="utf-8",
    )
    args = microarray_params(
        input=str(source),
        region=None,
        ref_vcf_tab=None,
        ploidy_file=None,
        formats="aadr_1240k",
        min_dp=0,
        min_gq=0,
        assume_hom_ref=False,
        exclude_filtered=False,
        call_reasons=True,
        strand_ambiguous="keep",
        resolve_rsids=False,
        parallel=False,
    )
    result = CommandResult(command="microarray")
    with collecting(result):
        command.run_chm13(
            args,
            SimpleNamespace(root=str(tmp_path)),
            str(fasta),
            str(out),
            "1",
            gvcf=True,
        )
    combined = next(out.glob("CHM13_*/*_CombinedKit.txt"))
    calls = [
        line.split("\t")[3]
        for line in combined.read_text(encoding="utf-8").splitlines()[1:]
    ]
    return calls, result


def _expected_gvcf_calls(
    fasta: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[str, ...]:
    """Compute the uncached baseline gVCF calls once per pytest run."""

    def _build(staging: Path) -> None:
        aadr_src = fasta.parent / "aadr"
        if aadr_src.is_dir():
            shutil.copytree(aadr_src, staging / "aadr", dirs_exist_ok=True)
        prev_lib = settings.get("reference_library")
        settings["reference_library"] = ""
        try:
            calls, _ = _run_gvcf(staging, fasta, staging / "uncached-check")
        finally:
            if prev_lib is None:
                settings.pop("reference_library", None)
            else:
                settings["reference_library"] = prev_lib
        (staging / "calls.json").write_text(
            json.dumps(calls), encoding="utf-8", newline="\n"
        )

    entry = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "microarray-chm13-integration"),
        b"expected-gvcf-calls-v1",
        source_files=(Path(__file__),),
        tools=("bcftools", "samtools", "tabix", "bgzip"),
        names=("calls.json",),
        build=_build,
    )
    return tuple(json.loads((entry / "calls.json").read_text(encoding="utf-8")))


def test_native_gvcf_reference_blocks_are_calls_and_gaps_are_no_calls(
    tmp_path: Path,
    short_tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fasta = _native_library(tmp_path, monkeypatch, tmp_path_factory)
    # Issue #419: the deepest library Windows' 260-character MAX_PATH allows
    # for its caches; htslib must open the cached native targets there.
    library = _deep_library(short_tmp_path, 175)
    monkeypatch.setitem(settings, "reference_library", str(library))
    out = tmp_path / "outputs"
    calls, _result = _run_gvcf(tmp_path, fasta, out)
    # rs10's source strand is complemented; native 0/0 A is a homozygous call.
    assert calls[0][0] == calls[0][1] != "-"
    assert calls[1:] == ["AA", "AG", "--", "--"]
    report = json.loads(
        (out / "sample.g_CHM13_report.json").read_text(encoding="utf-8")
    )
    assert report["call_reasons"] == {
        "called": 3,
        "missing_gt": 1,
        "absent_from_vcf": 1,
    }
    # The decoded site map and the marker cache go in the configured library,
    # not beside --ref.
    chm13 = library / "microarray" / "chm13"
    assert len(list(chm13.glob("sites-v1-*.bin"))) == 1
    # Marker IDs and targets come from the bootstrap; nothing else is cached.
    assert not list(chm13.rglob("markers.tsv"))
    assert not list(tmp_path.glob("sites-v1-*.bin"))
    assert not list(out.rglob("markers.tsv"))
    assert max(len(str(path.absolute())) for path in library.rglob("*")) < 260


def test_chm13_cache_is_reused_and_ignores_full_digest_caches(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fasta = _native_library(tmp_path, monkeypatch, tmp_path_factory)
    expected = list(_expected_gvcf_calls(fasta, tmp_path_factory))
    library = tmp_path / "library"
    monkeypatch.setitem(settings, "reference_library", str(library))
    # Issue #419: caches named by whole SHA-256 digests (before the fix) are
    # never served, even when they look valid. An older release may still be
    # using them, so they are left alone.
    digest = "ab" * 32
    legacy = library / "microarray" / "chm13" / digest
    legacy.mkdir(parents=True)
    (legacy / "markers.tsv").write_text("chr1\t20\trsStale\n", encoding="utf-8")
    (legacy / "markers.tsv.json").write_text("{}", encoding="utf-8")
    stale_sites = library / "microarray" / "chm13" / f"sites-v1-little-{digest}.bin"
    stale_sites.write_bytes(b"stale")
    calls, _result = _run_gvcf(tmp_path, fasta, tmp_path / "first")
    assert calls == expected
    assert (legacy / "markers.tsv").read_text(encoding="utf-8") == "chr1\t20\trsStale\n"
    assert stale_sites.read_bytes() == b"stale"
    cached = {
        path: path.stat().st_mtime_ns for path in library.rglob("*") if path.is_file()
    }
    calls, _result = _run_gvcf(tmp_path, fasta, tmp_path / "second")
    assert calls == expected
    assert {
        path: path.stat().st_mtime_ns for path in library.rglob("*") if path.is_file()
    } == cached


def test_windows_library_too_deep_for_caches_runs_uncached_with_a_warning(
    tmp_path: Path,
    short_tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fasta = _native_library(tmp_path, monkeypatch, tmp_path_factory)
    calls = list(_expected_gvcf_calls(fasta, tmp_path_factory))
    library = _deep_library(short_tmp_path, 176)
    monkeypatch.setitem(settings, "reference_library", str(library))
    # Only the cache layout believes it runs on Windows; the tools stay native.
    monkeypatch.setattr(library_cache, "sys", SimpleNamespace(platform="win32"))
    calls_on_windows, result = _run_gvcf(tmp_path, fasta, tmp_path / "outputs")
    assert calls_on_windows == calls
    warning = next(w for w in result.warnings if w.code == "cache_path_too_long")
    assert warning.details["limit"] == 175
    assert not (library / "microarray").exists()


def test_map_sites_without_a_marker_id_are_skipped(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned map site neither the bootstrap nor AADR names is left out,
    not a reason to stop (#2609; PR C rebuilds the map on Ensembl chains)."""
    _native_library(tmp_path, monkeypatch, tmp_path_factory)
    covered = list(aadr.aadr_markers("1240k"))[:-1]
    monkeypatch.setattr(command, "aadr_markers", lambda *_args: iter(covered))
    catalogue = command.load_chm13_catalogue(cache_dir=None)
    ids = command._marker_ids(catalogue, SimpleNamespace(root=str(tmp_path)))
    assert sorted(ids.values()) == ["rs10", "rs11", "rs12", "rs13"]


def test_2609_a_run_with_unnamed_map_sites_skips_them_end_to_end(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling, parsing and projection leave out a map site no bootstrap
    target names (rs14 here), where projection used to stop the run."""
    fasta = _native_library(tmp_path, monkeypatch, tmp_path_factory)
    covered = list(aadr.aadr_markers("1240k"))[:-1]
    monkeypatch.setattr(command, "aadr_markers", lambda *_args: iter(covered))
    source = tmp_path / "sample.vcf"
    source.write_text(
        "##fileformat=VCFv4.2\n"
        "##contig=<ID=chr1,length=100>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
        + "".join(
            f"chr1\t{position}\t.\tA\tG\t.\tPASS\t.\tGT:DP:GQ\t0/1:10:30\n"
            for position in range(20, 25)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "outputs"
    args = microarray_params(
        input=str(source),
        region=None,
        ref_vcf_tab=None,
        ploidy_file=None,
        formats="aadr_1240k",
        min_dp=5,
        min_gq=0,
        assume_hom_ref=True,
        exclude_filtered=False,
        call_reasons=True,
        strand_ambiguous="keep",
        resolve_rsids=False,
        parallel=False,
    )
    combined = command.run_chm13(
        args, SimpleNamespace(root=str(tmp_path)), str(fasta), str(out), "1"
    )
    rows = combined.read_text(encoding="utf-8").splitlines()[1:]
    assert [row.split("\t")[0] for row in rows] == ["rs10", "rs11", "rs12", "rs13"]
