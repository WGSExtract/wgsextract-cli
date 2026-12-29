"""`wgsextract ref` index/count-ns/verify/library commands on tiny references."""

import gzip
import hashlib
import io
import json
import logging
import os
import random
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import zipfile
from argparse import Namespace
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import (
    needs_tools,
    write_fasta,
)
from tests.http_server import serving
from tests.prepared_data import cacheable_tool
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_pipeline_helpers import fast_bgzip, fast_bgzip_index
from wgsextract_cli import api
from wgsextract_cli.api import (
    DataCheckParams,
    DataGetParams,
    DataRemoveParams,
    RefCheckParams,
    RefGetParams,
    RefIndexParams,
    RefListParams,
    RefRemoveParams,
)
from wgsextract_cli.commands.ref import core_commands
from wgsextract_cli.commands.ref import genomes as ref_genomes
from wgsextract_cli.core import (
    annotation_resources,
    bwa_mem2,
    config,
    constants,
    gnomad_af,
    pharmgkb,
    process_registry,
)
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.alignment import memory as alignment_memory
from wgsextract_cli.core.annotation_resources import (
    ALPHAMISSENSE_URLS,
    CLINVAR_URLS,
    GNOMAD_URLS,
    REVEL_URLS,
    SPLICEAI_URLS,
)
from wgsextract_cli.core.bigwig_resources import GERP_URLS, PHYLOP_URLS
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.gene_map import GENE_MAP_URLS
from wgsextract_cli.core.ref_library import catalog as ref_catalog
from wgsextract_cli.core.ref_library import remote_sizes
from wgsextract_cli.core.ref_library.assets import (
    read_fai_lengths,
    reference_dict_path,
    sequence_signature,
)
from wgsextract_cli.core.utils import UsageError, run_command
from wgsextract_cli.main import main

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")


class _FastPollTime:
    """Module-local ``time`` proxy that caps poll sleeps without touching stdlib."""

    @staticmethod
    def sleep(seconds: float) -> None:
        time.sleep(min(seconds, 0.002))

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


@pytest.fixture(autouse=True)
def _fast_ref_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_registry, "time", _FastPollTime())


def _resolve_tool_exe(tool_name: str) -> Path | None:
    configured = get_tool_path(tool_name)
    if not configured or not cacheable_tool(configured):
        return None
    try:
        return Path(configured).resolve()
    except OSError:
        return None


def _resolve_cmd_exe(exe: str) -> Path | None:
    located = (
        exe if os.sep in exe or (os.altsep and os.altsep in exe) else shutil.which(exe)
    )
    if not located:
        return None
    try:
        return Path(located).resolve()
    except OSError:
        return None


@pytest.fixture(autouse=True)
def _fast_htslib_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    htslib_exes = {
        exe
        for exe in (_resolve_tool_exe("bcftools"), _resolve_tool_exe("tabix"))
        if exe is not None
    }
    if not htslib_exes:
        return

    orig_spawn = process_registry.ProcessRegistry.spawn
    real_terminate_trees = process_registry.terminate_trees
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

    def _safe_terminate_trees(processes: Any) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate_trees(real)

    def _guarded_spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Any,
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        if not kwargs.get("shell") and isinstance(cmd, (list, tuple)) and len(cmd) >= 2:
            cmd_list = [str(part) for part in cmd]
            exe = cmd_list[0]
            if kwargs.get("env") is not None and not os.path.isabs(exe):
                return orig_spawn(self, name, cmd, factory=factory, **kwargs)
            if cmd_list[1:] != ["--version"]:
                resolved = _resolve_cmd_exe(exe)
                if resolved in htslib_exes:
                    return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return orig_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate_trees)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


def _bgzipped_fasta(tmp_path: Path, seqs: dict[str, str], name="ref.fa") -> Path:
    out = tmp_path / f"{name}.gz"
    fast_bgzip(out, "".join(f">{n}\n{s}\n" for n, s in seqs.items()))
    return out


def _random_seqs() -> dict[str, str]:
    rng = random.Random(3)
    return {
        "chr1": "".join(rng.choice("ACGT") for _ in range(3000)),
        "chr2": "".join(rng.choice("ACGT") for _ in range(1200)),
    }


# --- ref index ---------------------------------------------------------------


@needs_tools("samtools", "bgzip", "bwa")
def test_index_builds_fai_dict_and_bwa_index(tmp_path):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())

    result = api.ref.index(RefIndexParams(ref=ref, aligner="bwa"))

    assert read_fai_lengths(ref) == {"chr1": 3000, "chr2": 1200}
    indexes = {Path(o.path).name for o in result.outputs if o.role == "reference_index"}
    assert {"ref.dict", "ref.fa.gz.fai", "ref.fa.gz.bwt"} <= indexes
    assert (tmp_path / "ref.fa.gz.gzi").is_file()
    sq = [
        line.split("\t")[1:3]
        for line in (tmp_path / "ref.dict").read_text(encoding="utf-8").splitlines()
        if line.startswith("@SQ")
    ]
    assert sq == [["SN:chr1", "LN:3000"], ["SN:chr2", "LN:1200"]]
    for suffix in (".amb", ".ann", ".bwt", ".pac", ".sa"):
        assert (tmp_path / f"ref.fa.gz{suffix}").stat().st_size > 0
    assert not bwa_mem2.has_index(str(ref))


@needs_tools("samtools", "bgzip", "bwa")
def test_reindex_bgz_creates_canonical_dictionary_beside_legacy(tmp_path):
    ref = _bgzipped_fasta(tmp_path, _random_seqs()).rename(tmp_path / "ref.fa.bgz")
    legacy = Path(f"{ref}.dict")
    run_command(["samtools", "dict", str(ref), "-o", str(legacy)])
    previous = legacy.read_bytes()
    canonical = tmp_path / "ref.dict"
    assert not canonical.exists()

    result = api.ref.index(RefIndexParams(ref=ref, aligner="bwa"))

    assert canonical.is_file()
    assert legacy.read_bytes() == previous
    assert canonical in {Path(output.path) for output in result.outputs}
    assert read_fai_lengths(ref) == {"chr1": 3000, "chr2": 1200}


@needs_tools("samtools", "bgzip", "bwa-mem2")
def test_index_with_bwa_mem2_builds_its_index_not_bwas(tmp_path, monkeypatch):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())
    monkeypatch.setattr(bwa_mem2, "download_file", pytest.fail)

    api.ref.index(RefIndexParams(ref=ref, aligner="bwa-mem2"))

    assert (tmp_path / "ref.dict").is_file()
    assert bwa_mem2.has_index(str(ref))
    assert not (tmp_path / "ref.fa.gz.sa").exists()  # bwa's index wasn't built


@needs_tools("samtools", "bgzip", "bwa-mem2")
def test_index_bwa_mem2_without_memory_fails_after_the_fai_and_dict(
    tmp_path, monkeypatch
):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())
    monkeypatch.setattr(alignment_memory, "total_memory", lambda: 0)

    with pytest.raises(api.CommandFailed, match="Indexing failed: .*--aligner bwa"):
        api.ref.index(RefIndexParams(ref=ref, aligner="bwa-mem2"))

    assert (tmp_path / "ref.fa.gz.fai").is_file()
    assert (tmp_path / "ref.dict").is_file()
    assert not bwa_mem2.has_index(str(ref))


@needs_tools("samtools", "bwa")
def test_index_of_plain_gzip_fasta_reports_the_samtools_failure(tmp_path):
    ref = tmp_path / "ref.fa.gz"
    with gzip.open(ref, "wt", encoding="utf-8") as f:  # fmt: skip  # gzip, not bgzip: samtools can't index it
        f.write(">chr1\nACGTACGT\n")

    with pytest.raises(api.CommandFailed, match="Indexing failed"):
        api.ref.index(RefIndexParams(ref=ref, aligner="bwa"))
    assert not (tmp_path / "ref.fa.gz.bwt").exists()


@needs_tools("samtools", "bwa")
@pytest.mark.parametrize(
    ("ref", "message"), [(None, "--ref is required"), ("nope.fa", "file not found")]
)
def test_index_needs_an_existing_ref(tmp_path, ref, message):
    ref = ref and tmp_path / ref
    with pytest.raises(api.CommandFailed, match=message):
        api.ref.index(RefIndexParams(ref=ref))


# --- ref check --count-ns ----------------------------------------------------


@needs_tools("bgzip")
def test_count_ns_counts_known_runs_beside_the_fasta(tmp_path, caplog):
    # chr1: a 400 bp N run (>300 bp) and a 3 bp one; chr2 has none.
    chr1 = "N" * 400 + "ACGT" * 50 + "NNN" + "ACGT" * 50
    ref = _bgzipped_fasta(tmp_path, {"chr1": chr1, "chr2": "ACGT" * 10})
    outdir = tmp_path / "configured-output"

    with caplog.at_level(logging.INFO):
        core_commands.cmd_check(
            # A configured output_directory, not --outdir, must not move the files.
            Namespace(
                ref=str(ref), count_ns=True, outdir=str(outdir), _explicit_dests=set()
            )
        )

    assert not outdir.exists()
    rows = (tmp_path / "ref_ncnt.csv").read_text(encoding="utf-8").splitlines()
    assert rows[2].split("\t")[:3] == ["chr1", "803", "403"]
    assert rows[3].split("\t")[:3] == ["chr2", "40", "0"]
    assert rows[-1].split("\t")[:3] == ["2", "843", "403"]
    assert (tmp_path / "ref_nbin.csv").is_file()
    assert "2 sequences, 843 bp, 403 N (47.81%) in 1 runs >300 bp" in caplog.text


def test_count_ns_on_a_corrupt_fasta_suggests_outdir(tmp_path):
    ref = tmp_path / "ref.fa.gz"
    ref.write_bytes(b"not gzip at all")
    with pytest.raises(api.CommandFailed, match="N-counting failed: .*Pass --outdir"):
        api.ref.check(RefCheckParams(ref=ref, count_ns=True))


def test_check_rejects_outdir_without_count_ns(tmp_path):
    with pytest.raises(UsageError, match="--outdir only applies with --count-ns"):
        RefCheckParams(ref=tmp_path / "ref.fa", outdir=tmp_path / "out")


def test_index_validates_dense_sa_compatibility(tmp_path):
    fasta = tmp_path / "ref.fa"
    with pytest.raises(UsageError, match="--interval requires --dense-sa"):
        RefIndexParams(ref=fasta, interval=8)
    with pytest.raises(UsageError, match="--dense-sa only applies with --aligner bwa"):
        RefIndexParams(ref=fasta, dense_sa=True, aligner="bwa-mem2")
    with pytest.raises(UsageError, match="can't be used with --catalog-only"):
        RefListParams(ref=fasta, dense_sa=True, catalog_only=True)
    with pytest.raises(UsageError, match="can't be used with GENOME"):
        RefRemoveParams(ref=fasta, dense_sa=True, genome="hs38")
    with pytest.raises(UsageError, match="Set genome"):
        RefRemoveParams(ref=fasta)


# --- ref check ---------------------------------------------------------------


@needs_tools("samtools", "bgzip")
def test_verify_passes_an_indexed_bgzipped_fasta(tmp_path, caplog):
    seqs = _random_seqs()
    ref = _bgzipped_fasta(tmp_path, seqs)
    run_command(["samtools", "faidx", str(ref)])
    run_command(["samtools", "dict", str(ref), "-o", str(tmp_path / "ref.dict")])

    with caplog.at_level(logging.INFO):
        api.ref.check(RefCheckParams(ref=ref))

    signature = sequence_signature({n: len(s) for n, s in seqs.items()})
    assert f"Sequence dictionary signature: {signature}" in caplog.text
    assert "Reference ref.fa.gz appears to be valid." in caplog.text
    assert "No sequence dictionary" not in caplog.text


@needs_tools("samtools", "bgzip")
def test_verify_fails_a_truncated_gzip(tmp_path):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())
    data = ref.read_bytes()
    ref.write_bytes(data[: len(data) // 2])
    with pytest.raises(api.CommandFailed, match="Gzip integrity check failed"):
        api.ref.check(RefCheckParams(ref=ref))


@needs_tools("samtools")
def test_verify_indexes_a_plain_fasta_and_warns_without_a_dict(tmp_path, caplog):
    ref = tmp_path / "ref.fa"
    ref.write_text(">chrM\nACGTNNACGT\n", encoding="utf-8")

    with caplog.at_level(logging.INFO):
        api.ref.check(RefCheckParams(ref=ref))

    assert read_fai_lengths(ref) == {"chrM": 10}
    assert "Gzip" not in caplog.text
    assert f"No sequence dictionary {tmp_path / 'ref.dict'}" in caplog.text


@needs_tools("samtools")
@pytest.mark.parametrize(
    "fai",
    [
        "chr1\t40\t100000\t40\t41\n",  # points past the end of the FASTA
        "chr9\t40\t6\t40\t41\n",  # another file's contig, still fetchable
    ],
)
def test_verify_fails_a_stale_fai(tmp_path, fai):
    ref = write_fasta(tmp_path / "ref.fa", {"chr1": "ACGT" * 10})
    Path(f"{ref}.fai").write_text(fai, encoding="utf-8")
    with pytest.raises(api.CommandFailed, match="ref.fa.fai doesn't match ref.fa"):
        api.ref.check(RefCheckParams(ref=ref))
    assert Path(f"{ref}.fai").read_text(encoding='utf-8') == fai  # fmt: skip  # left for the user to remove
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


@needs_tools("samtools", "bgzip")
def test_verify_fails_a_gzi_from_another_file(tmp_path):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())
    other = _bgzipped_fasta(tmp_path, {"chr1": "ACGT" * 50000}, name="other.fa")
    run_command(["samtools", "faidx", str(ref)])
    run_command(["samtools", "faidx", str(other)])
    Path(f"{other}.gzi").replace(f"{ref}.gzi")
    with pytest.raises(api.CommandFailed, match="ref.fa.gz.gzi doesn't match"):
        api.ref.check(RefCheckParams(ref=ref))


@needs_tools("samtools", "bgzip")
def test_verify_writes_a_missing_index_and_fails_a_stale_dict(tmp_path):
    ref = _bgzipped_fasta(tmp_path, _random_seqs())
    (tmp_path / "ref.dict").write_text(
        "@HD\tVN:1.0\n@SQ\tSN:chr1\tLN:3000\n@SQ\tSN:chr2\tLN:999\n", encoding="utf-8"
    )
    with pytest.raises(api.CommandFailed, match="ref.dict doesn't match"):
        api.ref.check(RefCheckParams(ref=ref))
    assert read_fai_lengths(ref) == {"chr1": 3000, "chr2": 1200}
    assert Path(f"{ref}.gzi").is_file()


@needs_tools("samtools")
def test_verify_resolves_a_library_dir_and_matches_the_catalog(
    tmp_path, monkeypatch, caplog
):
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    ref = write_fasta(genomes / "hg38.fa", {"chr1": "ACGT" * 10})
    signature = sequence_signature({"chr1": 40})
    monkeypatch.setattr(
        core_commands,
        "get_available_genomes",
        lambda: [{"final": "hg38.fa", "md5": signature}],
    )

    with caplog.at_level(logging.INFO):
        api.ref.check(RefCheckParams(ref=tmp_path))

    assert f"Verifying integrity of {ref}..." in caplog.text
    assert "Sequence dictionary signature: OK" in caplog.text


@needs_tools("samtools")
def test_verify_needs_an_existing_reference(tmp_path):
    with pytest.raises(api.CommandFailed, match="--ref is required"):
        api.ref.check(RefCheckParams(ref=None))
    with pytest.raises(api.CommandFailed, match="Reference file not found"):
        api.ref.check(RefCheckParams(ref=tmp_path / "missing.fa.gz"))


# --- ref list ------------------------------------------------------------------

GENOMES = [
    {"code": "hg38", "final": "hg38.fa.gz", "label": "hg38 (YSEQ)"},
    {"code": "hs37d5", "final": "hs37d5.fa.gz", "label": "hs37d5 (Dante)"},
    {"code": "T2Tv20", "final": "chm13v2.0.fa.gz", "label": "T2T_v2.0"},
    {"code": "Dog", "final": "UU_Cfam_GSD_1.0.fna.gz", "label": "Dog GSD"},
    {"code": "Cat", "final": "F.catus_Fca126_mat1.0.fna.gz", "label": "Cat Fca126"},
]


@pytest.fixture
def genomes(monkeypatch):
    for module in (core_commands, ref_genomes, ref_catalog):
        monkeypatch.setattr(module, "get_available_genomes", lambda: GENOMES)
    return GENOMES


def _rows(output: str) -> dict[str, list[str]]:
    """Library listing rows keyed by their genome/resource label."""
    rows: dict[str, list[str]] = {}
    for line in output.splitlines():
        if line[:3].strip().isdigit():
            label = line[22:54].strip()
            fields = [line[5:21], line[55:65], line[66:80], line[81:91], line[92:]]
        else:
            label = line[:54].strip()
            if not label or label.startswith(("-", "REFERENCE ", "(", "#", "Install ")):
                continue
            fields = [line[55:65], line[66:80]]
        fields = [f.strip() for f in fields]
        while fields and not fields[-1]:
            fields.pop()
        if label and fields:
            rows[label] = fields
    return rows


def _fake_library(root: Path) -> Path:
    gdir, ref_dir = root / "genomes", root / "downloads"
    gdir.mkdir(parents=True)
    ref_dir.mkdir()
    (gdir / "hg38.fa.gz").write_bytes(b"x" * 2 * 1024 * 1024)
    (gdir / "hg38.fa.gz.fai").write_text("chr1\t1\n", encoding="utf-8")
    for name in ("hg38.fa.gz.gzi", "hg38_ncnt.csv", "UU_Cfam_GSD_1.0_ncnt.csv"):
        (gdir / name).touch()
    (gdir / "hs37d5.fa.gz.partial").write_bytes(b"x")
    (gdir / "chm13v2.0.fa.gz").write_bytes(b"x")
    (root / "vep" / "homo_sapiens" / "113_GRCh38").mkdir(parents=True)
    (root / "vep" / "canis_lupus_familiaris").mkdir(parents=True)
    for name in ("genes_hg19.tsv", "genes_hg38.tsv", "clinvar_hg38.vcf.gz"):
        (ref_dir / name).write_text("", encoding="utf-8")
    (ref_dir / "phylop_hg19.bw").write_text("", encoding="utf-8")
    (ref_dir / "gnomad_hg38.vcf.bgz").write_text("", encoding="utf-8")
    return root


def test_library_list_reports_genome_status_and_resources(tmp_path, genomes, capsys):
    _fake_library(tmp_path)

    core_commands.cmd_list(Namespace(ref=str(tmp_path)))

    out = capsys.readouterr().out
    assert f"REFERENCE LIBRARY: {tmp_path}" in out
    rows = _rows(out)
    assert rows["hg38 (YSEQ)"] == [
        "hg38",
        "hg38h",
        "installed",
        "2.0 MiB",
        "N-counts, VEP-GRCh38",
    ]
    assert rows["hs37d5 (Dante)"] == [
        "hs37d5",
        "1K37g",
        "incomplete",
        "1 B",
        "N-counts",
    ]  # no VEP
    assert rows["T2T_v2.0"] == [
        "T2Tv20",
        "T2T CHM13",
        "unindexed",
        "1 B",
        "N-counts",
    ]
    assert rows["Dog GSD"] == ["Dog", "", "not installed", "", "VEP-Cache"]
    assert rows["Cat Fca126"] == [
        "Cat",
        "",
        "not installed",
    ]  # only the dog's VEP cache is there
    assert rows["Gene Maps (GRCh37 / GRCh38)"] == ["", "installed"]
    assert rows["ClinVar (GRCh38)"] == ["", "installed"]
    assert rows["ClinVar (GRCh37)"] == ["", "not installed"]
    assert rows["PhyloP (GRCh37)"] == ["", "installed"]
    assert rows["gnomAD (GRCh38)"] == ["", "installed"]
    assert rows["gnomAD (GRCh37)"] == ["", "not installed"]
    assert rows["REVEL (GRCh38)"] == ["", "not installed"]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_issue_947_api_library_list_gives_the_listing_as_details_and_text(
    tmp_path, genomes, capsys, newline
):
    # #478: a FASTA in the genomes folder names that library.
    lib = _fake_library(tmp_path / "lib")
    index = lib / "genomes" / "hg38.fa.gz.fai"
    index.write_text("chr1\t1\n", encoding="utf-8", newline=newline)

    result = api.ref.list(RefListParams(ref=lib / "genomes" / "hg38.fa.gz"))

    assert capsys.readouterr().out == ""
    details = result.details
    assert details["library"] == str(lib)
    by_code = {g["code"]: g for g in details["genomes"]}
    assert details["genomes_dir"] == str(lib / "genomes")
    assert {k: v for k, v in by_code["hg38"].items() if k != "removal_token"} == {
        "code": "hg38",
        "tag": "hg38h",
        "label": "hg38 (YSEQ)",
        "source": None,
        "file": "hg38.fa.gz",
        "url": None,
        "terms": None,
        "description": "",
        "sn_count": None,
        "build": "hg38",
        "status": "installed",
        "size_bytes": 2 * 1024 * 1024 + len(index.read_bytes()),
        "size": "2.0 MiB",
        "remote_bytes": None,
        "n_counts": True,
        "y_par_masked": None,
        "vep_cache": True,
        "indexes": ["FASTA (partial)"],
        "needed_by": [],
    }
    # #825: a partial download's bytes count, so the GUI can show progress.
    assert by_code["hs37d5"]["size_bytes"] == 1
    assert (by_code["hs37d5"]["status"], by_code["hs37d5"]["vep_cache"]) == (
        "incomplete",
        False,
    )
    # The dog's N counts don't count while the genome is missing.
    assert (by_code["Dog"]["n_counts"], by_code["Dog"]["vep_cache"]) == (False, True)
    assert by_code["Cat"]["vep_cache"] is False
    assert details["resources"] == {
        "gene_maps": True,
        "hg19": {"clinvar": False, "revel": False, "phylop": True, "gnomad": False},
        "hg38": {"clinvar": True, "revel": False, "phylop": False, "gnomad": True},
    }
    rows = _rows(result.text)
    assert rows["hg38 (YSEQ)"] == [
        "hg38",
        "hg38h",
        "installed",
        "2.0 MiB",
        "N-counts, VEP-GRCh38",
    ]
    assert rows["Gene Maps (GRCh37 / GRCh38)"] == ["", "installed"]


def test_api_library_list_expands_home(tmp_path, genomes, monkeypatch):
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    _fake_library(tmp_path / "lib")

    result = api.ref.list(RefListParams(ref=Path("~/lib")))

    assert result.details["library"] == str(tmp_path / "lib")
    assert {g["code"]: g["status"] for g in result.details["genomes"]}["hg38"] == (
        "installed"
    )


def test_library_list_defaults_to_the_configured_fastas_library(
    tmp_path, genomes, monkeypatch
):
    # As before #478: config reference_fasta's library comes before
    # reference_library.
    from wgsextract_cli.core.config import settings

    lib = _fake_library(tmp_path / "lib")
    other = tmp_path / "other" / "genomes"
    other.mkdir(parents=True)
    (other / "hg38.fa.gz").write_bytes(b"x")
    monkeypatch.setitem(settings, "reference_library", str(lib))
    monkeypatch.setitem(settings, "reference_fasta", str(other / "hg38.fa.gz"))

    result = api.ref.list(RefListParams())

    assert result.details["library"] == str(other.parent)
    assert f"REFERENCE LIBRARY: {other.parent}" in result.text
    assert _rows(result.text)["hg38 (YSEQ)"] == [
        "hg38",
        "hg38h",
        "unindexed",
        "1 B",
        "N-counts",
    ]


@contextmanager
def _ftp_serving(sizes: dict[str, int]) -> Iterator[str]:
    """An anonymous FTP server that answers SIZE for ``sizes``' paths."""

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.wfile.write(b"220 ready\r\n")
            for line in self.rfile:
                command, _, arg = line.decode().strip().partition(" ")
                command = command.upper()
                replies = {"USER": "331 ok", "PASS": "230 ok", "TYPE": "200 ok"}
                reply = replies.get(command, "221 bye" if command == "QUIT" else "502")
                if command == "SIZE":
                    reply = f"213 {sizes[arg]}" if arg in sizes else "550 none"
                self.wfile.write(f"{reply}\r\n".encode())
                if command == "QUIT":
                    return

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    try:
        yield f"ftp://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _catalog(monkeypatch, urls: dict[str, str]) -> None:
    genomes = [
        {"code": code, "source": "Test", "final": f"{code}.fa.gz", "url": url,
         "label": code}
        for code, url in urls.items()
    ]  # fmt: skip
    monkeypatch.setattr(core_commands, "get_available_genomes", lambda: genomes)


def _remote_bytes(result) -> dict[str, int | None]:
    return {g["code"]: g["remote_bytes"] for g in result.details["genomes"]}


def test_library_list_looks_up_download_sizes_once_and_reports_them_offline(
    tmp_path, monkeypatch
):
    # #825: the GUI's catalog script probed download sizes (HTTP HEAD, FTP
    # SIZE) and cached them in the library; ref list does now.
    with (
        serving(data=None, files={"a.fa.gz": b"x" * 1000}) as http,
        _ftp_serving({"/pub/b.fa.gz": 4321}) as ftp,
    ):
        _catalog(
            monkeypatch,
            {
                "a": http.url_for("a.fa.gz"),
                "b": f"{ftp}/pub/b.fa.gz",
                "gone": http.url_for("gone.fa.gz"),
            },
        )
        params = RefListParams(ref=tmp_path, remote_sizes=True)
        sizes = _remote_bytes(api.ref.list(params))
        assert sizes == {"a": 1000, "b": 4321, "gone": None}
        asked = len(http.requests)
        assert _remote_bytes(api.ref.list(params)) == sizes
        assert len(http.requests) == asked + 1  # only the unknown size again

    offline = api.ref.list(RefListParams(ref=tmp_path))
    assert _remote_bytes(offline) == sizes
    assert _rows(offline.text)["a"] == ["a", "", "not installed", "~1000 B"]


def test_download_sizes_give_up_on_a_server_that_never_answers(tmp_path, monkeypatch):
    # #825: a stalled network must not stall the listing or cache a guess.
    monkeypatch.setattr(remote_sizes, "PROBE_TIMEOUT", 0.05)
    monkeypatch.setattr(remote_sizes, "BUDGET_SECONDS", 0.15)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        _catalog(monkeypatch, {"a": f"http://127.0.0.1:{port}/a.fa.gz"})
        start = time.monotonic()
        result = api.ref.list(RefListParams(ref=tmp_path, remote_sizes=True))
        assert time.monotonic() - start < 3
    assert _remote_bytes(result) == {"a": None}
    assert not (tmp_path / remote_sizes.CACHE_FILE).exists()


def test_download_size_lookup_does_not_hold_up_the_process_exit(tmp_path):
    # PR #938 review: probes outlived the budget on pool threads that the
    # interpreter joins at exit, so the CLI ran on for each probe's timeout.
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from wgsextract_cli.core.ref_library import remote_sizes as r\n"
        "r.PROBE_TIMEOUT, r.BUDGET_SECONDS = 30, 0.1\n"
        "print(r.refresh_sizes(Path(sys.argv[1]), [sys.argv[2]]))\n"
    )
    with socket.create_server(("127.0.0.1", 0)) as silent:
        url = f"http://127.0.0.1:{silent.getsockname()[1]}/a.fa.gz"
        start = time.monotonic()
        done = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path), url],
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        elapsed = time.monotonic() - start
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "{}"
    assert elapsed < 10


def test_ref_list_remote_sizes_flag(tmp_path, monkeypatch, capsys):
    with serving(data=None, files={"a.fa.gz": b"x" * 10}) as http:
        _catalog(monkeypatch, {"a": http.url_for("a.fa.gz")})
        main(["--json", "ref", "list", "--remote-sizes", "--ref", str(tmp_path)])
    details = json.loads(capsys.readouterr().out)["details"]
    assert [g["remote_bytes"] for g in details["genomes"]] == [10]


# --- ref get -------------------------------------------------------------------
# Genomes, gene maps and ClinVar install for real from a local HTTP server; only
# the catalogue and the resource URLs are pointed at it.

needs_library_tools = needs_tools(
    "curl", "samtools", "bcftools", "tabix", "bgzip", "htsfile"
)

TINY = {"chr1": "ACGT" * 60 + "N" * 20, "chr2": "GATTACA" * 30}
TINY_LENGTHS = {name: len(seq) for name, seq in TINY.items()}
# The mirrors serve plain gzip; an install recompresses it to BGZF.
TINY_FA_GZ = gzip.compress("".join(f">{n}\n{s}\n" for n, s in TINY.items()).encode())


@pytest.fixture
def server(monkeypatch):
    """Serves server.files; any other path is a 404. Downloads take the one
    non-terminal path even under `pytest -s`, so request counts are stable."""
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    with serving(None) as srv:
        yield srv


@pytest.fixture
def catalog(monkeypatch):
    entries: list[dict[str, str]] = []
    for module in (core_commands, ref_genomes, ref_catalog):
        monkeypatch.setattr(module, "get_available_genomes", lambda: entries)
    return entries


def _genome(server, code, path=None, data=TINY_FA_GZ, final=None):
    """A catalogue entry for the tiny genome, served at path (404 if data is None)."""
    path = path or f"{code}/{code}.fa.gz"
    if data is not None:
        server.files[path] = data
    return {
        "code": code,
        "source": "local",
        "final": final or f"{code}.fa.gz",
        "label": f"{code} (local)",
        "url": server.url_for(path),
        "description": path,
        "md5": sequence_signature(TINY_LENGTHS),
    }


def _install(lib, choice):
    api.ref.get(RefGetParams(ref=lib, genome=choice))


def _assert_installed(lib, final):
    fasta = lib / "genomes" / final
    assert read_fai_lengths(fasta) == TINY_LENGTHS
    assert Path(f"{fasta}.gzi").is_file()  # recompressed to BGZF
    assert Path(reference_dict_path(fasta)).is_file()


def _files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in directory.glob("[!.]*")}


@needs_library_tools
@pytest.mark.parametrize("choice", ["TINY", "2"])
def test_library_install_by_code_or_number(tmp_path, server, catalog, choice, capsys):
    catalog += [_genome(server, "other"), _genome(server, "tiny")]
    lib = tmp_path / "new-library"

    _install(lib, choice)

    _assert_installed(lib, "tiny.fa.gz")
    assert server.paths == ["tiny/tiny.fa.gz"]
    capsys.readouterr()
    core_commands.cmd_list(Namespace(ref=str(lib)))
    rows = _rows(capsys.readouterr().out)
    assert rows["tiny (local)"][2] == "installed"
    assert rows["other (local)"] == ["other", "", "not installed"]


@needs_library_tools
@pytest.mark.parametrize("choice", ["nope", "0", "3"])
def test_library_install_rejects_unknown_genomes(tmp_path, server, catalog, choice):
    catalog += [_genome(server, "tiny"), _genome(server, "other")]
    with pytest.raises(api.CommandFailed, match=f"Genome '{choice}' not found"):
        _install(tmp_path, choice)
    assert server.requests == []
    assert not (tmp_path / "genomes").exists()


@needs_library_tools
def test_a_genome_unlike_its_catalog_entry_is_not_left_installed(
    tmp_path, server, catalog
):
    """A mirror serving another build or patch level fails its signature check."""
    catalog.append(_genome(server, "tiny") | {"md5": "0" * 32})

    with pytest.raises(api.CommandFailed, match="Failed to install genome tiny.fa.gz"):
        _install(tmp_path, "tiny")

    assert _files(tmp_path / "genomes") == {}


@needs_library_tools
def test_library_install_falls_back_to_the_next_mirror(
    tmp_path, server, catalog, caplog
):
    catalog += [
        _genome(server, "hs38", "down/hs38.fa.gz", data=None),
        _genome(server, "hs38", "wrong/hs38.fa.gz", data=gzip.compress(b">x\nAC\n")),
        _genome(server, "hs38", "good/hs38.fa.gz"),
        _genome(server, "hs38", "spare/hs38.fa.gz"),
    ]
    with caplog.at_level(logging.WARNING):
        _install(tmp_path / "lib", "hs38")

    _assert_installed(tmp_path / "lib", "hs38.fa.gz")
    assert "Trying the next mirror: good/hs38.fa.gz" in caplog.text
    assert "spare/hs38.fa.gz" not in server.paths

    for entry in catalog:
        server.files.pop(entry["description"], None)
    with pytest.raises(api.CommandFailed, match="hs38.fa.gz from any of its 4 mirrors"):
        _install(tmp_path / "empty", "hs38")


@needs_library_tools
@pytest.mark.parametrize("pinned", ["match", "mismatch"])
def test_issue_701_a_pinned_mirror_is_used_only_when_its_sha256_matches(
    tmp_path, server, catalog, pinned
):
    """Our GitHub copy comes first and is pinned by SHA-256 in the catalog; a
    copy that doesn't match is not installed, and the original source is."""
    sha256 = hashlib.sha256(TINY_FA_GZ).hexdigest()
    catalog += [
        _genome(server, "hs38", "github/hs38.fa.gz")
        | {"sha256": sha256 if pinned == "match" else "0" * 64},
        _genome(server, "hs38", "origin/hs38.fa.gz"),
    ]

    _install(tmp_path, "hs38")

    _assert_installed(tmp_path, "hs38.fa.gz")
    used = ["github/hs38.fa.gz"] if pinned == "match" else ["origin/hs38.fa.gz"]
    assert [p for p in server.paths if p.endswith(".fa.gz")][-1:] == used


@needs_library_tools
def test_a_later_mirror_replaces_a_corrupt_installed_genome(tmp_path, server, catalog):
    """The first mirror only re-indexes an installed genome; when that fails,
    the next one downloads it afresh rather than re-indexing the same file."""
    catalog += [
        _genome(server, "hs38", "first/hs38.fa.gz"),
        _genome(server, "hs38", "second/hs38.fa.gz"),
    ]
    genomes = tmp_path / "genomes"
    genomes.mkdir()
    (genomes / "hs38.fa.gz").write_bytes(TINY_FA_GZ[: len(TINY_FA_GZ) // 2])
    (genomes / "hs38.fa.gz.fai").write_text("chr1\t260\t6\t260\t261\n", encoding="utf-8")  # fmt: skip

    _install(tmp_path, "hs38")

    _assert_installed(tmp_path, "hs38.fa.gz")
    assert server.paths == ["second/hs38.fa.gz"]


def test_ref_get_validates_genome_and_url_modes(tmp_path):
    with pytest.raises(UsageError, match="Give a catalog genome code or --url"):
        RefGetParams(ref=tmp_path)
    with pytest.raises(UsageError, match="not both"):
        RefGetParams(
            genome="hs38",
            url="https://example.org/a.fa.gz",
            out=tmp_path / "a.fa.gz",
        )
    with pytest.raises(UsageError, match="--out is required with --url"):
        RefGetParams(url="https://example.org/a.fa.gz")
    with pytest.raises(UsageError, match="--out requires --url"):
        RefGetParams(genome="hs38", out=tmp_path / "a.fa.gz")


# --- ref remove -----------------------------------------------------------------
# #825: the app's delete button runs `ref remove` instead of its own script.


def _delete(lib: Path, genome: str, capsys) -> dict:
    main(["--json", "ref", "remove", genome, "--ref", str(lib)])
    return json.loads(capsys.readouterr().out)


@needs_tools("curl", "samtools", "bcftools", "tabix", "bgzip", "htsfile", "bwa")
def test_issue_825_library_delete_removes_a_genome_and_what_was_made_from_it(
    tmp_path, server, catalog, capsys
):
    catalog += [_genome(server, "tiny"), _genome(server, "other")]
    lib = tmp_path / "lib"
    _install(lib, "tiny")
    _install(lib, "other")
    genomes = lib / "genomes"
    fasta = genomes / "tiny.fa.gz"
    api.ref.index(RefIndexParams(ref=fasta, aligner="bwa"))
    Path(f"{fasta}.wgse-sa16").write_bytes(b"dense")
    kept = {"reference_ncounts.tsv", "manifests"}
    kept |= {p.name for p in genomes.glob("other*")}
    source_bytes = sum(p.stat().st_size for p in (lib / "manifests/downloads/tiny.fa.gz").rglob("*.download.json"))  # fmt: skip
    made = {
        p.name: p.stat().st_size
        for p in (*genomes.iterdir(), *(genomes / "manifests").glob("tiny*"))
        if p.name not in kept and not p.name.endswith(".guard")
    }
    capsys.readouterr()

    result = _delete(lib, "TINY", capsys)

    assert result["status"] == "ok"
    assert {p.name for p in genomes.glob("[!.]*")} == kept
    details = result["details"]
    assert details["deleted"][0] == str(fasta)
    assert {Path(p).name for p in details["deleted"]} == set(made)
    assert details["bytes_freed"] == sum(made.values()) + source_bytes
    assert _delete(lib, "tiny.fa.gz", capsys)["details"]["deleted"] == []


@pytest.mark.parametrize("name", ["../hg38.fa.gz", "genomes/hg38.fa.gz", "ABS", "x"])
def test_issue_825_library_delete_takes_only_catalog_genomes(
    tmp_path, genomes, capsys, name
):
    lib = _fake_library(tmp_path / "lib")
    before = _files(lib / "genomes")
    if name == "ABS":
        name = str(lib / "genomes" / "hg38.fa.gz")

    with pytest.raises(SystemExit) as exit_info:
        main(["ref", "remove", name, "--ref", str(lib)])

    assert exit_info.value.code == 2
    assert "not a catalog genome" in capsys.readouterr().err
    assert _files(lib / "genomes") == before


def test_issue_825_library_delete_unlinks_a_link_not_what_it_points_to(
    tmp_path, genomes, capsys
):
    lib = _fake_library(tmp_path / "lib")
    elsewhere = tmp_path / "elsewhere" / "hs37d5.fa.gz"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"genome")
    (lib / "genomes" / "hs37d5.fa.gz").symlink_to(elsewhere)

    details = _delete(lib, "hs37d5", capsys)["details"]

    assert sorted(Path(p).name for p in details["deleted"]) == [
        "hs37d5.fa.gz",
        "hs37d5.fa.gz.partial",
    ]
    assert elsewhere.read_bytes() == b"genome"


def test_issue_825_library_delete_refuses_a_folder_among_the_genomes_files(
    tmp_path, genomes
):
    lib = _fake_library(tmp_path / "lib")
    (lib / "genomes" / "hg38.fa.gz.bwt").mkdir()
    before = sorted(p.name for p in (lib / "genomes").iterdir())

    result = api.ref.remove(RefRemoveParams(ref=lib, genome="hg38"), check=False)

    assert result.status == "failed" and "is a folder" in result.error.message
    assert sorted(p.name for p in (lib / "genomes").iterdir()) == before


def test_issue_825_library_delete_waits_for_no_index_build(tmp_path, genomes):
    lib = _fake_library(tmp_path / "lib")
    fasta = lib / "genomes" / "hg38.fa.gz"
    params = RefRemoveParams(ref=lib, genome="hg38.fa.gz")

    with build_lock(f"{fasta}.bwa-index.lock"):
        result = api.ref.remove(params, check=False)
    assert result.status == "failed" and "Another run" in result.error.message
    assert fasta.exists()

    # A lock its run left behind when it died doesn't stop the delete.
    Path(f"{fasta}.dense-sa.lock").write_text(
        json.dumps({"pid": 2**22 + 1, "created": 0, "host": socket.gethostname()}), encoding='utf-8'
    )  # fmt: skip
    result = api.ref.remove(params)
    assert not fasta.exists()
    assert sorted(p.name for p in (lib / "genomes").iterdir()) == [
        "UU_Cfam_GSD_1.0_ncnt.csv",
        "chm13v2.0.fa.gz",
        "hg38_ncnt.csv",
        "hs37d5.fa.gz.partial",
    ]


# --- data get gene-map / resource downloads / bootstrap -------------------------

REFGENE_GZ = gzip.compress(
    b"0\tNM_007294\tchr17\t-\t43044294\t43125364\t0\t0\t0\t0\t0\t0\tBRCA1\tcmpl\tcmpl\t0,\n"
)


@pytest.fixture
def ucsc(monkeypatch, server):
    for build in GENE_MAP_URLS:
        server.files[f"{build}/refGene.txt.gz"] = REFGENE_GZ
        monkeypatch.setitem(
            GENE_MAP_URLS, build, server.url_for(f"{build}/refGene.txt.gz")
        )
    return server


def _gene_maps(lib: Path) -> list[str]:
    return sorted(p.name for p in (lib / "downloads").glob("genes_*.tsv"))


def test_gene_map_command_installs_and_deletes_both_builds(tmp_path, ucsc, capsys):
    # PR #458 review: the success message went to stdout through the API too.
    api.data.get(DataGetParams(dataset="gene-map", ref=tmp_path))
    assert capsys.readouterr().out == ""
    assert _gene_maps(tmp_path) == ["genes_hg19.tsv", "genes_hg38.tsv"]
    assert "BRCA1\tchr17\t43044295\t43125364" in (
        tmp_path / "downloads" / "genes_hg38.tsv"
    ).read_text(encoding="utf-8")

    main(["data", "remove", "gene-map", "--ref", str(tmp_path)])
    assert "Successfully deleted Gene Maps." in capsys.readouterr().out
    assert _gene_maps(tmp_path) == []


def test_a_fasta_ref_names_the_library_above_its_genomes_folder(tmp_path, ucsc):
    # PR #458 review: `--ref <library>/genomes/hg38.fa` (the configured
    # reference) treated the FASTA itself as the library folder.
    fasta = tmp_path / "genomes" / "hg38.fa"
    fasta.parent.mkdir()
    fasta.write_text(">chr1\nA\n", encoding="utf-8")
    api.data.get(DataGetParams(dataset="gene-map", ref=fasta))
    assert _gene_maps(tmp_path) == ["genes_hg19.tsv", "genes_hg38.tsv"]


def test_gene_map_command_reports_failures(tmp_path, ucsc):
    del ucsc.files["hg19/refGene.txt.gz"]
    with pytest.raises(
        api.CommandFailed, match="Gene Map download cancelled or failed"
    ):
        api.data.get(DataGetParams(dataset="gene-map", ref=tmp_path))

    (tmp_path / "downloads" / "genes_hg19.tsv").mkdir()  # can't be unlinked
    with pytest.raises(api.CommandFailed, match="Failed to delete Gene Maps"):
        api.data.remove(DataRemoveParams(dataset="gene-map", ref=tmp_path))


VCF = (
    "##fileformat=VCFv4.2\n##contig=<ID=1,length=1000>\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t100\t12345\tA\tG\t.\t.\tCLNSIG=Pathogenic\n"
)
REVEL_TSV = "#Chr\tStart\tEnd\tRef\tAlt\tREVEL\n1\t100\t100\tA\tG\t0.5\n"
ALPHAMISSENSE_TSV = (
    "#CHROM\tPOS\tREF\tALT\tgenome\tuniprot_id\ttranscript_id\tprotein_variant\t"
    "am_pathogenicity\tam_class\n"
    "1\t100\tA\tG\thg38\tP1\tT1\tV1A\t0.9\tlikely_pathogenic\n"
)


def _bgzf(tmp_path: Path, text: str, index: bool) -> dict[str, bytes]:
    """A BGZF VCF as served, and with index its published .tbi."""
    vcf = tmp_path / "served.vcf"
    vcf.write_text(text, encoding="utf-8")
    served = Path(fast_bgzip_index(vcf))
    files = {"": served.read_bytes()}
    if index:
        files[".tbi"] = Path(f"{served}.tbi").read_bytes()
    return files


def _resource(name: str, **fields):
    return api.data.get(DataGetParams(dataset=name, **fields))


@needs_tools("bgzip", "tabix", "bcftools")
@pytest.mark.parametrize(
    ("command", "extra", "urls", "dest", "payload"),
    [
        ("clinvar", {}, CLINVAR_URLS, "clinvar_{}.vcf.gz", "vcf-gzip"),
        ("revel", {}, REVEL_URLS, "revel_{}.tsv.gz", REVEL_TSV),
        (
            "alphamissense",
            {},
            ALPHAMISSENSE_URLS,
            "alphamissense_{}.tsv.gz",
            ALPHAMISSENSE_TSV,
        ),
        ("spliceai", {}, SPLICEAI_URLS, "spliceai_{}.vcf.gz", "vcf-indexed"),
        (
            "gnomad",
            {"release": "2.1.1"},
            GNOMAD_URLS,
            "gnomad_{}.vcf.bgz",
            "vcf-bgzf",
        ),
    ],
    ids=["clinvar", "revel", "alphamissense", "spliceai", "gnomad-2.1.1"],
)
def test_resource_commands_install_indexed_files(
    tmp_path, monkeypatch, server, command, extra, urls, dest, payload
):
    if payload == "vcf-gzip":
        files = {"": gzip.compress(VCF.encode())}
    elif payload.startswith("vcf-"):
        files = _bgzf(tmp_path, VCF, index=payload == "vcf-indexed")
    else:
        files = {"": gzip.compress(payload.encode())}
    builds = [build for build, url in urls.items() if url]  # SpliceAI hg19: manual
    resources = (CLINVAR_URLS, REVEL_URLS, ALPHAMISSENSE_URLS, SPLICEAI_URLS)
    for other in (*resources, GNOMAD_URLS):
        for build, url in other.items():
            if url:  # Any other resource is a 404, never the real network.
                monkeypatch.setitem(other, build, server.url_for("unserved"))
    monkeypatch.setattr(gnomad_af, "GNOMAD_V4_URL", server.url_for("{contig}"))
    for build in builds:
        for suffix, data in files.items():
            server.files[f"{build}/source{suffix}"] = data
        monkeypatch.setitem(urls, build, server.url_for(f"{build}/source"))
    lib = tmp_path / "library"

    if command == "gnomad":
        with pytest.raises(api.CommandFailed, match="missing"):
            api.data.check(DataCheckParams(dataset="gnomad", ref=lib))
        assert not server.requests

    _resource(command, ref=lib, **extra)

    tabix = get_tool_path("tabix")
    for build in builds:
        path = str(lib / "downloads" / dest.format(build))
        listed = run_command([tabix, "-l", path], capture_output=True).stdout
        assert listed.split() == ["1"]


@needs_tools("bgzip", "tabix", "bcftools")
def test_pharmgkb_command_builds_its_table(tmp_path, monkeypatch, server):
    def archive(member: str, text: str) -> bytes:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as zf:
            zf.writestr(member, text)
        return data.getvalue()

    server.files["clinical.zip"] = archive(
        "clinical_annotations.tsv",
        "Clinical Annotation ID\tVariant/Haplotypes\tGene\tLevel of Evidence\t"
        "Phenotype Category\tDrug(s)\n1\trs200\tVKORC1\t1A\tDosage\twarfarin\n",
    )
    server.files["variants.zip"] = archive(
        "variants.tsv",
        "Variant ID\tVariant Name\tGene IDs\tGene Symbols\tLocation\tSynonyms\n"
        "PA1\trs200\tPA8\tVKORC1\tNC_000016.10:31096368\t"
        "NC_000016.10:g.31096368C>T\n",
    )
    monkeypatch.setattr(pharmgkb, "CLINICAL_URL", server.url_for("clinical.zip"))
    monkeypatch.setattr(pharmgkb, "VARIANTS_URL", server.url_for("variants.zip"))

    api.data.get(DataGetParams(dataset="pharmgkb", ref=tmp_path))

    with gzip.open(tmp_path / "downloads" / "pharmgkb_hg38.tsv.gz", "rt", encoding="utf-8") as f:  # fmt: skip
        assert "chr16\t31096368\tC\tT\trs200|VKORC1|1A|Dosage|warfarin" in f.read()


@needs_tools("bgzip", "tabix")
def test_resource_download_failure_names_the_resource(tmp_path, monkeypatch, server):
    for build in CLINVAR_URLS:
        monkeypatch.setitem(CLINVAR_URLS, build, server.url_for(build))
    with pytest.raises(api.CommandFailed, match="ClinVar setup failed"):
        api.data.get(DataGetParams(dataset="clinvar", ref=tmp_path))


def _cadd_hg19() -> list[str]:
    return [
        f"{name}_hg19.tsv.gz{ext}"
        for name in ("cadd", "cadd_indel")
        for ext in ("", ".tbi")
    ]


@pytest.mark.parametrize(
    ("command", "extra", "installed"),
    [
        ("phylop", {"build": "hg19"}, ["phylop_hg19.bw"]),
        ("gerp", {"build": "hg19"}, ["gerp_hg19.bw"]),
        ("cadd", {"build": "hg19"}, _cadd_hg19()),
    ],
    ids=["phylop", "gerp", "cadd"],
)
def test_installed_resources_are_found_for_the_requested_build_or_release(
    tmp_path, monkeypatch, server, command, extra, installed
):
    """These are already in the library; anything else would be fetched, and
    fail, from the empty server."""
    from types import SimpleNamespace

    from wgsextract_cli.api import _platform_support
    from wgsextract_cli.core.ref_library.download_manifest import manifest_path

    monkeypatch.setattr(_platform_support, "sys", SimpleNamespace(platform="linux"))
    for urls in (PHYLOP_URLS, GERP_URLS, GNOMAD_URLS):
        for build in urls:
            monkeypatch.setitem(urls, build, server.url_for(build))
    monkeypatch.setattr(annotation_resources, "CADD_BASE_URL", server.base)
    (tmp_path / "downloads").mkdir()
    for file in installed:
        target = tmp_path / "downloads" / file
        if target.suffix == ".bw":
            # A completed install has valid track bytes and its integrity receipt;
            # reusing it must not require pyBigWig or fetch another build.
            content = (
                Path(__file__).parent / "fixtures/viewer_tracks/coverage.bw"
            ).read_bytes()
            target.write_bytes(content)
            url = (PHYLOP_URLS if command == "phylop" else GERP_URLS)[extra["build"]]
            manifest_path(target).write_text(
                json.dumps(
                    {
                        "verification": "trust-on-first-use",
                        "url_sha256": hashlib.sha256(url.encode("utf-8")).hexdigest(),
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "size": len(content),
                        "etag": None,
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
        else:
            target.write_bytes(b"installed")

    _resource(command, ref=tmp_path, **extra)

    assert server.requests == []


def test_failed_bootstrap_does_not_save_the_library(tmp_path, monkeypatch, server):
    monkeypatch.setattr(constants, "BOOTSTRAP_URL", server.url_for("bootstrap.tar.gz"))
    reflib = tmp_path / "library"

    with pytest.raises(api.CommandFailed, match="bootstrap failed"):
        api.data.get(DataGetParams(dataset="bootstrap", ref=reflib))

    assert len(server.gets()) == 3  # retried
    config.reload_settings()
    assert not config.settings.get("reference_library")
    assert not (reflib / constants.BOOTSTRAP_FILENAME).exists()


def test_library_list_finds_the_build_of_a_genome_from_its_signature(
    tmp_path, monkeypatch, capsys
):
    """human_g1k_v37's name has no build in it; its catalog signature does."""
    g1k = {
        "code": "hs37-",
        "final": "human_g1k_v37.fasta.gz",
        "label": "human_g1k_v37",
        "md5": "88b5f4bbaaec4a097b3aa160bf776093",
    }
    monkeypatch.setattr(core_commands, "get_available_genomes", lambda: [g1k])
    (tmp_path / "genomes").mkdir()
    (tmp_path / "genomes" / g1k["final"]).write_bytes(b"x" * 30_000)
    (tmp_path / "vep" / "homo_sapiens" / "113_GRCh37").mkdir(parents=True)

    core_commands.cmd_list(Namespace(ref=str(tmp_path)))

    row = _rows(capsys.readouterr().out)["human_g1k_v37"]
    assert row == ["hs37-", "1K37g", "unindexed", "29.3 KiB", "N-counts, VEP-GRCh37"]


def test_library_list_collapses_mirrors_and_flags_missing_folder(
    tmp_path, monkeypatch, capsys
):
    from wgsextract_cli.core.pixi_tools import _join_command

    catalog_entries = [
        {"code": "hg38", "final": "hg38.fa.gz", "label": "hg38 (Primary)"},
        {"code": "hg38", "final": "hg38.fa.gz", "label": "hg38 (Mirror)"},
        {"code": "T2Tv20", "final": "chm13v2.0.fa.gz", "label": "T2T_v2.0"},
    ]
    monkeypatch.setattr(core_commands, "get_available_genomes", lambda: catalog_entries)
    missing_lib = tmp_path / "reference library"
    core_commands.cmd_list(Namespace(ref=str(missing_lib)))
    out = capsys.readouterr().out
    assert "this folder does not exist yet" in out
    install = f"wgsextract ref get <CODE> {_join_command(['--ref', str(missing_lib)])}"
    assert f"Install a genome with: {install}" in out
    assert "Use the CODE or # column to select a genome." in out
    rows = _rows(out)
    assert "hg38 (Mirror)" not in rows
    assert rows["hg38 (Primary)"] == ["hg38", "hg38h", "not installed", "", "2 mirrors"]
    assert rows["T2T_v2.0"] == ["T2Tv20", "T2T CHM13", "not installed"]


def test_ref_list_catalog_does_not_report_unchecked_genomes_as_missing(
    monkeypatch, capsys
):
    genome = {"code": "hs38", "final": "hs38.fa.gz", "label": "hs38"}
    monkeypatch.setattr(core_commands, "get_available_genomes", lambda: [genome])

    core_commands.cmd_list(Namespace(catalog_only=True))

    out = capsys.readouterr().out
    assert "REFERENCE CATALOG (local status not checked)" in out
    assert _rows(out)["hs38"][2] == "not checked"
    assert "Install a genome with: wgsextract ref get <CODE>\n" in out


def test_check_dict_matches_rejects_duplicate_contigs(tmp_path):
    ref = tmp_path / "ref.fa"
    ref.write_text(">chr1\n" + "A" * 100 + "\n")
    ref.with_suffix(".dict").write_text("@SQ\tSN:chr1\tLN:99\n@SQ\tSN:chr1\tLN:100\n")
    with pytest.raises(core_commands.WGSExtractError, match="duplicate|repeated"):
        core_commands._check_dict_matches(str(ref), {"chr1": 100})
