"""Install Lab must judge confidence-masked 5x exports, not permissive calls."""

from __future__ import annotations

import gzip
import hashlib
import shutil
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from tests.fixture_cache_paths import shared_basetemp_cache
from tests.htslib_helpers import needs_tools
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock

if TYPE_CHECKING:
    from scripts.installlab.oracle import Oracle

pytestmark = needs_tools("bcftools")
LAB_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts" / "installlab"
STEM = "HG00096.hg19-mini"
_TEMPLATE_FILES: tuple[tuple[str, str], ...] = (
    ("dataset", f"{STEM}.vcf.gz"),
    ("workload/microarray", f"{STEM}_combined.vcf.gz"),
    ("workload/microarray", f"{STEM}_CombinedKit.txt"),
    ("workload/microarray", f"{STEM}_CombinedKit_reasons.tsv"),
    ("workload/microarray", f"{STEM}_23andMe_V5.zip"),
)


@pytest.fixture(scope="session")
def _oracle_caches() -> Iterator[
    tuple[
        dict[bytes, tuple[str, ...]],
        dict[tuple[str, str, tuple[str, ...], bytes], str],
    ]
]:
    kit_lines_cache: dict[bytes, tuple[str, ...]] = {}
    bcftools_query_cache: dict[tuple[str, str, tuple[str, ...], bytes], str] = {}
    try:
        yield kit_lines_cache, bcftools_query_cache
    finally:
        kit_lines_cache.clear()
        bcftools_query_cache.clear()


def _build_template(root: Path) -> None:
    dataset = root / "dataset"
    dataset.mkdir(parents=True, exist_ok=True)
    output = root / "workload" / "microarray"
    output.mkdir(parents=True, exist_ok=True)
    header = (
        "##fileformat=VCFv4.2\n##contig=<ID=20,length=1600>\n"
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Quality">\n'
        '##FILTER=<ID=LowQual,Description="Filtered">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"
    )
    truth, calls, kit, reasons = [], [], [], []
    for pos in range(1, 1601):
        alt, gt, dp, gq, filtered = "G", "0/1", "5", "40", "PASS"
        genotype, reason = "--", "low_dp"
        if pos == 1:
            dp, genotype, reason = "12", "AG", "called"
        elif pos == 2:
            alt, gt, dp, gq = ".", "0/0", "12", "."
            genotype, reason = "AA", "called"
        elif pos == 3:
            dp, gq, reason = "12", "1", "low_gq"
        elif pos == 4:
            dp, filtered, reason = "12", "LowQual", "filtered"
        elif pos == 5:
            dp, gq, reason = "12", ".", "missing_gq"
        elif pos == 6:
            dp, reason = ".", "missing_dp"
        truth.append(f"20\t{pos}\trs{pos}\tA\tG\t60\tPASS\t.\tGT\t{gt}\n")
        calls.append(
            f"20\t{pos}\trs{pos}\tA\t{alt}\t60\t{filtered}\t.\tGT:DP:GQ\t{gt}:{dp}:{gq}\n"
        )
        kit.append(f"rs{pos}\t20\t{pos}\t{genotype}\n")
        reasons.append(f"rs{pos}\t20\t{pos}\t{genotype}\t{reason}\n")
    with gzip.open(dataset / f"{STEM}.vcf.gz", "wt", encoding="utf-8") as stream:
        stream.write(header + "".join(truth))
    with gzip.open(
        output / f"{STEM}_combined.vcf.gz", "wt", encoding="utf-8"
    ) as stream:
        stream.write(header + "".join(calls))
    (output / f"{STEM}_CombinedKit.txt").write_text(
        "# RSID\tCHROM\tPOS\tRESULT\n" + "".join(kit), encoding="utf-8"
    )
    (output / f"{STEM}_CombinedKit_reasons.tsv").write_text(
        "# RSID\tCHROM\tPOS\tRESULT\tCALL_REASON\n" + "".join(reasons), encoding="utf-8"
    )
    # `microarray` zips each vendor file: <stem>_23andMe_V5.zip holds the .txt.
    with zipfile.ZipFile(
        output / f"{STEM}_23andMe_V5.zip", "w", zipfile.ZIP_DEFLATED
    ) as archive:
        archive.writestr(
            f"{STEM}_23andMe_V5.txt",
            "# rsid\tchromosome\tposition\tgenotype\n" + "rs0\t20\t0\t--\n" * 600_001,
        )


def _ensure_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "lab-microarray-oracle")
    cache_dir.mkdir(parents=True, exist_ok=True)
    ready = cache_dir / ".complete"
    if not ready.is_file():
        with build_lock(str(cache_dir / ".lock")):
            if not ready.is_file():
                _build_template(cache_dir)
                ready.write_text("ok", encoding="utf-8")
    return cache_dir


@pytest.fixture
def export(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    _oracle_caches: tuple[
        dict[bytes, tuple[str, ...]],
        dict[tuple[str, str, tuple[str, ...], bytes], str],
    ],
) -> tuple[Oracle, Path, Path]:
    monkeypatch.syspath_prepend(str(LAB_SCRIPTS))
    import scripts.installlab.oracle as oracle_mod
    from scripts.installlab.oracle import Oracle

    kit_lines_cache, bcftools_query_cache = _oracle_caches
    real_kit_lines = oracle_mod.kit_lines

    tool = get_tool_path("bcftools")
    assert tool is not None
    template = _ensure_template(tmp_path_factory)

    dataset = tmp_path / "dataset"
    dataset.mkdir()
    output = tmp_path / "workload" / "microarray"
    output.mkdir(parents=True)
    for rel_dir, filename in _TEMPLATE_FILES:
        shutil.copy2(template / rel_dir / filename, tmp_path / rel_dir / filename)

    current = Oracle(tmp_path, "nonce", {"bcftools": tool})
    real_run_tool = Oracle.run_tool

    def _cached_run_tool(tool_name: str, *args: str) -> str:
        if tool_name == "bcftools" and len(args) >= 2 and args[0] == "query":
            target = Path(args[-1])
            if target.is_file():
                key = (
                    tool,
                    tool_name,
                    tuple(args[:-1]),
                    hashlib.sha256(target.read_bytes()).digest(),
                )
                cached = bcftools_query_cache.get(key)
                if cached is None:
                    cached = real_run_tool(current, tool_name, *args)
                    bcftools_query_cache[key] = cached
                return cached
        return real_run_tool(current, tool_name, *args)

    def _cached_kit_lines(path: Path) -> tuple[str, ...]:
        digest = hashlib.sha256(path.read_bytes()).digest()
        cached = kit_lines_cache.get(digest)
        if cached is None:
            cached = tuple(real_kit_lines(path))
            kit_lines_cache[digest] = cached
        return cached

    monkeypatch.setattr(current, "run_tool", _cached_run_tool)
    monkeypatch.setattr(oracle_mod, "kit_lines", _cached_kit_lines)
    return current, dataset, output


def test_918_five_x_no_calls_are_not_genotype_disagreements(
    export: tuple[Oracle, Path, Path],
) -> None:
    current, dataset, _ = export
    current._microarray(dataset)
    check = current.checks[-1]
    assert check.ok
    assert "2/2 callable" in check.detail
    assert "1598/1600 no-calls" in check.detail


@pytest.mark.parametrize(
    "corruption",
    [
        "weak_call",
        "all_no_calls",
        "wrong_reason",
        "duplicate_weak",
        "wrong_weak_reason",
        "missing_weak_reason",
        "duplicate_reason",
        "duplicate_correct_reason",
    ],
)
def test_918_oracle_rejects_confidence_policy_drift(
    export: tuple[Oracle, Path, Path], corruption: str
) -> None:
    current, dataset, output = export
    kit = output / f"{STEM}_CombinedKit.txt"
    reasons = output / f"{STEM}_CombinedKit_reasons.tsv"
    if corruption == "weak_call":
        kit.write_text(
            kit.read_text(encoding="utf-8").replace("rs7\t20\t7\t--", "rs7\t20\t7\tAG"),
            encoding="utf-8",
        )
        reasons.write_text(
            reasons.read_text(encoding="utf-8").replace(
                "rs7\t20\t7\t--\tlow_dp", "rs7\t20\t7\tAG\tcalled"
            ),
            encoding="utf-8",
        )
    elif corruption == "all_no_calls":
        kit.write_text(
            kit.read_text(encoding="utf-8")
            .replace("\tAG\n", "\t--\n")
            .replace("\tAA\n", "\t--\n"),
            encoding="utf-8",
        )
    elif corruption == "wrong_reason":
        reasons.write_text(
            reasons.read_text(encoding="utf-8").replace(
                "rs1\t20\t1\tAG\tcalled", "rs1\t20\t1\tAG\tlow_dp"
            ),
            encoding="utf-8",
        )
    elif corruption == "duplicate_weak":
        kit.write_text(
            kit.read_text(encoding="utf-8") + "rs7\t20\t7\t--\n", encoding="utf-8"
        )
    elif corruption == "duplicate_reason":
        reasons.write_text(
            reasons.read_text(encoding="utf-8").replace(
                "rs7\t20\t7\t--\tlow_dp",
                "rs7\t20\t7\t--\tlow_gq\nrs7\t20\t7\t--\tlow_dp",
            ),
            encoding="utf-8",
        )
    elif corruption == "duplicate_correct_reason":
        reasons.write_text(
            reasons.read_text(encoding="utf-8") + "rs7\t20\t7\t--\tlow_dp\n",
            encoding="utf-8",
        )
    else:
        replacement = "low_gq" if corruption == "wrong_weak_reason" else ""
        reasons.write_text(
            reasons.read_text(encoding="utf-8").replace(
                "rs7\t20\t7\t--\tlow_dp", f"rs7\t20\t7\t--\t{replacement}"
            ),
            encoding="utf-8",
        )
    current._microarray(dataset)
    assert not current.checks[-1].ok


def test_918_callable_genotypes_still_require_independent_truth_agreement(
    export: tuple[Oracle, Path, Path],
) -> None:
    current, dataset, _ = export
    truth = dataset / f"{STEM}.vcf.gz"
    with gzip.open(truth, "rt", encoding="utf-8") as stream:
        content = stream.read()
    with gzip.open(truth, "wt", encoding="utf-8") as stream:
        stream.write(
            content.replace(
                "20\t1\trs1\tA\tG\t60\tPASS\t.\tGT\t0/1",
                "20\t1\trs1\tA\tG\t60\tPASS\t.\tGT\t1/1",
            )
        )
    current._microarray(dataset)
    assert not current.checks[-1].ok
