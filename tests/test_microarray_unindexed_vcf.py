"""`microarray` from unindexed VCF input: a plain .vcf or a .bcf without an
index, on the simulation's tiny library."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests import test_microarray_simulation as sim
from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib
from tests.microarray_helpers import kit_text
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import install_tool_version_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import (
    fast_bgzip_bytes,
    fast_bgzip_index_text,
    fast_run_wgsextract,
)
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]
_synthetic_templates_only = sim._synthetic_templates_only
_THIS_FILE = Path(__file__).resolve()


def _install_fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    real_pr_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _safe_pr_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_pr_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        real = [p for p in processes if (getattr(p, "pid", 0) or 0) > 0]
        if real:
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_pr_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)

    resolved_tools: dict[str, Path] = {}
    for tool_name in ("bcftools", "tabix", "bgzip"):
        configured = get_tool_path(tool_name)
        if configured and cacheable_tool(configured):
            try:
                resolved_tools[tool_name] = Path(configured).resolve()
            except OSError:
                pass
    if not resolved_tools:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is prev_spawn:
        return
    bcftools_exe = resolved_tools.get("bcftools")
    tabix_exe = resolved_tools.get("tabix")
    bgzip_exe = resolved_tools.get("bgzip")

    def _resolve_exe(exe: str) -> Path | None:
        try:
            has_sep = (
                os.sep in exe
                or "/" in exe
                or (os.altsep is not None and os.altsep in exe)
            )
            candidate = exe if has_sep else shutil.which(exe)
            if not candidate:
                return None
            return Path(candidate).resolve()
        except OSError:
            return None

    def _safe_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        if len(cmd_list) < 2 or cmd_list[1:] == ["--version"]:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        if kwargs.get("env") is not None and not os.path.isabs(cmd_list[0]):
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        resolved = _resolve_exe(cmd_list[0])
        if resolved is None:
            return prev_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved == bcftools_exe:
            if len(cmd_list) == 5 and cmd_list[1:4] == ["view", "-h", "--no-version"]:
                cmd = [cmd_list[0], "view", "--no-version", "-h", cmd_list[4]]
            return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved == tabix_exe:
            return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved == bgzip_exe and _pysam is not None:
            args = cmd_list[1:]
            cwd = kwargs.get("cwd")
            stdin = kwargs.get("stdin")
            same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
            if (
                same_cwd
                and stdin in (None, subprocess.DEVNULL)
                and len(args) == 4
                and args[0] == "-@"
                and args[1].isdigit()
                and args[2] == "-f"
                and Path(args[3]).is_file()
            ):
                src = Path(args[3])
                fast_bgzip_bytes(f"{src}.gz", src.read_bytes())
                src.unlink()
                text = bool(kwargs.get("text") or kwargs.get("encoding"))
                out_stream, out_data = _deliver_stream(
                    kwargs.get("stdout"), "", text=text, fallback_stream=None
                )
                err_target = (
                    None
                    if kwargs.get("stderr") == subprocess.STDOUT
                    else kwargs.get("stderr")
                )
                err_stream, err_data = _deliver_stream(
                    err_target, "", text=text, fallback_stream=None
                )
                return _CompletedProcess(
                    cmd_list,
                    0,
                    out_stream,
                    err_stream,
                    stdout_data=out_data,
                    stderr_data=err_data,
                )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _safe_spawn)


@pytest.fixture(autouse=True)
def _fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fast_htslib(monkeypatch)


def _microarray(
    bam: str,
    fasta: str,
    outdir: Path,
    *extra: str,
    formats: str = "23andme_v3,ftdna_v2",
) -> None:
    fast_run_wgsextract(
        "microarray",
        "make",
        *("--input", bam, "--ref", fasta, "--outdir", str(outdir)),
        *("--formats", formats, "--threads", "2"),
        *extra,
    )


def _vcf(
    path: Path, contigs: tuple[str, ...], records: list[str], *, samples=("S",)
) -> str:
    body = [
        "\t".join(parts[:8] + ["GT:DP:GQ"] + [f"{gt}:30:60" for gt in parts[9:]])
        for record in records
        for parts in (record.split(),)
    ]
    text = (
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={c},length={sim.LENGTH}>\n" for c in contigs)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
        + "".join(line + "\n" for line in body)
    )
    return fast_bgzip_index_text(f"{path}.gz", text)


@pytest.fixture(scope="session")
def _shared_library_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    def build(root: Path) -> None:
        sim._library(root / "reference")

    return atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "microarray-unindexed-vcf"),
        b"sim-hg19-library-v1",
        source_files=(_THIS_FILE, Path(sim.__file__).resolve()),
        tools=("samtools", "bgzip", "tabix"),
        names=(
            "reference/genomes/hg19.fa",
            "reference/genomes/hg19.fa.fai",
            "reference/genomes/hg19.dict",
        ),
        build=build,
    )


@pytest.fixture
def library(tmp_path: Path, _shared_library_root: Path) -> tuple[str, dict[str, str]]:
    dest = tmp_path / "reference"
    shutil.copytree(_shared_library_root / "reference", dest)
    return str(dest / "genomes" / "hg19.fa"), sim._genome()


@pytest.fixture(scope="session")
def _indexed_female_kit_text(
    tmp_path_factory: pytest.TempPathFactory, _shared_library_root: Path
) -> str:
    """Oracle 23andMe_V3 kit from the standard indexed bare-contig FEMALE_VCF."""

    def build(root: Path) -> None:
        from wgsextract_cli.core.microarray import targets as microarray_targets

        fasta = str(_shared_library_root / "reference" / "genomes" / "hg19.fa")
        vcf_gz = _vcf(root / "female.vcf", ("1", "X"), sim.FEMALE_VCF)
        saved = microarray_targets._FORMATS
        microarray_targets._FORMATS = ["23andMe_V3", "FTDNA_V2"]
        try:
            with pytest.MonkeyPatch.context() as mp:
                install_tool_version_cache(mp)
                _install_fast_htslib(mp)
                _microarray(vcf_gz, fasta, root / "out")
        finally:
            microarray_targets._FORMATS = saved

    cached = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "microarray-unindexed-vcf"),
        b"indexed-female-kit-v1",
        source_files=(_THIS_FILE, Path(sim.__file__).resolve()),
        tools=("samtools", "bcftools", "bgzip", "tabix"),
        names=("out/female_23andMe_V3.zip",),
        build=build,
    )
    return kit_text(cached / "out" / "female_23andMe_V3.zip")


def _unindexed_copy(vcf_gz: str, form: str, folder: Path) -> str:
    """The calls of an indexed ``vcf_gz`` as an unindexed plain VCF or BCF."""
    folder.mkdir()
    out = str(folder / Path(vcf_gz).name.replace(".vcf.gz", f".{form}"))
    if _pysam is not None:
        mode = "w" if form == "vcf" else "wb"
        with (
            _pysam.VariantFile(vcf_gz) as src,
            _pysam.VariantFile(out, mode, header=src.header) as dst,
        ):
            for record in src:
                dst.write(record)
        return out
    kind = {"vcf": "-Ov", "bcf": "-Ob"}[form]
    run_command([get_tool_path("bcftools"), "view", kind, "-o", out, vcf_gz])
    return out


@pytest.mark.parametrize("naming", ["bare", "chr"])
def test_issue_1242_unindexed_vcf_forms_get_the_bgzipped_kit(tmp_path, library, naming):
    """Issue #1242: a plain .vcf or unindexed .bcf skipped contig-name
    normalisation, so calls named unlike the targets (1, not chr1) became
    no-calls, and --region failed for lack of an index."""
    fasta, _ = library
    to_chr = {bare: chrom for chrom, bare in sim.CHROM_23ANDME.items()}
    named = to_chr if naming == "chr" else {}
    vcf_gz = _vcf(
        tmp_path / "female.vcf",
        tuple(named.get(c, c) for c in ("1", "X", "Y", "MT")),
        [
            named.get(r.split()[0], r.split()[0]) + r[r.index(" ") :]
            for r in sim.FEMALE_VCF
        ],
    )
    sources = {"vcf.gz": vcf_gz}
    for form in ("vcf", "bcf"):
        sources[form] = _unindexed_copy(vcf_gz, form, tmp_path / form)
    originals = {form: Path(path).read_bytes() for form, path in sources.items()}
    region = "X" if naming == "chr" else "chrX"  # the other naming style

    kits, regional = {}, {}
    for form, source in sources.items():
        _microarray(source, fasta, tmp_path / f"out-{form}", formats="23andme_v3")
        kits[form] = kit_text(tmp_path / f"out-{form}/female_23andMe_V3.zip")
        _microarray(
            source, fasta, tmp_path / f"region-{form}", "--region", region,
            formats="23andme_v3",
        )  # fmt: skip
        regional[form] = sim._genotypes(
            tmp_path / f"region-{form}/female_CombinedKit.txt"
        )

    called = sim._genotypes(tmp_path / "out-vcf.gz/female_23andMe_V3.zip")
    assert {k: v for k, v in called.items() if v != "--"} == {
        "rsHet": "AC",
        "rsAlt": "CC",
        "rsX": "AG",
    }
    assert kits["vcf"] == kits["vcf.gz"]
    assert kits["bcf"] == kits["vcf.gz"]
    assert regional == dict.fromkeys(sources, {"rsX": "AG"})
    for form in ("vcf", "bcf"):
        # The input is only read: no index or compressed copy beside it.
        assert Path(sources[form]).read_bytes() == originals[form]
        assert [p.name for p in (tmp_path / form).iterdir()] == [
            Path(sources[form]).name
        ]
        # Nor is the run's indexed working copy left in the output folder.
        assert not list((tmp_path / f"out-{form}").rglob("input.vcf.gz"))


def _plain_vcf(
    path: Path, records: list[str], *, declare: bool = True, samples=("S",)
) -> str:
    """A plain VCF of ``records`` (one GT per sample, each with the depth and
    quality the simulation's VCFs carry), optionally without ##contig lines."""
    body = []
    for record in records:
        parts = record.split()
        body.append(
            "\t".join(parts[:8] + ["GT:DP:GQ"] + [f"{gt}:30:60" for gt in parts[9:]])
        )
    contigs = sorted({r.split()[0] for r in records}) if declare else []
    path.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(f"##contig=<ID={c},length={sim.LENGTH}>\n" for c in contigs)
        + '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        + '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        + '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
        + "".join(line + "\n" for line in body),
        encoding="utf-8",
    )
    return str(path)


# Two calls at rsAlt: the second is the one a kit from the indexed VCF keeps.
CONFLICTING = [
    *sim.FEMALE_VCF[:1],
    "1 2000 . A G 50 PASS . GT 1/1",
    *sim.FEMALE_VCF[1:],
]


@pytest.mark.parametrize(
    ("plain_records", "declare"),
    [(CONFLICTING, True), (sim.FEMALE_VCF, False), (sim.FEMALE_VCF[::-1], False)],
    ids=["same-position calls", "no contig lines", "unsorted, no contig lines"],
)
def test_issue_1242_plain_vcf_layouts_get_the_bgzipped_kit(
    tmp_path, library, _indexed_female_kit_text, plain_records, declare
):
    """Review of the #1242 fix: preparing every plain VCF with bcftools sort
    reordered calls at one position, so a different call won, and rejected
    VCFs without ##contig lines, which bcftools otherwise reads."""
    fasta, _ = library
    indexed = sorted(plain_records, key=lambda r: (r.split()[0], int(r.split()[1])))
    if indexed == sim.FEMALE_VCF:
        expected_kit = _indexed_female_kit_text
    else:
        (tmp_path / "indexed").mkdir()
        vcf_gz = _vcf(tmp_path / "indexed/female.vcf", ("1", "X"), indexed)
        _microarray(vcf_gz, fasta, tmp_path / "out-indexed", formats="23andme_v3")
        expected_kit = kit_text(tmp_path / "out-indexed/female_23andMe_V3.zip")
    plain = _plain_vcf(tmp_path / "female.vcf", plain_records, declare=declare)

    _microarray(plain, fasta, tmp_path / "out-plain", formats="23andme_v3")

    kit = kit_text(tmp_path / "out-plain/female_23andMe_V3.zip")
    assert kit == expected_kit
    assert "rsAlt\t1\t2000\tCC" in kit  # the later of two calls at one position


@pytest.mark.parametrize("problem", ["unsorted", "read-only folder"])
def test_issue_1242_bgzipped_vcf_that_cannot_be_indexed_uses_a_copy(
    tmp_path, library, _indexed_female_kit_text, problem
):
    """Review of the #1242 fix: an unindexed .vcf.gz that tabix can't index
    where it is stopped the run instead of using an indexed working copy."""
    if problem == "read-only folder" and (sys.platform == "win32" or os.geteuid() == 0):
        pytest.skip("needs a folder the run can't write")
    fasta, _ = library
    folder = tmp_path / "lab"
    folder.mkdir()
    records = sim.FEMALE_VCF[::-1] if problem == "unsorted" else sim.FEMALE_VCF
    plain = _plain_vcf(folder / "female.vcf", records)
    fast_bgzip_bytes(folder / "female.vcf.gz", Path(plain).read_bytes())
    Path(plain).unlink()
    if problem == "read-only folder":
        folder.chmod(0o555)
    try:
        _microarray(str(folder / "female.vcf.gz"), fasta, tmp_path / "out")
        assert [p.name for p in folder.iterdir()] == ["female.vcf.gz"]
    finally:
        folder.chmod(0o755)

    kit = kit_text(tmp_path / "out/female_23andMe_V3.zip")
    assert kit == _indexed_female_kit_text
    assert not list((tmp_path / "out").rglob("input.vcf.gz"))


def test_issue_1242_plain_multi_sample_vcf_exports_the_chosen_sample(tmp_path, library):
    fasta, _ = library
    joint = [
        r.rsplit(" ", 1)[0] + " 0/0 " + r.rsplit(" ", 1)[1] for r in sim.FEMALE_VCF
    ]
    plain = _plain_vcf(tmp_path / "joint.vcf", joint, samples=("S1", "S2"))
    _microarray(plain, fasta, tmp_path / "out", "--sample", "S2")
    _microarray(plain, fasta, tmp_path / "region", "--sample", "S2", "--region", "chrX")

    called = sim._genotypes(tmp_path / "out/joint_S2_23andMe_V3.zip")
    assert {k: v for k, v in called.items() if v != "--"} == {
        "rsHet": "AC",
        "rsAlt": "CC",
        "rsX": "AG",
    }
    assert sim._genotypes(tmp_path / "region/joint_S2_CombinedKit.txt") == {"rsX": "AG"}
    assert not list((tmp_path / "out").rglob("input.vcf.gz"))


def test_issue_1242_kits_made_before_the_fix_are_regenerated(tmp_path, library):
    """Kits made from a plain VCF before #1242 was fixed were all no-calls;
    a rerun must not reuse them."""
    fasta, _ = library
    params = api.MicroarrayMakeParams(
        input=Path(_plain_vcf(tmp_path / "female.vcf", sim.FEMALE_VCF)),
        ref=Path(fasta),
        outdir=tmp_path / "out",
        formats="23andme_v3",
    )
    api.microarray.make(params)
    sidecars = list((tmp_path / "out").glob("*.inputs.json"))
    assert sidecars
    for sidecar in sidecars:
        saved = json.loads(sidecar.read_text(encoding="utf-8"))
        del saved["inputs"]["vcf_preparation_policy"]
        sidecar.write_text(json.dumps(saved), encoding="utf-8")

    rerun = api.microarray.make(params)

    reused = {Path(o.path).name: o.metrics.get("reused") for o in rerun.outputs}
    assert not reused["female_23andMe_V3.zip"]
    assert not reused["female_CombinedKit.txt"]
