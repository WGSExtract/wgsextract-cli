"""Regression for #1167: CHM13 calls must reach Haplogrep in rCRS coordinates."""

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests import test_lineage_haplogroups as haplogroup_tests
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.haplogrep_helpers import mini_tree as mini_tree
from tests.htslib_helpers import needs_htslib
from tests.session_probe_cache import install_session_probe_cache
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli.commands._lineage.chm13 import has_reference_calls, map_to_rcrs
from wgsextract_cli.core import process_registry, utils
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM_MD5,
    RCRS_MD5,
    pinned_sequences,
)

pytestmark = [needs_htslib, pytest.mark.usefixtures("mini_tree", "reuse_tool_versions")]


@pytest.fixture(autouse=True)
def _fast_lineage_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
    reuse_tool_versions: None,
) -> None:
    del reuse_tool_versions
    real_terminate = process_registry.terminate_trees

    def _safe_terminate_trees(processes: Sequence[Any]) -> None:
        real = [proc for proc in processes if getattr(proc, "pid", 0) > 0]
        if real:
            real_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(utils, "terminate_trees", _safe_terminate_trees)
    install_fast_htslib_queries(monkeypatch)
    haplogroup_tests._intercept_fake_haplogrep.__wrapped__(monkeypatch)
    install_session_probe_cache(
        monkeypatch,
        tmp_path_factory,
        trusted_spawns=(process_registry.ProcessRegistry.spawn,),
    )


@pytest.mark.parametrize("gt", ["0/.", ".|1"])
def test_partial_chm13_genotype_cannot_resolve_rcrs_10208(tmp_path: Path, gt: str):
    vcf = haplogroup_tests._vcf(
        tmp_path / "chm13.vcf.gz",
        {"chrM": 16569},
        f"chrM\t1\t.\t{pinned_sequences()[1][0]}\t.\t50\tPASS\t.\tGT\t0\n"
        f"chrM\t9631\t.\tC\tT\t50\tPASS\t.\tGT\t{gt}\n",
    )
    with pytest.raises(utils.WGSExtractError, match="9631"):
        map_to_rcrs(vcf, "chrM", str(tmp_path / "mapped.vcf.gz"))


@pytest.mark.parametrize(
    ("gt", "site_call"), [("./.", ""), (".|0", "1"), ("./.", "1"), ("0/0", "")]
)
def test_chm13_needs_reference_evidence_and_differing_site(
    tmp_path: Path, gt: str, site_call: str
):
    body = (
        f"chrM\t1\t.\t{pinned_sequences()[1][0]}\t<NON_REF>\t50\tPASS\t.\tGT\t{gt}\n"
        "chrM\t174\t.\tA\tG\t50\tPASS\t.\tGT\t1\n"
    )
    if site_call:
        body += f"chrM\t9631\t.\tC\tT\t50\tPASS\t.\tGT\t{site_call}\n"
    vcf = haplogroup_tests._vcf(tmp_path / "chm13.vcf.gz", {"chrM": 16569}, body)
    assert not has_reference_calls(vcf)


def _grch38_baseline(
    tmp_path_factory: pytest.TempPathFactory, rcrs: str
) -> tuple[int, list[list[str]]]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "lineage-chm13-r41")
    result_path = cache_dir / "grch38_baseline.json"
    if result_path.is_file():
        payload = json.loads(result_path.read_text(encoding="utf-8"))
        return int(payload["exit_code"]), payload["records"]
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(result_path) + ".lock"):
        if result_path.is_file():
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            return int(payload["exit_code"]), payload["records"]
        work = cache_dir / f"baseline.{os.getpid()}"
        work.mkdir(parents=True, exist_ok=True)
        grch38_vcf = haplogroup_tests._vcf(
            work / "grch38.vcf.gz",
            {},
            f"chrM\t750\t.\t{rcrs[749]}\tG\t50\tPASS\t.\tGT\t1\n"
            "chrM\t10208\t.\tT\tC\t50\tPASS\t.\tGT\t1\n",
            f"##contig=<ID=chrM,length=16569,md5={RCRS_MD5}>\n",
        )
        tool = haplogroup_tests._haplogrep(work)
        baseline = haplogroup_tests._classify(
            grch38_vcf, work / "grch38", haplogrep_path=tool
        )
        grch38_call = haplogroup_tests._haplogrep_call(work)
        tmp_out = result_path.with_name(f".{result_path.name}.{os.getpid()}.tmp")
        try:
            tmp_out.write_text(
                json.dumps(
                    {
                        "exit_code": baseline.exit_code,
                        "records": grch38_call["records"],
                    }
                ),
                encoding="utf-8",
            )
            os.replace(tmp_out, result_path)
        finally:
            tmp_out.unlink(missing_ok=True)
        return baseline.exit_code, grch38_call["records"]


@pytest.mark.parametrize("md5", ["", CHM13_CHRM_MD5])
def test_1167_chm13_vcf_reaches_haplogrep_only_after_rcrs_lifting(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, md5: str
) -> None:
    """Equal-length CHM13 and GRCh38 inputs must classify the same coordinates."""
    rcrs, chm13 = pinned_sequences()
    baseline_exit_code, grch38_records = _grch38_baseline(tmp_path_factory, rcrs)
    chm13_vcf = haplogroup_tests._vcf(
        tmp_path / "chm13.vcf.gz",
        {},
        f"chrM\t174\t.\t{chm13[173]}\tG\t50\tPASS\t.\tGT\t1\n"
        "chrM\t9631\t.\tC\t.\t50\tPASS\t.\tGT\t0\n",
        "##contig=<ID=chrM,length=16569" + (f",md5={md5}" if md5 else "") + ">\n",
    )
    tool = haplogroup_tests._haplogrep(tmp_path)
    lifted = haplogroup_tests._classify(
        chm13_vcf, tmp_path / "chm13", haplogrep_path=tool
    )
    chm13_call = haplogroup_tests._haplogrep_call(tmp_path)
    assert chm13_call["records"] == grch38_records
    assert [row[1] for row in chm13_call["records"]] == ["750", "10208"]
    assert lifted.exit_code == baseline_exit_code == 0
    assert "mapped onto the rCRS" in lifted.details["mt_reference"]
