"""Regressions for equivalent indels, phased MNVs and assertion evidence."""

import csv
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing, suppress
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pytest

from tests.fakes.in_process_cli import run_cli_in_process
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.smoke_utils import state_directory_setting
from tests.tool_version_cache import (
    install_tool_version_cache,
)
from tests.tool_version_cache import (
    reuse_tool_versions as reuse_tool_versions,
)
from tests.vep_pgs_helpers import bgzip_index_fast, shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.api.annotate import (
    AnnotateCaddParams,
    AnnotateClinvarParams,
    cadd,
    clinvar,
)
from wgsextract_cli.commands.annotate.matching import normalized_clinvar_resource
from wgsextract_cli.core import (
    personal_report,
    process_registry,
    variant_table,
)
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import WGSExtractError, run_command

pytestmark = [needs_htslib, pytest.mark.usefixtures("reuse_tool_versions")]
SEQ = "ACAAAAAAGTCCGTACGTACGTACGTACGTACGT"


def _install_guarded_fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install fast_htslib_queries for real bcftools/tabix queries while bypassing
    --version probes and non-htslib tools, and filtering pid <= 0 at terminate_trees."""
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

    allowed_exes: set[Path] = set()
    for tool_name in ("bcftools", "tabix"):
        configured = get_tool_path(tool_name)
        if configured and Path(configured).is_file():
            with suppress(OSError):
                allowed_exes.add(Path(configured).resolve())
    if not allowed_exes:
        return

    real_spawn = process_registry.ProcessRegistry.spawn

    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn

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
        if kwargs.get("env") is not None and not Path(exe).is_absolute():
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        candidate = (
            exe
            if Path(exe).is_absolute() and Path(exe).is_file()
            else shutil.which(exe)
        )
        if not candidate:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        if resolved not in allowed_exes:
            return real_spawn(self, name, cmd, factory=factory, **kwargs)
        return fast_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _guarded_spawn)


@pytest.fixture(autouse=True)
def _fast_htslib_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_guarded_fast_htslib(monkeypatch)


def _clear_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def vcf(
    path: Path,
    rows: list[str],
    *,
    resource: bool = False,
    chrom: str = "1",
    info_headers: tuple[str, ...] = (),
    samples: tuple[str, ...] = ("S",),
) -> Path:
    tags = (
        ("CLNSIG", "CLNDN", "GENEINFO", "CLNREVSTAT", "CLNSIGCONF") if resource else ()
    )
    header = (
        f"##fileformat=VCFv4.2\n##contig=<ID={chrom},length={len(SEQ)}>\n"
        + "".join(h + "\n" for h in info_headers)
        + "".join(
            f'##INFO=<ID={tag},Number=.,Type=String,Description="{tag}">\n'
            for tag in tags
        )
        + "".join(
            f'##FORMAT=<ID={tag},Number={number},Type={kind},Description="{tag}">\n'
            for tag, number, kind in (
                ("GT", "1", "String"),
                ("PS", "1", "Integer"),
                ("DP", "1", "Integer"),
                ("GQ", "1", "Integer"),
                ("AD", "R", "Integer"),
            )
        )
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t"
        + "\t".join(samples)
        + "\n"
    )
    path.write_text(
        header + "".join(chrom + "\t" + "\t".join(r.split()) + "\n" for r in rows),
        encoding="utf-8",
    )
    return path


def annotate(folder: Path, sample: Path, resource: Path, ref: Path) -> Path:
    result = clinvar(
        AnnotateClinvarParams(
            vcf_input=sample, clinvar_file=resource, ref=ref, outdir=folder, threads=1
        ),
        check=False,
    )
    if result.status != "ok":
        raise WGSExtractError(str(result.error))
    return folder / "clinvar_pathogenic.vcf.gz"


def records(path: Path) -> list[list[str]]:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return [
            line.rstrip().split("\t") for line in stream if not line.startswith("#")
        ]


def table(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8") as stream:
        return list(
            csv.DictReader((s for s in stream if not s.startswith("#")), delimiter="\t")
        )


def report(folder: Path) -> dict:
    genes = folder / "genes.tsv"
    genes.write_text("gene\tinheritance\tdisease\nMUTYH\tAR\tMAP\n", encoding="utf-8")
    return personal_report.build_report(folder, gene_list=str(genes))


@pytest.fixture(scope="module")
def _matching_cache_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cache_dir = (
        shared_basetemp_cache(tmp_path_factory, "clinvar-matching") / "xdg-cache"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


@pytest.fixture(autouse=True)
def _share_matching_cache(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    _matching_cache_dir: Path,
) -> None:
    if (
        request.node.name
        == "test_1251_cold_clinvar_build_does_not_leave_a_text_resource"
    ):
        return
    monkeypatch.setenv("XDG_CACHE_HOME", str(_matching_cache_dir))


@pytest.fixture(scope="module")
def _shared_matching_inputs(
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, Path]:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "clinvar-matching")
    root = cache_dir / "inputs"
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"inputs.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    write_fasta(staging / "ref_1.fa", {"1": SEQ})
                    write_fasta(staging / "ref_chr1.fa", {"chr1": SEQ})
                    vcf(
                        staging / "clinvar_mnv_mutyh.vcf",
                        [
                            "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1"
                        ],
                        resource=True,
                    )
                    bgzip_index_fast(
                        vcf(
                            staging / "clinvar_mnv_mutyh_bgz.vcf",
                            [
                                "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1"
                            ],
                            resource=True,
                        )
                    )
                    vcf(
                        staging / "clinvar_del_mutyh.vcf",
                        [
                            "5 VCVdel AA A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1"
                        ],
                        resource=True,
                    )
                    vcf(
                        staging / "clinvar_gap.vcf",
                        ["11 VCVgap CCG ACA . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
                        resource=True,
                    )
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    return {
        "ref_1": root / "ref_1.fa",
        "ref_chr1": root / "ref_chr1.fa",
        "mnv_mutyh": root / "clinvar_mnv_mutyh.vcf",
        "mnv_mutyh_gz": root / "clinvar_mnv_mutyh_bgz.vcf.gz",
        "del_mutyh": root / "clinvar_del_mutyh.vcf",
        "gap": root / "clinvar_gap.vcf",
    }


@pytest.fixture(scope="module")
def _provenance_annotated_vcf(
    tmp_path_factory: pytest.TempPathFactory,
    _shared_matching_inputs: dict[str, Path],
    _matching_cache_dir: Path,
) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "clinvar-matching")
    root = cache_dir / "provenance"
    complete = root / "complete"
    if not complete.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        staging = cache_dir / f"provenance.{os.getpid()}.staging"
        with build_lock(str(root) + ".lock"):
            if not complete.is_file():
                _clear_path(root)
                _clear_path(staging)
                staging.mkdir(parents=True)
                try:
                    ref = _shared_matching_inputs["ref_chr1"]
                    sample = vcf(
                        staging / "sample.vcf",
                        [
                            "2 . CA G 99 PASS . GT 0/1",
                            "6 . AA A 99 PASS . GT 0/1",
                            "11 . C G 99 PASS CSQ=G|missense_variant|benign GT 0/1",
                        ],
                        info_headers=(
                            '##INFO=<ID=CSQ,Number=.,Type=String,Description="Format: Allele|Consequence|CLIN_SIG">',
                        ),
                    )
                    resource = vcf(
                        staging / "clinvar.vcf",
                        ["5 123 AA A . PASS CLNSIG=Benign GT 0/1"],
                        resource=True,
                    )
                    with pytest.MonkeyPatch.context() as mp:
                        mp.setenv("XDG_CACHE_HOME", str(_matching_cache_dir))
                        install_tool_version_cache(mp)
                        _install_guarded_fast_htslib(mp)
                        annotate(staging / "annotated", sample, resource, ref)
                    (staging / "complete").touch()
                    staging.rename(root)
                except BaseException:
                    _clear_path(staging)
                    raise
    return root / "annotated" / "clinvar_annotated.vcf.gz"


@pytest.mark.parametrize("table_format", ["tsv", "parquet"])
def test_1882_clinvar_table_provenance_matches_normalized_ref_alt(
    tmp_path: Path, table_format: str, _provenance_annotated_vcf: Path
) -> None:
    parquet = (
        pytest.importorskip("pyarrow.parquet") if table_format == "parquet" else None
    )
    annotated = _provenance_annotated_vcf
    out = tmp_path / "variants"
    api.vcf.export(
        api.VcfExportParams(input=annotated, outdir=out, table_format=table_format)
    )
    stem = out / "clinvar_annotated_variants"
    columns = [
        "pos",
        "ref",
        "alt",
        "clinvar_significance",
        "clinvar_source",
        "split_multiallelic",
    ]
    expected = [
        (2, "CA", "C", "Benign", "vcf_clinvar_alt", 0),
        (2, "CA", "G", None, None, 0),
        (11, "C", "G", "benign", "vep_csq", 0),
    ]
    with closing(sqlite3.connect(stem.with_suffix(".sqlite"))) as db:
        sqlite_rows = db.execute(
            "SELECT pos, ref, alt, clinvar_significance, clinvar_source, split_multiallelic "
            "FROM variants ORDER BY pos, ref, alt"
        ).fetchall()
    assert sqlite_rows == expected
    if parquet is not None:
        parquet_rows = parquet.read_table(
            stem.with_suffix(".parquet"), columns=columns
        ).to_pylist()
        assert sorted(tuple(row.values()) for row in parquet_rows) == expected
    else:
        tsv_rows = table(stem.with_suffix(".tsv"))
        assert sorted(
            tuple(row[column] for column in columns) for row in tsv_rows
        ) == sorted(
            tuple("" if value is None else str(value) for value in row)
            for row in expected
        )


def test_1882_split_siblings_do_not_claim_scalar_clnsig_as_matched(
    tmp_path: Path,
) -> None:
    source = vcf(
        tmp_path / "sample.vcf",
        [
            "2 . C A,T 99 PASS CLNSIG=Benign;CLNREVSTAT=reviewed_by_expert_panel;"
            "WGSE_CLINVAR_ID=123 GT 1/2"
        ],
        info_headers=tuple(
            f'##INFO=<ID={tag},Number=1,Type=String,Description="{tag}">'
            for tag in ("CLNSIG", "CLNREVSTAT", "WGSE_CLINVAR_ID")
        ),
    )
    split = tmp_path / "split.vcf"
    run_command([
        get_tool_path("bcftools"), "norm", "-m", "-any", "--old-rec-tag",
        "OLD_MULTIALLELIC", "-o", str(split), str(source),
    ])  # fmt: skip
    api.vcf.export(api.VcfExportParams(input=split, outdir=tmp_path))
    assert [
        (
            row["alt"],
            row["clinvar_significance"],
            row["clinvar_source"],
            row["split_multiallelic"],
        )
        for row in table(tmp_path / "split_variants.tsv")
    ] == [("A", "Benign", "info_clnsig", "1"), ("T", "Benign", "info_clnsig", "1")]


def test_1882_atomized_components_do_not_inherit_the_mnv_match(tmp_path: Path) -> None:
    source = vcf(
        tmp_path / "mnv.vcf",
        [
            f"{pos} . {ref} {alt} 99 PASS CLNSIG=Benign;"
            f"CLNREVSTAT=reviewed_by_expert_panel;WGSE_CLINVAR_ID={vid};"
            "WGSE_CLINVAR_GERMLINE=Benign GT 0/1"
            for pos, ref, alt, vid in [(1, "AC", "GT", 123), (11, "C", "T", 456)]
        ],
        info_headers=(
            '##INFO=<ID=CLNSIG,Number=1,Type=String,Description="Significance">',
            '##INFO=<ID=CLNREVSTAT,Number=1,Type=String,Description="Review status">',
            '##INFO=<ID=WGSE_CLINVAR_ID,Number=1,Type=String,Description="Variation ID">',
            '##INFO=<ID=WGSE_CLINVAR_GERMLINE,Number=A,Type=String,Description="Germline">',
        ),
    )
    atomized = tmp_path / "atomized.vcf"
    run_command([
        get_tool_path("bcftools"), "norm", "-a", "--old-rec-tag",
        "OLD_MULTIALLELIC", "-o", str(atomized), str(source),
    ])  # fmt: skip
    api.vcf.export(api.VcfExportParams(input=atomized, outdir=tmp_path))
    assert [
        (row["ref"], row["alt"], row["clinvar_source"], row["split_multiallelic"])
        for row in table(tmp_path / "atomized_variants.tsv")
    ] == [
        ("A", "G", "info_clnsig", "0"),
        ("C", "T", "info_clnsig", "0"),
        ("C", "T", "vcf_clinvar_alt", "0"),
    ]


@pytest.mark.parametrize(
    ("pos", "ref_allele", "alt"), [(3, "AA", "A"), (6, "AA", "A"), (3, "AAA", "AA")]
)
def test_836_equivalent_indels_recover_identical_report_findings(
    tmp_path, pos, ref_allele, alt, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_chr1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [f"{pos} sample {ref_allele} {alt} 99 PASS . GT:DP:GQ:AD 0/1:30:99:15,15"],
    )
    resource = _shared_matching_inputs["del_mutyh"]
    originals = (sample.read_bytes(), resource.read_bytes())
    out = tmp_path / "out"
    result = annotate(out, sample, resource, ref)
    (found,) = records(result)
    assert found[:5] == ["1", "2", "sample", "CA", "C"]
    (call,) = table(out / "clinvar_pathogenic.confidence.tsv")
    origin = json.loads(unquote(call["WGSE_ORIGINAL"]))
    assert (origin["pos"], origin["ref"], origin["alt"], origin["samples"]) == (
        pos,
        ref_allele,
        alt,
        ["0/1:30:99:15,15"],
    )
    (finding,) = report(out)["sections"]["clinvar"]["findings"]
    assert (finding["gene"], finding["variant"]["ref"], finding["variant"]["alt"]) == (
        "MUTYH",
        "CA",
        "C",
    )
    assert (sample.read_bytes(), resource.read_bytes()) == originals


def test_issue_1243_upper_case_compressed_vcfs_are_annotated(
    tmp_path, _shared_matching_inputs
):
    # KIT.VCF.GZ and an upper-case resource were read as plain text and failed.
    ref = _shared_matching_inputs["ref_chr1"]
    plain = vcf(
        tmp_path / "kit.vcf", ["3 sample AA A 99 PASS . GT:DP:GQ:AD 0/1:30:99:15,15"]
    )
    sample = Path(bgzip_index_fast(plain, tmp_path / "KIT.VCF.GZ"))
    plain = vcf(
        tmp_path / "clinvar.vcf",
        ["5 VCVdel AA A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1"],
        resource=True,
    )
    resource = Path(bgzip_index_fast(plain, tmp_path / "CLINVAR.VCF.BGZ"))
    (found,) = records(annotate(tmp_path / "out", sample, resource, ref))
    assert found[:5] == ["1", "2", "sample", "CA", "C"]


@pytest.mark.parametrize("compressed", [False, True])
def test_1926_matching_preserves_utf8_annotations(
    tmp_path: Path, compressed: bool, _shared_matching_inputs: dict[str, Path]
) -> None:
    ref = _shared_matching_inputs["ref_chr1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        ["2 sample C T 99 PASS NOTE=café GT 0/1"],
        chrom="chr1",
        info_headers=('##INFO=<ID=NOTE,Number=1,Type=String,Description="Note">',),
    )
    if compressed:
        sample = Path(bgzip_index_fast(sample))
    work = tmp_path / "work"
    work.mkdir()
    script = """
import sys
from wgsextract_cli.commands.annotate.matching import normalized_inputs

sample, ref, work = sys.argv[1:]
normalized_inputs(sample, "unused.tsv", ref, work, clinical=False)
"""
    run = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            "-c",
            script,
            str(sample),
            str(ref),
            str(work),
        ],
        env=dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0"),
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert run.returncode == 0, run.stderr
    (record,) = records(work / "query.vcf.gz")
    assert "NOTE=café" in record[7].split(";")


def test_1251_cold_clinvar_build_does_not_leave_a_text_resource(
    tmp_path: Path, _shared_matching_inputs: dict[str, Path]
) -> None:
    ref = _shared_matching_inputs["ref_chr1"]
    plain = vcf(
        tmp_path / "clinvar.vcf",
        [
            "5 VCVdel AA A,CC . PASS CLNSIG=Pathogenic;CLNREVSTAT=reviewed_by_expert_panel GT 1/2"
        ],
        resource=True,
    )
    resource = bgzip_index_fast(plain, tmp_path / "clinvar.vcf.gz")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    normalized = Path(normalized_clinvar_resource(resource, str(ref), str(scratch)))
    deletion, substitution = records(normalized)
    assert deletion[:5] == ["chr1", "2", "VCVdel", "CA", "C"]
    assert substitution[:5] == ["chr1", "5", "VCVdel", "AA", "CC"]
    assert all("WGSE_CLINVAR_STARS=3" in row[7] for row in (deletion, substitution))
    assert Path(f"{normalized}.tbi").is_file() or Path(f"{normalized}.csi").is_file()
    assert not list(scratch.glob("*.vcf"))


@pytest.mark.parametrize(
    ("second_gt", "second_ps", "expected"),
    [
        ("0|1", "11", 1),
        ("1|0", "11", 0),
        ("0|1", "12", 0),
        ("0/1", "11", 0),
        ("0|1", ".", 0),
    ],
)
def test_837_phased_snvs_recover_mnv_only_with_cis_phase(
    tmp_path, second_gt, second_ps, expected, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 component1 C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
            f"12 component2 C A 99 PASS . GT:PS:DP:GQ:AD {second_gt}:{second_ps}:30:99:15,15",
        ],
    )
    resource = _shared_matching_inputs["mnv_mutyh"]
    out = tmp_path / "out"
    result = annotate(out, sample, resource, ref)
    found = records(result)
    assert len(found) == expected
    assert len(records(out / "clinvar_annotated.vcf.gz")) == 2 + expected
    if expected:
        assert found[0][3:5] == ["CC", "AA"]
        (call,) = table(out / "clinvar_pathogenic.confidence.tsv")
        components = json.loads(unquote(call["WGSE_MNV_COMPONENTS"]))
        assert [(c["pos"], c["sample"]) for c in components] == [
            (11, "0|1:11:30:99:15,15"),
            (12, "0|1:11:30:99:15,15"),
        ]
        (gene,) = report(out)["sections"]["clinvar"]["genes"]
        assert (gene["heterozygous"], gene["status"]) == (1, "carrier")


def test_2837_clinvar_chain_preserves_composed_mnv_provenance(
    tmp_path: Path, _shared_matching_inputs: dict[str, Path]
) -> None:
    from wgsextract_cli.commands.annotate.annotation_helpers import annotate_vcf
    from wgsextract_cli.commands.annotate.matching import is_query_normalized
    from wgsextract_cli.core.clinical_evidence import COMPONENTS, ORIGIN

    ref = str(_shared_matching_inputs["ref_1"])
    resource = str(_shared_matching_inputs["mnv_mutyh_gz"])
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 component1 C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
            "12 component2 C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
        ],
    )

    def annotate_pass(source: Path, dest: Path) -> None:
        annotate_vcf(
            str(source), resource, "INFO/CLNSIG", str(dest), str(tmp_path),
            "ClinVar", threads=1, reference=ref, compose_mnvs=True,
        )  # fmt: skip

    first = tmp_path / "first.vcf.gz"
    annotate_pass(sample, first)
    (mnv,) = [row for row in records(first) if f"{COMPONENTS}=" in row[7]]
    assert mnv[1:5] == ["11", ".", "CC", "AA"]
    assert f"{ORIGIN}=" not in mnv[7]

    copied = tmp_path / "unmarked.vcf.gz"
    shutil.copyfile(first, copied)
    assert is_query_normalized(str(first), ref)
    assert not is_query_normalized(str(copied), ref)

    reused, fresh = (tmp_path / f"{side}.vcf.gz" for side in ("reused", "fresh"))
    annotate_pass(first, reused)
    annotate_pass(copied, fresh)
    assert records(fresh) == records(reused)


def test_1900_clinvar_and_report_keep_the_selected_participants_mnv(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "family.vcf",
        [
            "11 . C A 99 PASS . GT:PS:DP:GQ:AD 0|0:11:30:99:30,0 0|1:11:30:99:15,15",
            "12 . C A 99 PASS . GT:PS:DP:GQ:AD 0|0:11:30:99:30,0 0|1:11:30:99:15,15",
        ],
        samples=("MOTHER", "CHILD"),
    )
    resource = _shared_matching_inputs["mnv_mutyh_gz"]
    out = tmp_path / "out"
    clinvar(
        AnnotateClinvarParams(
            vcf_input=sample, clinvar_file=resource, ref=ref, outdir=out, sample="CHILD"
        )
    )
    for row in records(out / "clinvar_annotated.vcf.gz"):
        assert row[9].startswith("0|0") and row[10].startswith("0|1")
    (mnv,) = records(out / "clinvar_pathogenic.vcf.gz")
    assert mnv[3:5] == ["CC", "AA"]
    (genotype,) = mnv[9:]
    assert genotype.split(":", 1)[0] == "0|1"
    clinvar(
        AnnotateClinvarParams(
            vcf_input=sample, clinvar_file=resource, ref=ref,
            outdir=out / "annotation", annotation_only=True,
        )
    )  # fmt: skip
    clinvar(
        AnnotateClinvarParams(
            vcf_input=sample, clinvar_file=resource, ref=ref,
            outdir=out / "mother", sample="MOTHER",
        )
    )  # fmt: skip
    genes = out / "genes.tsv"
    genes.write_text("gene\tinheritance\tdisease\nMUTYH\tAR\tMAP\n", encoding="utf-8")
    for name in ("CHILD", "MOTHER"):
        section = personal_report.build_report(
            out, input_file=sample, gene_list=genes, sample=name
        )["sections"]["clinvar"]
        assert section["status"] == "ok"
        assert bool(section["findings"]) == (name == "CHILD")
    (tmp_path / "genome-config.toml").write_text(
        'vcf_sample = "MOTHER"\n', encoding="utf-8"
    )
    singleton = vcf(
        tmp_path / "child.vcf",
        ["11 . C A 99 PASS . GT 0/1"],
        samples=("CHILD",),
    )
    section = personal_report.build_report(
        out,
        input_file=singleton,
        sources=personal_report.sample_sources(out, sample),
        gene_list=genes,
    )["sections"]["clinvar"]
    assert section["findings"]

    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"clinvar_vcf_path = {json.dumps(str(_shared_matching_inputs['mnv_mutyh_gz']))}\n",
        encoding="utf-8",
    )
    complete = tmp_path / "complete"
    args = [
        "--config", str(config), "workflow", "run", "--vcf-inputs",
        str(sample), "--sample", "CHILD", "--ref", str(ref),
        "--outdir", str(complete), "--threads", "1",
    ]  # fmt: skip
    code, stdout, stderr = run_cli_in_process(args)
    assert code == 0, stdout + stderr
    (discovery,) = complete.glob("significant_*.vcf.gz")
    assert [row[3:5] for row in records(discovery)] == [["CC", "AA"]]
    code, stdout, stderr = run_cli_in_process(args)
    assert code == 0, stdout + stderr
    manifest = json.loads(
        (complete / "manifests" / "analyze.manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["metrics"]["steps_run"] == 0


def test_841_review_stars_and_conflicts_survive_table_and_report(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            f"{p} . {r} {a} 99 PASS . GT:DP:GQ:AD 0/1:30:99:15,15"
            for p, r, a in [(11, "C", "A"), (14, "T", "C"), (15, "A", "G")]
        ],
    )
    resource = vcf(
        tmp_path / "clinvar.vcf",
        [
            "11 VCVunsupported C A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595;CLNREVSTAT=no_assertion_criteria_provided GT 0/1",
            "14 VCVexpert T C . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595;CLNREVSTAT=reviewed_by_expert_panel GT 0/1",
            "15 VCVconflict A G . PASS CLNSIG=Conflicting_classifications_of_pathogenicity;CLNDN=MAP;GENEINFO=MUTYH:4595;CLNREVSTAT=criteria_provided,_conflicting_classifications;CLNSIGCONF=Likely_pathogenic_(2)|Uncertain_significance_(1) GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    calls = table(out / "clinvar_pathogenic.confidence.tsv")
    assert [
        (c["WGSE_CLINVAR_ID"], c["WGSE_CLINVAR_STARS"], c["confidence"]) for c in calls
    ] == [("VCVunsupported", "0", "high"), ("VCVexpert", "3", "high")]
    (conflict,) = table(out / "clinvar_conflicts.confidence.tsv")
    assert conflict["CLNSIGCONF"] == "Likely_pathogenic_(2)|Uncertain_significance_(1)"
    with gzip.open(out / "clinvar_annotated.vcf.gz", "rt", encoding="utf-8") as stream:
        lines = list(stream)
    header = variant_table.parse_header(s for s in lines if s.startswith("#"))
    rows = [
        dict(zip(variant_table.COLUMN_NAMES, row, strict=True))
        for row in variant_table.variant_rows(
            (s for s in lines if not s.startswith("#")), header
        )
    ]
    assert [r["clinvar_review_stars"] for r in rows] == [0, 3, 1]
    document = report(out)
    section = document["sections"]["clinvar"]
    assert section["counts"]["carried"] == 2
    assert section["counts"]["conflicts_for_review"] == 1
    assert [
        (
            f["variant"]["clinical_evidence"]["id"],
            f["variant"]["clinical_evidence"]["stars"],
        )
        for f in section["findings"]
    ] == [("VCVunsupported", 0), ("VCVexpert", 3), ("VCVconflict", 1)]
    (gene,) = section["genes"]
    assert gene["heterozygous"] == 2
    for rendered in (
        personal_report.render_html(document),
        personal_report.render_markdown(document),
    ):
        assert "expert panel" in rendered and "0 stars" in rendered
        assert "not consensus P/LP" in rendered


@pytest.mark.parametrize("bad", ["ref", "build"])
def test_836_incompatible_reference_fails_without_a_partial_annotation(
    tmp_path, bad, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    # The FASTA has C at 11: a sample REF of G means the sample's build differs.
    # (A resource's stale REF row is dropped instead; see issue #1325.)
    sample = vcf(
        tmp_path / "sample.vcf",
        [f"11 . {'G' if bad == 'ref' else 'C'} A 99 PASS . GT 0/1"],
    )
    resource = vcf(
        tmp_path / "clinvar.vcf",
        ["11 . C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1"],
        resource=True,
    )
    if bad == "build":
        resource.write_text(
            resource.read_text(encoding='utf-8').replace(f"length={len(SEQ)}", "length=249250621"), encoding="utf-8"
        )  # fmt: skip
    with pytest.raises(WGSExtractError, match="mismatch|annotation failed"):
        annotate(tmp_path / "out", sample, resource, ref)
    assert not (tmp_path / "out" / "clinvar_annotated.vcf.gz").exists()


def test_836_normalization_preserves_multiallelic_genotype_provenance(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        ["11 original CC C,AA 99 PASS . GT:DP:GQ:AD 1/2:30:99:0,15,15"],
    )
    resource = vcf(
        tmp_path / "clinvar.vcf",
        [
            "11 VCVdel CC C . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
            "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    calls = table(out / "clinvar_pathogenic.confidence.tsv")
    assert {(c["ref"], c["alt"], c["genotype"]) for c in calls} == {
        ("TC", "T", "1/0"),
        ("CC", "AA", "0/1"),
    }
    for call in calls:
        original = json.loads(unquote(call["WGSE_ORIGINAL"]))
        assert (original["ref"], original["alt"], original["samples"]) == (
            "CC",
            "C,AA",
            ["1/2:30:99:0,15,15"],
        )
    (gene,) = report(out)["sections"]["clinvar"]["genes"]
    assert (gene["heterozygous"], gene["status"]) == (2, "biallelic")


def test_837_report_does_not_count_pathogenic_components_and_mnv_twice(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_chr1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 component1 C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
            "12 component2 C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
        ],
    )
    resource = vcf(
        tmp_path / "clinvar.vcf",
        [
            "11 VCVcomponent1 C A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
            "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
            "12 VCVcomponent2 C A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    result = annotate(out, sample, resource, ref)
    assert len(records(result)) == 3
    section = report(out)["sections"]["clinvar"]
    assert section["counts"]["carried"] == 1
    (finding,) = section["findings"]
    assert finding["variant"]["clinical_evidence"]["id"] == "VCVmnv"
    (gene,) = section["genes"]
    assert (gene["heterozygous"], gene["status"]) == (1, "carrier")


@pytest.mark.parametrize(
    ("info", "header", "expected"),
    [
        (
            "MQ=10",
            '##INFO=<ID=MQ,Number=1,Type=Float,Description="RMS mapping quality">',
            "low",
        ),
        ("IMP", '##INFO=<ID=IMP,Number=0,Type=Flag,Description="Imputed">', None),
    ],
)
def test_837_composition_never_promotes_weak_or_imputed_component_calls(
    tmp_path, info, header, expected, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            f"11 . C A 99 PASS {info} GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
            "12 . C A 99 PASS . GT:PS:DP:GQ:AD 0|1:11:30:99:15,15",
        ],
        info_headers=(header,),
    )
    resource = _shared_matching_inputs["mnv_mutyh"]
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    calls = table(out / "clinvar_pathogenic.confidence.tsv")
    assert [c["confidence"] for c in calls] == ([] if expected is None else [expected])
    if calls:
        assert "low_mapq" in calls[0]["reasons"]


def test_836_unavailable_resource_alt_contigs_do_not_block_primary_findings(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(tmp_path / "sample.vcf", ["11 . C A 99 PASS . GT 0/1"])
    resource = vcf(
        tmp_path / "clinvar.vcf",
        [
            "11 VCVprimary C A . PASS CLNSIG=Pathogenic;CLNDN=MAP GT 0/1",
        ],
        resource=True,
    )
    resource.write_text(
        resource.read_text(encoding="utf-8").replace(
            "#CHROM", "##contig=<ID=NT_113889.1,length=100>\n#CHROM"
        )
        + "NT_113889.1\t10\tVCValt\tA\tG\t.\tPASS\tCLNSIG=Pathogenic;CLNDN=MAP\tGT\t0/1\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    result = annotate(out, sample, resource, ref)
    assert len(records(result)) == 1
    document = json.loads(
        next(out.glob("manifests/*.manifest.json")).read_text(encoding="utf-8")
    )
    (warning,) = [
        w
        for w in document["warnings"]
        if w["code"] == "annotation_contigs_not_in_reference"
    ]
    assert warning["details"]["count"] == 1


@pytest.mark.parametrize(("extra_gt", "expected"), [("0|1", 0), ("1|0", 0), ("0/1", 0)])
def test_837_intervening_variant_must_not_invent_a_different_pathogenic_mnv(
    tmp_path, extra_gt, expected, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 . C A 99 PASS . GT:PS 0|1:11",
            f"12 . C T 99 PASS . GT:PS {extra_gt}:11",
            "13 . G A 99 PASS . GT:PS 0|1:11",
        ],
    )
    resource = _shared_matching_inputs["gap"]
    assert len(records(annotate(tmp_path / "out", sample, resource, ref))) == expected


def test_837_overlapping_deletion_prevents_a_false_mnv_on_that_haplotype(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "10 . TC T 99 PASS . GT:PS 0|1:11",
            "11 . C A 99 PASS . GT:PS 0|1:11",
            "12 . C A 99 PASS . GT:PS 0|1:11",
        ],
    )
    resource = _shared_matching_inputs["mnv_mutyh"]
    assert records(annotate(tmp_path / "out", sample, resource, ref)) == []


def test_837_mnv_deduplication_preserves_the_pathogenic_copy_on_the_other_haplotype(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "11 . C A 99 PASS . GT:PS 1|1:11",
            "12 . C A 99 PASS . GT:PS 0|1:11",
        ],
    )
    resource = vcf(
        tmp_path / "clinvar.vcf",
        [
            "11 VCVcomponent C A . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
            "11 VCVmnv CC AA . PASS CLNSIG=Pathogenic;CLNDN=MAP;GENEINFO=MUTYH:4595 GT 0/1",
        ],
        resource=True,
    )
    out = tmp_path / "out"
    annotate(out, sample, resource, ref)
    section = report(out)["sections"]["clinvar"]
    (gene,) = section["genes"]
    assert (gene["heterozygous"], gene["homozygous"], gene["status"]) == (
        2,
        0,
        "biallelic",
    )
    (residual,) = [
        f for f in section["findings"] if f["variant"]["mnv_residual_copies"]
    ]
    assert residual["variant"]["genotype"] == "1|1"
    assert residual["variant"]["mnv_residual_copies"] == 1


def test_836_shared_normalization_preserves_cadd_snv_and_indel_scores(
    tmp_path, _shared_matching_inputs
):
    ref = _shared_matching_inputs["ref_1"]
    sample = vcf(
        tmp_path / "sample.vcf",
        [
            "6 . AA A 99 PASS . GT 0/1",
            "11 . C A 99 PASS . GT 0/1",
        ],
    )
    snvs, indels = tmp_path / "snv.tsv", tmp_path / "indel.tsv"
    header = "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED\n"
    snvs.write_text(header + "1\t11\tC\tA\t0.8\t30\n", encoding="utf-8")
    indels.write_text(header + "1\t5\tAA\tA\t0.9\t40\n", encoding="utf-8")
    out = tmp_path / "out"
    result = cadd(
        AnnotateCaddParams(
            vcf_input=sample,
            ref=ref,
            cadd_file=snvs,
            cadd_indel_file=indels,
            outdir=out,
            threads=1,
        )
    )
    assert result.status == "ok"
    found = records(out / "cadd_annotated.vcf.gz")
    assert [(r[1], r[3], r[4]) for r in found] == [("2", "CA", "C"), ("11", "C", "A")]
    assert all(
        f"CADD_PHRED={score}" in row[7]
        for row, score in zip(found, [40, 30], strict=True)
    )
