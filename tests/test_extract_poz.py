import importlib
import os
import shutil
import sys
import zipfile
from importlib.resources import files
from pathlib import Path

import pytest

from tests.cli_helpers import run_wgsextract
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.tool_version_cache import install_tool_version_cache
from tests.vcf_pipeline_helpers import install_cached_build_parser
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.commands._extract_poz import poz_bed
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError, run_command

try:
    import pysam as _pysam
except ImportError:  # pragma: no cover - Windows/minimal fallback
    _pysam = None


@pytest.fixture(autouse=True)
def _fast_cli_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    install_cached_build_parser(monkeypatch)
    install_tool_version_cache(monkeypatch)


@pytest.fixture(scope="module")
def _poz_bam_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return shared_basetemp_cache(tmp_path_factory, "extract-poz-bams")


def _cached_sam_to_bam(lines: tuple[str, ...], dest: Path, cache_dir: Path) -> str:
    samtools = get_tool_path("samtools")
    if samtools is None:
        return sam_to_bam(list(lines), dest)

    def _build(root: Path) -> None:
        sam_to_bam(list(lines), root / "sample.bam")

    cached = atomic_fixture_cache(
        cache_dir,
        "\n".join(lines).encode("utf-8"),
        source_files=(Path(__file__),),
        tools=(samtools,),
        names=("sample.bam", "sample.bam.bai"),
        build=_build,
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cached / "sample.bam", dest)
    shutil.copy2(cached / "sample.bam.bai", Path(f"{dest}.bai"))
    return str(dest)


def _bam_read_names(bam_path: Path) -> set[str]:
    if _pysam is not None:
        with _pysam.AlignmentFile(str(bam_path), "rb") as alignment:
            return {
                read.query_name
                for read in alignment.fetch(until_eof=True)
                if read.query_name is not None
            }
    records = run_command(["samtools", "view", bam_path], capture_output=True).stdout
    return {row.split("\t")[0] for row in records.splitlines()}


@needs_htslib
@pytest.mark.parametrize(
    "name,length,left,right",
    [
        ("chrY", 57_227_415, 2_781_558, 3_049_958),
        ("Y", 59_373_566, 2_649_599, 2_917_999),
        # #1170 (T2T Poz mask): CHM13v2.0 chrY was refused instead of lifted.
        ("chrY", 62_460_029, 2_458_399, 2_568_761),
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        ["reads", "extract", "--region", "y", "--poz"],
        ["extract", "region", "--target", "y", "--formats", "bam", "--poz"],
    ],
)
def test_poz_keeps_overlapping_reads_not_other_y_or_mt(
    tmp_path, _poz_bam_cache, name, length, left, right, command
):
    lines = [f"@SQ\tSN:{name}\tLN:{length}", "@SQ\tSN:chrM\tLN:16569"]
    for label, pos, cigar, seq in [
        ("before", left, "1M", "A"),
        ("left", left + 1, "1M", "A"),
        ("right", right, "1M", "A"),
        ("after", right + 1, "1M", "A"),
        ("overlap", left, "2M", "AA"),
    ]:
        lines.append(
            f"{label}\t0\t{name}\t{pos}\t60\t{cigar}\t*\t0\t0\t{seq}\t{'I' * len(seq)}"
        )
    lines.append("mito\t0\tchrM\t3500\t60\t1M\t*\t0\t0\tA\tI")
    bam = _cached_sam_to_bam(tuple(lines), tmp_path / "sample.bam", _poz_bam_cache)
    out = tmp_path / "o"
    run_wgsextract(
        *command,
        "--input",
        bam,
        "--outdir",
        str(out),
        "--threads",
        "2",
    )
    output = out / "sample_Y_poz.bam"
    assert _bam_read_names(output) == {
        "left",
        "right",
        "overlap",
    }
    assert (out / "sample_Y_poz.bam.bai").exists()
    assert not (out / "sample_Y.bam").exists()
    assert not list(out.glob(".poz_*"))


@pytest.mark.parametrize(
    "contigs",
    [
        {"chrY": 1000},
        {"chr1": 248_387_328, "chrY": 57_227_415},
        {"chr1": 248_956_422, "chrY": 62_460_029},
    ],
)
def test_poz_rejects_unknown_and_inconsistent_coordinates(tmp_path, contigs):
    with pytest.raises(WGSExtractError, match="GRCh37/hg19"):
        with poz_bed(contigs, "chrY", str(tmp_path)):
            pytest.fail("must not select a BED")


def test_t2t_poz_mask_keeps_most_of_the_lifted_hg38_regions():
    """#1170: the grch38-chm13v2 lift keeps ~11 Mb of sorted, disjoint chrY
    regions."""
    rows = [
        line.split("\t")
        for line in files("wgsextract_cli")
        .joinpath("assets/reference/poz/t2t.bed")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    regions = [(int(start), int(end)) for _, start, end in rows]
    assert {name for name, _, _ in rows} == {"chrY"}
    assert all(0 <= start < end <= 62_460_029 for start, end in regions)
    assert all(a[1] < b[0] for a, b in zip(regions, regions[1:], strict=False))
    assert 10_000_000 < sum(end - start for start, end in regions) < 12_000_000


@needs_htslib
def test_t2t_poz_keeps_independently_lifted_sites_not_t2t_only_sequence(
    tmp_path, _poz_bam_cache
):
    """#1170: pyliftover's grch38-chm13v2 lift of hg38 Poz sites, 0-based, across
    regions and reverse-strand chains, must be kept; the T2T-only TSPY array
    insertion and the X-transposed region must not."""
    kept = {
        2_871_024: 2_547_856,
        8_105_125: 7_761_126,
        12_866_956: 13_775_229,
        20_941_141: 21_816_375,
        22_241_853: 23_180_083,  # reverse-strand chain
        22_233_000: 23_189_043,  # reverse-strand chain
        22_288_352: 23_133_597,  # reverse-strand chain
        26_538_352: 27_350_292,
    }
    dropped = {"tspy_insertion": 9_300_000, "x_transposed": 4_000_000}
    sites = {f"hg38_{hg38}": t2t for hg38, t2t in kept.items()} | dropped
    lines = (
        "@SQ\tSN:chrY\tLN:62460029",
        *(
            f"{name}\t0\tchrY\t{pos + 1}\t60\t1M\t*\t0\t0\tA\tI"
            for name, pos in sorted(sites.items(), key=lambda item: item[1])
        ),
    )
    bam = _cached_sam_to_bam(lines, tmp_path / "sample.bam", _poz_bam_cache)
    out = tmp_path / "o"
    run_wgsextract(
        "reads",
        "extract",
        "--region",
        "y",
        "--poz",
        "--input",
        bam,
        "--outdir",
        str(out),
    )
    assert _bam_read_names(out / "sample_Y_poz.bam") == {
        f"hg38_{hg38}" for hg38 in kept
    }


def test_poz_resources_work_when_package_is_zip_imported(tmp_path):
    repo_root = Path(__file__).resolve().parents[1]
    source = repo_root / "src" / "wgsextract_cli"
    archive = tmp_path / "package.zip"
    entries = (
        source / "__init__.py",
        source / "commands" / "__init__.py",
        source / "commands" / "_extract_poz.py",
        *sorted(source.glob("assets/reference/poz/*")),
    )
    with zipfile.ZipFile(archive, "w") as bundle:
        for path in entries:
            bundle.write(path, path.relative_to(source.parent).as_posix())

    archive_str = str(archive)
    target_names = (
        "wgsextract_cli",
        "wgsextract_cli.commands",
        "wgsextract_cli.commands._extract_poz",
    )
    saved_sys_path = list(sys.path)
    before_keys = set(sys.modules)
    saved_modules = {
        name: sys.modules.pop(name) for name in target_names if name in sys.modules
    }
    try:
        sys.path.insert(0, archive_str)
        importlib.invalidate_caches()
        module = importlib.import_module("wgsextract_cli.commands._extract_poz")
        assert "package.zip" in (module.__file__ or "")
        assert "package.zip" in str(module._BEDS)
        with module.poz_bed({"Y": 57227415}, "Y", str(tmp_path)) as bed:
            assert Path(bed).read_text(encoding="utf-8").startswith("Y\t")
    finally:
        sys.path[:] = saved_sys_path
        for name in list(sys.modules):
            if name in target_names or name not in before_keys:
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        for key in list(sys.path_importer_cache):
            if (
                key == archive_str
                or key.startswith(archive_str + os.sep)
                or key.startswith(archive_str + "/")
            ):
                sys.path_importer_cache.pop(key, None)
        importlib.invalidate_caches()
