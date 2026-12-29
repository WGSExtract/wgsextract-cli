"""VCF annotation commands (vcf clinvar/revel/phylop/gnomad/spliceai/alphamissense/
pharmgkb/gerp/chain-annotate) on tiny VCFs and annotation sources, and the
downloads that install those sources."""

import gzip
import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess
from tests.fast_htslib_queries import install_fast_htslib_queries
from tests.home_isolation import state_directory_setting
from tests.htslib_helpers import needs_tools
from tests.http_server import serving
from tests.prepared_data import cacheable_tool
from tests.reference_fixture_helpers import reference_for_vcf
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vcf_annotation_helpers import (
    AM_HEADER as AM_HEADER,
)
from tests.vcf_annotation_helpers import (
    HG19_CHR1 as HG19_CHR1,
)
from tests.vcf_annotation_helpers import (
    HG38_CHR1 as HG38_CHR1,
)
from tests.vcf_annotation_helpers import (
    INFO_HEADERS as INFO_HEADERS,
)
from tests.vcf_annotation_helpers import (
    REVEL_HEADER as REVEL_HEADER,
)
from tests.vcf_annotation_helpers import (
    SAMPLE_ROWS as SAMPLE_ROWS,
)
from tests.vcf_annotation_helpers import (
    _bgzip as _bgzip,
)
from tests.vcf_annotation_helpers import (
    _query as _query,
)
from tests.vcf_annotation_helpers import (
    _sample as _sample,
)
from tests.vcf_annotation_helpers import (
    _tsv as _tsv,
)
from tests.vcf_annotation_helpers import (
    _vcf as _vcf,
)
from tests.vcf_pipeline_helpers import (
    fast_bgzip_bytes,
    fast_bgzip_index_text,
    fast_tabix_tsv,
    install_cached_build_parser,
)
from tests.vcf_pipeline_helpers import (
    fast_run_wgsextract as run_wgsextract,
)
from tests.vcf_pipeline_helpers import (
    in_process_cli_children as in_process_cli_children,
)
from tests.vcf_pipeline_helpers import (
    run_cli_in_process as run_cli,
)
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.utils import WGSExtractError

pytestmark = pytest.mark.usefixtures("reuse_tool_versions", "in_process_cli_children")
needs_bcftools = needs_tools("bcftools", "bgzip", "tabix")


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


def _install_guarded_fast_htslib(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pre-resolve before installing any ProcessRegistry.spawn hook so tool
    # discovery never re-enters _pixi_environments' lock during spawn.
    bcftools_path = _resolve_cacheable_tool("bcftools")
    tabix_path = _resolve_cacheable_tool("tabix")
    if bcftools_path is None and tabix_path is None:
        return
    _install_safe_terminate(monkeypatch)
    real_spawn = process_registry.ProcessRegistry.spawn
    install_fast_htslib_queries(monkeypatch)
    fast_spawn = process_registry.ProcessRegistry.spawn
    if fast_spawn is real_spawn:
        return

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = [str(part) for part in cmd]
        env = kwargs.get("env")
        if (
            len(cmd_list) >= 2
            and cmd_list[1:] != ["--version"]
            and kwargs.get("stdin") in (None, subprocess.DEVNULL)
            and (
                kwargs.get("cwd") is None
                or Path(kwargs["cwd"]).resolve() == Path.cwd().resolve()
            )
            and (
                _matches_resolved_tool(cmd_list[0], bcftools_path, env)
                or _matches_resolved_tool(cmd_list[0], tabix_path, env)
            )
        ):
            return fast_spawn(self, name, cmd, factory=factory, **kwargs)
        return real_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


@pytest.fixture(scope="module")
def _ann_xdg_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.getbasetemp()
    if os.environ.get("PYTEST_XDIST_WORKER"):
        base = base.parent
    cache = base / "vcf-annotations-xdg-cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


@pytest.fixture(autouse=True)
def _share_ann_xdg_cache(monkeypatch: pytest.MonkeyPatch, _ann_xdg_cache: Path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(_ann_xdg_cache))
    _install_guarded_fast_htslib(monkeypatch)
    install_cached_build_parser(monkeypatch)


def _copy_reference(source: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", ".fai", ".gzi"):
        src = Path(f"{source}{suffix}")
        if src.is_file():
            shutil.copyfile(src, Path(f"{dest}{suffix}"))
    return dest


@pytest.fixture(scope="module")
def _sample_hg38_ref(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("sample-hg38-ref")
    sample = _sample(root, SAMPLE_ROWS)
    return reference_for_vcf(root / "hg38.fa.gz", sample)


@pytest.fixture(scope="module")
def _multi_hg38_ref(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("multi-hg38-ref")
    sample = _sample(root, ["200 multi A G,T . PASS . GT 1/2"])
    return reference_for_vcf(root / "hg38.fa.gz", sample)


# --- SpliceAI / PharmGKB / AlphaMissense (vcf/splicing.py) ------------------------


@needs_bcftools
def test_1901_spliceai_annotation_rejects_modified_managed_scores(
    tmp_path, monkeypatch
):
    from wgsextract_cli import api
    from wgsextract_cli.core import annotation_resources as ar

    def scores(path, score):
        return Path(
            _vcf(
                path, [f"100 . C T . . SpliceAI=T|G1|{score}|0|0|0|1|2|3|4 GT 0/1"],
                contig="1", length=HG38_CHR1, info=("SpliceAI",),
            )
        )  # fmt: skip

    source = scores(tmp_path / "source.vcf.gz", "0.9")
    library = tmp_path / "lib"
    with serving(None) as server:
        server.files["scores.vcf.gz"] = source.read_bytes()
        server.files["scores.vcf.gz.tbi"] = Path(f"{source}.tbi").read_bytes()
        monkeypatch.setitem(ar.SPLICEAI_URLS, "hg38", server.url_for("scores.vcf.gz"))
        api.data.get(api.DataGetParams(dataset="spliceai", ref=library))

    dest = library / "downloads" / "spliceai_hg38.vcf.gz"
    dest.write_bytes(scores(tmp_path / "other.vcf.gz", "0.1").read_bytes())
    sample = _sample(tmp_path, SAMPLE_ROWS, length=HG38_CHR1)
    result = api.annotate.spliceai(
        api.AnnotateSpliceaiParams(
            input=Path(sample), ref=library, outdir=tmp_path / "out", network="off"
        ),
        check=False,
    )
    assert result.error is not None
    assert "SHA-256" in result.error.message
    assert not (tmp_path / "out" / "spliceai_annotated.vcf.gz").exists()


@needs_bcftools
def test_spliceai_uses_the_library_file_of_the_vcfs_build(tmp_path):
    library = tmp_path / "lib" / "downloads"
    library.mkdir(parents=True)
    # Ensembl's scores name contigs 1, 2, ...; the sample uses chr1.
    for build, length, score in (
        ("hg38", HG38_CHR1, "0.9"),
        ("hg19", HG19_CHR1, "0.1"),
    ):
        _vcf(
            library / f"spliceai_{build}.vcf.gz",
            [
                f"100 . C T . . SpliceAI=T|G1|{score}|0|0|0|1|2|3|4 GT 0/1",
                f"200 . A C . . SpliceAI=C|G1|{score}|0|0|0|1|2|3|4 GT 0/1",
                f"300 . G A . . SpliceAI=A|G1|{score}|0|0|0|1|2|3|4 GT 0/1",
            ],
            contig="1",
            length=length,
            info=("SpliceAI",),
        )
    outdir = tmp_path / "out"
    for length in (HG38_CHR1, HG19_CHR1):
        sample = _sample(tmp_path, SAMPLE_ROWS, length=length)
        run_wgsextract("annotate", "spliceai", "--input", sample, "--ref",
                       str(tmp_path / "lib"), "--outdir", str(outdir))  # fmt: skip
        score = "0.9" if length == HG38_CHR1 else "0.1"
        # Matched by allele: another ALT at 200 and the block at 300 get nothing.
        assert _query(
            outdir / "spliceai_annotated.vcf.gz", "%CHROM:%ID:%SpliceAI\n"
        ) == [
            f"chr1:snv:T|G1|{score}|0|0|0|1|2|3|4",
            "chr1:diffalt:.",
            "chr1:block:.",
            "chr1:del:.",
        ]
    assert not [n for n in os.listdir(outdir) if n.startswith(".wgse")]


@needs_bcftools
def test_spliceai_without_scores_names_the_ref_command(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    (tmp_path / "lib" / "downloads").mkdir(parents=True)
    with pytest.raises(WGSExtractError, match="wgsextract data get spliceai"):
        run_wgsextract("annotate", "spliceai", "--input", sample,
                       "--ref", str(tmp_path / "lib"))  # fmt: skip
    assert sorted(os.listdir(tmp_path / "in")) == ["sample.vcf.gz", "sample.vcf.gz.tbi"]


@needs_bcftools
def test_alphamissense_table_transfers_score_and_class_and_filters(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    table = _tsv(
        tmp_path / "alphamissense_hg38.tsv.gz",
        AM_HEADER,
        [
            "chr1 100 C T hg38 P1 ENST1 A1V 0.9512 likely_pathogenic",
            "chr1 200 A C hg38 P1 ENST1 K2E 0.99 likely_pathogenic",
            "chr1 300 G A hg38 P1 ENST1 G3R 0.98 likely_pathogenic",
            "chr1 400 C G hg38 P1 ENST1 L4V 0.2 likely_benign",
        ],
    )
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "alphamissense", "--input", sample, "--am-file", table,
                   "--outdir", str(outdir), "--min-score", "0.5")  # fmt: skip

    assert _query(
        outdir / "alphamissense_annotated.vcf.gz", "%ID:%am_pathogenicity:%am_class\n"
    ) == ["snv:0.9512:likely_pathogenic", "diffalt:.:.", "block:.:.", "del:.:."]
    assert _query(outdir / "alphamissense_gt_0.5.vcf.gz", "%ID\n") == ["snv"]
    assert Path(table + ".tbi").is_file()  # indexed beside the table


@needs_bcftools
def test_alphamissense_vcf_resource_keeps_its_own_header(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    am_vcf = _vcf(
        tmp_path / "am.vcf.gz",
        ["100 . C T . . am_pathogenicity=0.7;am_class=ambiguous GT 0/1"],
        contig="1",
        info=("am_pathogenicity", "am_class"),
    )
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "alphamissense", "--input", sample, "--am-file", am_vcf,
                   "--outdir", str(outdir))  # fmt: skip
    assert _query(
        outdir / "alphamissense_annotated.vcf.gz", "%ID:%am_pathogenicity:%am_class\n"
    ) == ["snv:0.7:ambiguous", "diffalt:.:.", "block:.:.", "del:.:."]
    assert not (outdir / "alphamissense_gt_None.vcf.gz").exists()


@needs_bcftools
def test_pharmgkb_vcf_resource_annotates_by_allele(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    pharmgkb = tmp_path / "pharmgkb.vcf"
    pharmgkb.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1>\n"
        + INFO_HEADERS["PHARMGKB"]
        + "\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "chr1\t100\trs1\tC\tT\t.\t.\tPHARMGKB=rs1|CYP2C19|1A|Metabolism/PK|x\n"
        "chr1\t300\trs3\tG\tA\t.\t.\tPHARMGKB=rs3|VKORC1|1A|Dosage|warfarin\n",
        encoding="utf-8",
    )
    outdir = tmp_path / "out"
    # A plain VCF is bgzipped and indexed first, in temporary work.
    run_wgsextract("annotate", "pharmgkb", "--input", sample, "--pharmgkb-file",
                   str(pharmgkb), "--outdir", str(outdir))  # fmt: skip
    assert _query(outdir / "pharmgkb_annotated.vcf.gz", "%ID:%PHARMGKB\n") == [
        "snv:rs1|CYP2C19|1A|Metabolism/PK|x",
        "diffalt:.",
        "block:.",
        "del:.",
    ]
    # Not beside itself: the folder holding the user's files is not written.
    assert not list(tmp_path.glob("pharmgkb.vcf.*"))


# --- ClinVar / REVEL (vcf/clinvar_revel.py) ---------------------------------------


@needs_bcftools
def test_clinvar_picks_the_builds_file_and_filters_pathogenic_classes(tmp_path):
    library = tmp_path / "lib" / "downloads"
    library.mkdir(parents=True)
    sigs = ["Pathogenic", "Likely_pathogenic", "Pathogenic/Likely_pathogenic",
            "Conflicting_classifications_of_pathogenicity",
            "Uncertain_significance", "Benign"]  # fmt: skip
    rows = [f"{100 * (i + 1)} v{i} A G . PASS . GT 0/1" for i in range(len(sigs))]
    for build, length in (("hg19", HG19_CHR1), ("hg38", HG38_CHR1)):
        # Only hg19's ClinVar has these classifications; hg38's calls all Benign.
        _vcf(
            library / f"clinvar_{build}.vcf.gz",
            [
                f"{100 * (i + 1)} {100 + i} A G . . "
                f"CLNSIG={sig if build == 'hg19' else 'Benign'};CLNDN=D{i}"
                + (";OLD_MULTIALLELIC=1|600|A|G,T|1" if i == 5 else "")
                + " GT 0/1"
                for i, sig in enumerate(sigs)
            ],
            contig="1",
            length=length,
            info=("CLNSIG", "CLNDN", "OLD_MULTIALLELIC"),
        )
    sample = _sample(tmp_path, rows, length=HG19_CHR1)
    reference_for_vcf(tmp_path / "lib" / "genomes" / "hg19.fa.gz", sample)
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "clinvar", "--input", sample, "--ref",
                   str(tmp_path / "lib"), "--outdir", str(outdir))  # fmt: skip
    assert _query(
        outdir / "clinvar_annotated.vcf.gz",
        "%ID:%CLNSIG:%CLNDN:%WGSE_CLINVAR_GERMLINE\n",
    ) == [f"v{i}:{sig}:D{i}:{sig if i != 5 else '.'}" for i, sig in enumerate(sigs)]
    assert _query(outdir / "clinvar_pathogenic.vcf.gz", "%ID\n") == ["v0", "v1", "v2"]


@needs_bcftools
def test_revel_table_skips_end_column_and_filters_by_score(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    # Annovar's table: #Chr, Start, End, Ref, Alt, REVEL, on contigs 1, 2, ...
    table = _tsv(
        tmp_path / "revel_hg38.tsv.gz",
        REVEL_HEADER,
        ["1 100 100 C T 0.812", "1 200 200 A C 0.9", "1 300 300 G A 0.7"],
    )
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "revel", "--input", sample, "--revel-file", table,
                   "--outdir", str(outdir), "--min-score", "0.8")  # fmt: skip
    assert _query(outdir / "revel_annotated.vcf.gz", "%CHROM:%ID:%REVEL\n") == [
        "chr1:snv:0.812", "chr1:diffalt:.", "chr1:block:.", "chr1:del:."
    ]  # fmt: skip
    assert _query(outdir / "revel_gt_0.8.vcf.gz", "%ID\n") == ["snv"]


@needs_bcftools
@pytest.mark.parametrize("contig", ["chr1", "chr11_KI270721v1_random"])
def test_revel_vcf_resource(tmp_path, contig):
    sample = _sample(tmp_path, SAMPLE_ROWS, contig=contig)
    revel = _vcf(tmp_path / "revel.vcf.gz", ["100 . C T . . REVEL=0.4 GT 0/1"],
                 info=("REVEL",), contig=contig.removeprefix("chr"))  # fmt: skip
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "revel", "--input", sample, "--revel-file", revel,
                   "--outdir", str(outdir))  # fmt: skip
    assert _query(outdir / "revel_annotated.vcf.gz", "%ID:%REVEL\n") == [
        "snv:0.4", "diffalt:.", "block:.", "del:."
    ]  # fmt: skip
    assert _query(outdir / "revel_annotated.vcf.gz", "%CHROM\n") == [contig] * 4


# --- PhyloP tables (vcf/population.py) -----------------------------------------


@needs_bcftools
def test_phylop_table_and_vcf_score_by_position(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    table = _tsv(
        tmp_path / "phylop.tsv.gz",
        "#Chr\tStart\tEnd\tScore",
        ["1 100 100 3.25", "1 200 200 -1.5", "1 400 400 0.5"],
    )
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "phylop", "--input", sample, "--phylop-file", table,
                   "--outdir", str(outdir), "--min-score", "2")  # fmt: skip
    # By position alone: conservation doesn't depend on the ALT.
    assert _query(outdir / "phylop_annotated.vcf.gz", "%ID:%PHYLOP\n") == [
        "snv:3.25", "diffalt:-1.5", "block:.", "del:0.5"
    ]  # fmt: skip
    assert _query(outdir / "phylop_gt_2.0.vcf.gz", "%ID\n") == ["snv"]

    phylop_vcf = _vcf(tmp_path / "phylop.vcf.gz", ["200 . A . . . PHYLOP=4 GT 0/0"],
                      info=("PHYLOP",))  # fmt: skip
    run_wgsextract("annotate", "phylop", "--input", sample, "--phylop-file", phylop_vcf,
                   "--outdir", str(tmp_path / "out2"))  # fmt: skip
    assert _query(tmp_path / "out2" / "phylop_annotated.vcf.gz", "%ID:%PHYLOP\n") == [
        "snv:.", "diffalt:.", "block:.", "del:."
    ]  # fmt: skip


# --- shared machinery (annotate/annotation_helpers.py) ---------------------------


def test_plain_gzip_table_is_rejected_with_a_recompress_hint(tmp_path):
    from wgsextract_cli.commands.annotate.annotation_helpers import (
        prepare_tabix_annotation,
    )

    table = tmp_path / "revel_hg38.tsv.gz"
    table.write_bytes(gzip.compress(f"{REVEL_HEADER}\n".encode()))
    with pytest.raises(WGSExtractError, match="plain gzip, not BGZF.*bgzip"):
        prepare_tabix_annotation(str(table), "REVEL")
    assert os.listdir(tmp_path) == ["revel_hg38.tsv.gz"]


@needs_bcftools
def test_unsorted_table_fails_to_index_with_its_path(tmp_path):
    from wgsextract_cli.commands.annotate.annotation_helpers import (
        prepare_tabix_annotation,
    )

    table = _tsv(tmp_path / "t.tsv.gz", REVEL_HEADER,
                 ["1 200 200 A G 0.1", "1 100 100 C T 0.2"])  # fmt: skip
    with pytest.raises(
        WGSExtractError, match=f"Indexing {re.escape(str(table))} failed"
    ):
        prepare_tabix_annotation(table, "REVEL")


def test_contigs_of_an_unindexed_table_are_unknown(tmp_path):
    from wgsextract_cli.commands.annotate.annotation_helpers import (
        _contigs_by_size,
        annotation_chromosomes,
    )

    missing = str(tmp_path / "missing.tsv.gz")
    assert annotation_chromosomes(missing) == []
    assert _contigs_by_size(missing) == []


@needs_bcftools
def test_failed_annotation_reports_the_label_and_bcftools_error(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    table = _tsv(tmp_path / "revel.tsv.gz", REVEL_HEADER,
                 ["1 100 100 C T not_a_number"])  # fmt: skip
    with pytest.raises(
        WGSExtractError, match="(?s)REVEL annotation failed.*not_a_number"
    ):
        run_wgsextract("annotate", "revel", "--input", sample, "--revel-file", table,
                       "--outdir", str(tmp_path / "out"))  # fmt: skip


@needs_bcftools
def test_overlapping_filters_publish_their_own_indexed_result(tmp_path, monkeypatch):
    from wgsextract_cli.commands.annotate import annotation_helpers as helpers

    sample = _sample(tmp_path, SAMPLE_ROWS)
    output = str(tmp_path / "filtered.vcf.gz")
    original = helpers.run_command

    def overlap(cmd, **kwargs):
        result = original(cmd, **kwargs)
        monkeypatch.setattr(helpers, "run_command", original)
        helpers.run_filter(sample, output, "POS=200", "second")
        assert _query(output, "%POS\n") == ["200"]
        return result

    monkeypatch.setattr(helpers, "run_command", overlap)
    helpers.run_filter(sample, output, "POS=100", "first")
    assert _query(output, "%POS\n") == ["100"]
    assert Path(output + ".tbi").is_file()


def test_failed_filter_is_reported_with_its_label(tmp_path):
    from wgsextract_cli.commands.annotate.annotation_helpers import run_filter

    with pytest.raises(WGSExtractError, match="REVEL filtering failed"):
        run_filter(str(tmp_path / "missing.vcf.gz"), str(tmp_path / "o.vcf.gz"),
                   "REVEL >= 1", "REVEL")  # fmt: skip


@needs_bcftools
def test_gerp_refuses_a_bigwig_without_the_vcfs_contigs(tmp_path):
    pyBigWig = pytest.importorskip("pyBigWig")
    bigwig = str(tmp_path / "gerp.bw")
    bw = pyBigWig.open(bigwig, "w")
    bw.addHeader([("chr2", 1000)])
    bw.addEntries("chr2", 0, values=[1.0], span=1, step=1)
    bw.close()
    sample = _sample(tmp_path, SAMPLE_ROWS)
    with pytest.raises(WGSExtractError, match="None of the VCF's contigs"):
        run_wgsextract("annotate", "gerp", "--input", sample, "--gerp-file", bigwig,
                       "--outdir", str(tmp_path / "out"))  # fmt: skip
    assert not [n for n in os.listdir(tmp_path / "out") if n.startswith(".wgse")]


@needs_bcftools
def test_gerp_scores_gvcf_and_multiallelic_variant_records(tmp_path):
    pyBigWig = pytest.importorskip("pyBigWig")
    bigwig = str(tmp_path / "gerp.bw")
    bw = pyBigWig.open(bigwig, "w")
    bw.addHeader([("1", 1000)])
    bw.addEntries("1", 99, values=[2.5, 3.5], span=1, step=1)
    bw.close()
    sample = _sample(tmp_path, [
        "100 gvcf C T,<NON_REF> . PASS . GT 0/1",
        "101 multi A G,T . PASS . GT 1/2",
        "101 star A *,G . PASS . GT 1/2",
    ], length=1000)  # fmt: skip
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "gerp", "--input", sample, "--gerp-file", bigwig,
                   "--outdir", str(outdir))  # fmt: skip
    # Split per ALT: the <NON_REF> and * halves get no score.
    assert _query(outdir / "gerp_annotated.vcf.gz", "%ID:%ALT:%GERP\n") == [
        "gvcf:T:2.5", "gvcf:<NON_REF>:.", "multi:G:3.5", "multi:T:3.5",
        "star:*:.", "star:G:3.5",
    ]  # fmt: skip


# --- chain-annotate, end to end ---------------------------------------------------


@needs_bcftools
@pytest.mark.parametrize("reference_location", ["library", "adjacent", "manifest"])
def test_chain_annotate_runs_each_installed_step_on_the_last_output(
    tmp_path, reference_location, _sample_hg38_ref
):
    library = tmp_path / "lib" / "downloads"
    library.mkdir(parents=True)
    _vcf(library / "clinvar_hg38.vcf.gz",
         ["100 c1 C T . . CLNSIG=Pathogenic;CLNDN=X GT 0/1"],
         contig="1", info=("CLNSIG", "CLNDN"))  # fmt: skip
    fast_tabix_tsv(
        library / "revel_hg38.tsv.gz",
        "\n".join([REVEL_HEADER, "\t".join("1 100 100 C T 0.9".split())]) + "\n",
    )
    sample = _sample(tmp_path, SAMPLE_ROWS)
    outdir = tmp_path / "out"
    # gerp isn't installed: skipped with a warning, not a failure.
    reference = {
        "library": tmp_path / "lib" / "genomes" / "hg38.fa.gz",
        "adjacent": Path(sample).parent / "hg38.fa.gz",
        "manifest": tmp_path / "reference" / "hg38.fa.gz",
    }[reference_location]
    _copy_reference(_sample_hg38_ref, reference)
    if reference_location != "library":
        plain = Path(sample).with_suffix("")
        with gzip.open(sample, "rb") as stream:
            plain.write_bytes(stream.read())
        sample = str(plain)
    if reference_location == "manifest":
        (Path(sample).parent / "manifest.json").write_text(
            json.dumps({"files": {"ref": str(reference)}}), encoding="utf-8"
        )
    run_wgsextract("annotate", "chain", "--input", sample, "--ref",
                   str(tmp_path / "lib"), "--outdir", str(outdir),
                   "--annotations", "clinvar, gerp ,REVEL")  # fmt: skip
    final = outdir / "chain_annotated.vcf.gz"
    assert _query(final, "%CHROM:%ID:%CLNSIG:%REVEL\n") == [
        "chr1:snv:Pathogenic:0.9", "chr1:diffalt:.:.", "chr1:block:.:.", "chr1:del:.:."
    ]  # fmt: skip
    assert sorted(p.name for p in outdir.iterdir() if not p.name.startswith(".")) == [
        "chain_annotate.steps.json",
        "chain_annotated.vcf.gz",
        "chain_annotated.vcf.gz.tbi",
    ]


@needs_bcftools
def test_chain_annotate_resumes_migrated_journal_outside_configured_roots(
    tmp_path, monkeypatch, _sample_hg38_ref
):
    from wgsextract_cli.api import AnnotateChainParams
    from wgsextract_cli.commands.annotate import chain
    from wgsextract_cli.core import containers, steps
    from wgsextract_cli.core.command_migration import RENAMED_COMMANDS, migrate_paths
    from wgsextract_cli.core.utils import run_command

    library = tmp_path / "lib" / "downloads"
    library.mkdir(parents=True)
    _vcf(library / "clinvar_hg38.vcf.gz",
         ["100 c1 C T . . CLNSIG=Pathogenic;CLNDN=X GT 0/1"],
         contig="1", info=("CLNSIG", "CLNDN"))  # fmt: skip
    fast_tabix_tsv(
        library / "revel_hg38.tsv.gz",
        "\n".join([REVEL_HEADER, "\t".join("1 100 100 C T 0.9".split())]) + "\n",
    )
    sample = _sample(tmp_path, SAMPLE_ROWS)
    _copy_reference(_sample_hg38_ref, tmp_path / "lib" / "genomes" / "hg38.fa.gz")
    outdir = tmp_path / "external-output"
    journal_path = outdir / "chain_annotate.steps.json"
    args = (
        "annotate", "chain", "--input", sample, "--ref", str(tmp_path / "lib"),
        "--outdir", str(outdir), "--annotations", "clinvar,revel",
    )  # fmt: skip
    retired = next(
        old for old, new in RENAMED_COMMANDS.items() if new == "annotate chain"
    )
    launched = []
    interrupt = True

    def run_child(command, **kwargs):
        if "--result-file" in command:
            ann = Path(command[command.index("--result-file") + 1]).parent.name
            launched.append(ann)
            if interrupt and ann == "chain_step_2_revel":
                raise KeyboardInterrupt
        return run_command(command, **kwargs)

    monkeypatch.setattr("wgsextract_cli.core.child_command.run_command", run_child)
    with monkeypatch.context() as legacy:
        legacy.setattr(AnnotateChainParams, "COMMAND", retired)
        with pytest.raises(KeyboardInterrupt):
            chain.run_chain_annotate(
                AnnotateChainParams(
                    input=Path(sample), outdir=outdir, ref=tmp_path / "lib",
                    annotations="clinvar,revel",
                )
            )  # fmt: skip
    old = json.loads(journal_path.read_text(encoding="utf-8"))
    assert old["workflow"] == retired
    completed = old["steps"]["clinvar:1"]
    running = old["steps"]["revel:2"]
    assert completed["status"] == "complete"
    assert running["status"] == "running"

    interrupt = False
    launched.clear()
    monkeypatch.setattr(containers, "tagged_containers", lambda tags: [])
    monkeypatch.setattr(
        steps,
        "tagged_processes",
        lambda tags: ["PID 12345"] if running["token"] in tags else [],
    )
    with pytest.raises(WGSExtractError, match="killed annotate chain.*PID 12345"):
        run_wgsextract(*args)
    assert launched == []
    migrated = journal_path.read_bytes()
    new = json.loads(migrated)
    assert new["workflow"] == "annotate chain"
    assert new["steps"]["revel:2"] == running
    assert migrate_paths([journal_path]).rewritten == 0
    assert journal_path.read_bytes() == migrated

    monkeypatch.setattr(steps, "tagged_processes", lambda tags: [])
    run_wgsextract(*args)
    assert launched == ["chain_step_2_revel"]
    resumed = json.loads(journal_path.read_text(encoding="utf-8"))["steps"]
    assert resumed["clinvar:1"]["run_id"] == completed["run_id"]
    assert resumed["revel:2"]["status"] == "complete"
    assert "snv:Pathogenic:0.9" in _query(
        outdir / "chain_annotated.vcf.gz", "%ID:%CLNSIG:%REVEL\n"
    )


def test_chain_step_without_its_output_fails_and_keeps_intermediates(tmp_path):
    from wgsextract_cli.commands.annotate import chain

    input_vcf = tmp_path / "in.vcf.gz"
    input_vcf.write_bytes(b"")

    class Lib:
        clinvar_vcf = "present"
        fasta = "present"

        def __init__(self, *_a, **_k):
            pass

    def silent_step(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, "", "wrote nothing\n")

    # A native path: --ref is a path, so "/lib" would become "\\lib" on Windows.
    lib = str(tmp_path.parent / "lib")
    with (
        patch.object(chain, "verify_dependencies"),
        patch.object(chain, "get_tool_path", return_value="bcftools"),
        patch.object(chain, "ReferenceLibrary", Lib),
        patch("wgsextract_cli.core.child_command.run_command", silent_step),
        pytest.raises(WGSExtractError, match="'clinvar' did not produce"),
    ):
        run_wgsextract("annotate", "chain", "--input", str(input_vcf),
                       "--ref", lib, "--annotations", "clinvar")  # fmt: skip
    assert sorted(os.listdir(tmp_path)) == ["WGSEv6", "in.vcf.gz"]
    assert (tmp_path / "WGSEv6" / "chain_step_1_clinvar").is_dir()
    assert (tmp_path / "WGSEv6" / "chain_annotate.steps.json").is_file()


@needs_bcftools
def test_cadd_without_indel_scores_annotates_snvs_only(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    snvs = _tsv(tmp_path / "cadd.tsv.gz", "#Chrom\tPos\tRef\tAlt\tRawScore\tPHRED",
                ["1 100 C T 2.5 24.1", "1 200 A C 3 30"])  # fmt: skip
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "cadd", "--input", sample, "--cadd-file", snvs,
                   "--outdir", str(outdir))  # fmt: skip
    assert _query(outdir / "cadd_annotated.vcf.gz", "%ID:%CADD_RAW:%CADD_PHRED\n") == [
        "snv:2.5:24.1", "diffalt:.:.", "block:.:.", "del:.:."
    ]  # fmt: skip


# --- installing the sources (core/annotation_resources.py, core/pharmgkb.py) -----


def test_genome_size_counts_the_genome_and_its_indexes(tmp_path):
    from wgsextract_cli.core.annotation_resources import get_genome_size

    genomes = tmp_path / "genomes"
    genomes.mkdir()
    (genomes / "hg38.fa.gz").write_bytes(b"x" * 1000)
    (genomes / "hg38.fa.gz.fai").write_bytes(b"x" * 24)
    (genomes / "hg38.fa.gz.gzi").write_bytes(b"x" * 1024)
    assert get_genome_size("hg38.fa.gz", str(tmp_path)) == "2.0 KiB"
    assert get_genome_size("hg19.fa.gz", str(tmp_path)) == ""
    assert get_genome_size("hg38.fa.gz", "") == ""


CLINVAR_SOURCE = (
    "##fileformat=VCFv4.2\n##contig=<ID=1>\n" + INFO_HEADERS["CLNSIG"] + "\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
    "1\t100\t1\tC\tT\t.\t.\tCLNSIG=Pathogenic\n"
)


@needs_bcftools
def test_clinvar_download_recompresses_and_indexes_each_build(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    def plain_gzip(url, dest, *_args, **_kwargs):
        if url == ar.CLINVAR_URLS["hg19"]:
            return False  # this build's download fails
        Path(dest).write_bytes(gzip.compress(CLINVAR_SOURCE.encode()))
        return True

    with patch.object(ar, "download_file", side_effect=plain_gzip):
        assert ar.download_clinvar(str(tmp_path)) is False
    ref = tmp_path / "downloads"
    assert sorted(p.name for p in ref.iterdir() if p.suffix != ".guard") == [
        "clinvar_hg38.vcf.gz",
        "clinvar_hg38.vcf.gz.tbi",
    ]
    with open(ref / "clinvar_hg38.vcf.gz", "rb") as f:
        assert f.read(4) == b"\x1f\x8b\x08\x04"  # BGZF now
    assert _query(ref / "clinvar_hg38.vcf.gz", "%CHROM:%POS:%CLNSIG\n") == [
        "1:100:Pathogenic"
    ]


def test_resource_download_stops_when_cancelled(tmp_path):
    import threading

    from wgsextract_cli.core import annotation_resources as ar

    cancel = threading.Event()

    def cancel_after_first(_url, dest, *_args, **_kwargs):
        Path(dest).write_bytes(gzip.compress(CLINVAR_SOURCE.encode()))
        cancel.set()
        return True

    with patch.object(ar, "download_file", side_effect=cancel_after_first) as dl:
        assert ar.download_clinvar(str(tmp_path), cancel_event=cancel) is False
    assert dl.call_count == 1  # hg38 only; never indexed, hg19 never started
    assert not (tmp_path / "downloads" / "clinvar_hg38.vcf.gz.tbi").exists()


@needs_bcftools
def test_manual_spliceai_hg19_file_is_indexed_too(tmp_path):
    from wgsextract_cli.core import annotation_resources as ar

    ref = tmp_path / "downloads"
    ref.mkdir()
    (ref / "spliceai_hg19.vcf.gz").write_bytes(gzip.compress(CLINVAR_SOURCE.encode()))
    with (
        patch.dict(ar.SPLICEAI_URLS, {"hg38": "https://example.invalid/s.vcf.gz"}),
        patch.object(ar, "download_file", return_value=False) as dl,
    ):
        # hg38's download fails, but the hand-saved hg19 file is still indexed.
        assert ar.download_spliceai(str(tmp_path)) is False
    assert dl.call_count == 1
    assert (ref / "spliceai_hg19.vcf.gz.tbi").is_file()


@needs_bcftools
@pytest.mark.parametrize(
    ("problem", "message"),
    [("no_records", "no records on 2"), ("not_bgzf", "truncated")],
)
def test_published_index_check_rejects_bad_pairs(tmp_path, problem, message):
    from wgsextract_cli.core.annotation_resources import _check_indexed

    vcf = tmp_path / "s.vcf.gz"
    text = CLINVAR_SOURCE.replace("##contig=<ID=1>", "##contig=<ID=1>\n##contig=<ID=2>")
    fast_bgzip_index_text(vcf, text)
    if problem == "no_records":
        # An index listing a contig whose records were cut from the data.
        two = text + "2\t5\t.\tA\tG\t.\t.\t.\n"
        fast_bgzip_index_text(vcf, two)
        _bgzip(vcf, text)
        message_re = "no records on 2|reading 2 failed"
    else:
        vcf.write_bytes(gzip.compress(text.encode()))
        message_re = message
    with pytest.raises(WGSExtractError, match=message_re):
        _check_indexed(str(vcf))


PGX_VARIANTS = (
    "Variant ID\tVariant Name\tGene IDs\tGene Symbols\tLocation\tSynonyms\n"
    "PA1\trs200\tPA8\tVKORC1\tNC_000016.10:31096368\tNC_000016.10:g.31096368C>T\n"
)
PGX_CLINICAL = (
    "Clinical Annotation ID\tVariant/Haplotypes\tGene\tLevel of Evidence\t"
    "Phenotype Category\tDrug(s)\n"
    "1\trs200\tVKORC1\t1A\tDosage\twarfarin\n"
)


def _zip_with(member: str, text: str, created: str = "") -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("README.pdf", "x")
        archive.writestr(member, text)
        if created:
            archive.writestr(
                "LICENSE.txt", "ClinPGx licence\nUnder no circumstances..."
            )
            archive.writestr(f"CREATED_{created}.txt", "Created")
    return data.getvalue()


@pytest.fixture
def clinpgx_server(monkeypatch):
    from wgsextract_cli.core import pharmgkb

    with serving(None) as server:
        monkeypatch.setattr(pharmgkb, "CLINICAL_URL", server.url_for("clinical.zip"))
        monkeypatch.setattr(pharmgkb, "VARIANTS_URL", server.url_for("variants.zip"))
        yield server


@needs_bcftools
def test_pharmgkb_download_builds_the_hg38_table(tmp_path, clinpgx_server):
    from wgsextract_cli.core import pharmgkb

    ref = tmp_path / "downloads"
    ref.mkdir()
    (ref / "pharmgkb_hg38.zip").write_text("old archive", encoding="utf-8")

    clinpgx_server.files["clinical.zip"] = _zip_with(
        "clinical_annotations.tsv", PGX_CLINICAL, "2025-07-05"
    )
    clinpgx_server.files["variants.zip"] = _zip_with(
        "variants.tsv", PGX_VARIANTS, "2026-11-05"
    )
    assert pharmgkb.download_pharmgkb(str(tmp_path))
    assert not list(ref.glob("*.zip"))
    assert (ref / "pharmgkb_hg38.tsv.gz.tbi").is_file()
    with gzip.open(ref / "pharmgkb_hg38.tsv.gz", "rt", encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert [line for line in lines if not line.startswith("##")] == [
        "#CHROM\tPOS\tREF\tALT\tPHARMGKB",
        "chr16\t31096368\tC\tT\trs200|VKORC1|1A|Dosage|warfarin",
    ]
    # Issue #864: the derived table kept no ClinPGx licence, version or date.
    header = "\n".join(line for line in lines if line.startswith("##"))
    assert (
        f"##clinical_annotations={pharmgkb.CLINICAL_URL} (created 2025-07-05)" in header
    )
    assert f"##variants={pharmgkb.VARIANTS_URL} (created 2026-11-05)" in header
    assert "##license=CC-BY-SA-4.0" in header and "no sale" in header
    assert "##license_text=Under no circumstances..." in header
    assert "##retrieved=20" in header


@needs_tools("bgzip", "tabix")
def test_pharmgkb_download_fails_without_placeable_annotations(
    tmp_path, clinpgx_server
):
    from wgsextract_cli.core import pharmgkb

    clinpgx_server.files["clinical.zip"] = _zip_with(
        "clinical_annotations.tsv", PGX_CLINICAL
    )
    clinpgx_server.files["variants.zip"] = _zip_with(
        "variants.tsv", PGX_VARIANTS.replace("16.10", "16.9")
    )
    assert not pharmgkb.download_pharmgkb(str(tmp_path))
    assert not (tmp_path / "downloads" / pharmgkb.DEST_NAME).exists()

    clinpgx_server.files["variants.zip"] = _zip_with("variants.tsv", PGX_VARIANTS)
    assert pharmgkb.download_pharmgkb(str(tmp_path))

    del clinpgx_server.files["clinical.zip"]
    clinpgx_server.get_paths.clear()
    assert not pharmgkb.download_pharmgkb(str(tmp_path))
    assert clinpgx_server.get_paths == ["clinical.zip"]


# --- regressions ------------------------------------------------------------


@needs_bcftools
@pytest.mark.parametrize("command", ["clinvar", "spliceai", "gnomad"])
def test_multiallelic_site_gets_each_alleles_vcf_annotation(
    tmp_path, command, _multi_hg38_ref
):
    # A 1/2 genotype at a site ClinVar (gnomAD, SpliceAI) lists as two records.
    sample = _sample(tmp_path, ["200 multi A G,T . PASS . GT 1/2"])
    values = {
        "clinvar": (("CLNSIG", "CLNDN"), "CLNSIG=Benign;CLNDN=x",
                    "CLNSIG=Pathogenic;CLNDN=y"),
        "spliceai": (("SpliceAI",), "SpliceAI=G|G1|0.01|0|0|0|1|2|3|4",
                     "SpliceAI=T|G1|0.95|0|0|0|1|2|3|4"),
        "gnomad": (("AF",), "AF=0.3", "AF=0.001"),
    }  # fmt: skip
    info, g_value, t_value = values[command]
    source = _vcf(tmp_path / f"{command}.vcf.gz",
                  [f"200 . A G . . {g_value} GT 0/1", f"200 . A T . . {t_value} GT 0/1"],
                  contig="1", info=info)  # fmt: skip
    outdir = tmp_path / "out"
    reference = _copy_reference(_multi_hg38_ref, tmp_path / "ref.fa.gz")
    run_wgsextract("annotate", command, "--input", sample, f"--{command}-file", source,
                   "--outdir", str(outdir), "--ref", str(reference))  # fmt: skip
    # Split into one record per ALT, each with its own allele's value.
    tag = {"clinvar": "CLNSIG", "spliceai": "SpliceAI", "gnomad": "GNOMAD_AF"}[command]
    values = [v.split("=", 1)[1].split(";")[0] for v in (g_value, t_value)]
    assert _query(outdir / f"{command}_annotated.vcf.gz", f"%ALT:%{tag}:[%GT]\n") == [
        f"G:{values[0]}:1/0", f"T:{values[1]}:0/1"
    ]  # fmt: skip
    if command == "clinvar":
        # The T allele is Pathogenic: it belongs in the pathogenic subset.
        assert _query(outdir / "clinvar_pathogenic.vcf.gz", "%ALT\n") == ["T"]


@needs_bcftools
@pytest.mark.parametrize("command", ["alphamissense", "revel"])
def test_multiallelic_site_keeps_each_alleles_table_score(tmp_path, command):
    sample = _sample(tmp_path, ["100 multi C T,G . PASS . GT 1/2"])
    if command == "alphamissense":
        table = _tsv(tmp_path / "am.tsv.gz", AM_HEADER, [
            "chr1 100 C T hg38 P1 ENST1 A1V 0.1 likely_benign",
            "chr1 100 C G hg38 P1 ENST1 A1G 0.95 likely_pathogenic",
        ])  # fmt: skip
        option = "--am-file"
    else:
        table = _tsv(tmp_path / "revel.tsv.gz", REVEL_HEADER,
                     ["1 100 100 C T 0.1", "1 100 100 C G 0.95"])  # fmt: skip
        option = "--revel-file"
    outdir = tmp_path / "out"
    run_wgsextract("annotate", command, "--input", sample, option, table,
                   "--outdir", str(outdir), "--min-score", "0.5")  # fmt: skip
    # The G allele scores 0.95: it passes a 0.5 minimum.
    assert _query(outdir / f"{command}_gt_0.5.vcf.gz", "%ALT\n") == ["G"]


@needs_bcftools
def test_phylop_table_leaves_gvcf_reference_blocks_unscored(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    table = _tsv(tmp_path / "phylop.tsv.gz", "#Chr\tStart\tEnd\tScore",
                 ["1 100 100 3.0", "1 300 300 5.5"])  # fmt: skip
    outdir = tmp_path / "out"
    run_wgsextract("annotate", "phylop", "--input", sample, "--phylop-file", table,
                   "--outdir", str(outdir), "--min-score", "2")  # fmt: skip
    assert _query(outdir / "phylop_gt_2.0.vcf.gz", "%ID\n") == ["snv"]


@needs_bcftools
def test_failed_annotation_leaves_no_partial_output(tmp_path):
    rows = [f"{p} v{p} A G . PASS . GT 0/1" for p in range(10, 3000, 3)]
    sample = _sample(tmp_path, rows)
    table_rows = [f"chr1 {p} {p} A G 0.5" for p in range(10, 2900, 3)]
    table = _tsv(tmp_path / "revel.tsv.gz", REVEL_HEADER,
                 [*table_rows, "chr1 2950 2950 A G not_a_number"])  # fmt: skip
    outdir = tmp_path / "out"
    with pytest.raises(WGSExtractError, match="REVEL annotation failed"):
        run_wgsextract("annotate", "revel", "--input", sample, "--revel-file", table,
                       "--outdir", str(outdir))  # fmt: skip
    assert os.listdir(outdir) == []


@needs_bcftools
def test_annotating_an_output_onto_itself_is_refused(tmp_path, _sample_hg38_ref):
    previous = _vcf(tmp_path / "clinvar_annotated.vcf.gz", SAMPLE_ROWS)
    before = Path(previous).read_bytes()
    clinvar = _vcf(tmp_path / "clinvar_new.vcf.gz",
                   ["100 c1 C T . . CLNSIG=Benign;CLNDN=x GT 0/1"],
                   info=("CLNSIG", "CLNDN"))  # fmt: skip
    reference = _copy_reference(_sample_hg38_ref, tmp_path / "ref.fa.gz")
    with pytest.raises(WGSExtractError, match="would overwrite its input.*--outdir"):
        run_wgsextract(
            "annotate",
            "clinvar",
            "--input",
            previous,
            "--clinvar-file",
            clinvar,
            "--ref",
            str(reference),
            # Only an output folder pointed at the input's own folder could.
            "--outdir",
            str(tmp_path),
        )
    assert Path(previous).read_bytes() == before


@needs_bcftools
def test_interrupted_table_compression_is_redone(tmp_path):
    from wgsextract_cli.commands.annotate import annotation_helpers

    plain = tmp_path / "revel.tsv"
    rows = [f"1\t{p}\t{p}\tA\tG\t0.5" for p in range(1, 2001)]
    plain.write_text("\n".join([REVEL_HEADER, *rows]) + "\n", encoding="utf-8")

    def killed_bgzip(cmd, stdout=None, **_kwargs):
        # bgzip had written the first rows when it was killed.
        head = "\n".join([REVEL_HEADER, *rows[:10]]) + "\n"
        partial = Path(fast_bgzip_bytes(tmp_path / ".killed.bgz", head.encode()))
        try:
            stdout.write(partial.read_bytes())
        finally:
            partial.unlink(missing_ok=True)
        raise subprocess.CalledProcessError(-9, cmd)

    with (
        patch.object(annotation_helpers, "run_command", side_effect=killed_bgzip),
        pytest.raises(subprocess.CalledProcessError),
    ):
        annotation_helpers.prepare_tabix_annotation(str(plain), "REVEL")
    prepared = annotation_helpers.prepare_tabix_annotation(str(plain), "REVEL")
    with gzip.open(prepared, "rt", encoding="utf-8") as f:
        assert len(f.read().splitlines()) == 1 + len(rows)


# --- a missing resource file (issue 894) ----------------------------------------


@needs_bcftools
@pytest.mark.parametrize(
    "command, flag, manifest",
    [
        ("clinvar", "--clinvar-file", "clinvar_pathogenic.vcf.failed.manifest.json"),
        # Named even with no CADD SNV resource installed.
        ("cadd", "--cadd-indel-file", "cadd_annotated.vcf.failed.manifest.json"),
        ("gnomad-sv", "--gnomad-sv-file", "sv_freq_annotated.vcf.failed.manifest.json"),
    ],
)  # fmt: skip
def test_issue_894_missing_resource_is_a_usage_error_with_a_failed_manifest(
    tmp_path, command, flag, manifest
):
    """A missing --clinvar-file was "An unexpected error occurred: [Errno 2]"
    (exit 1) and left nothing in the output folder for report to find."""
    sample = _sample(tmp_path, SAMPLE_ROWS)
    missing = tmp_path / "res" / "missing.vcf.gz"
    outdir = tmp_path / "out"
    rc, _, stderr = run_cli(
        ["annotate", command, flag, str(missing), "--vcf-input", sample,
         "--outdir", str(outdir)]
    )  # fmt: skip
    assert rc == 2, stderr
    assert "unexpected error" not in stderr
    assert f"{flag} file not found: {missing}" in stderr
    assert os.listdir(outdir) == ["manifests"]
    assert os.listdir(outdir / "manifests") == [manifest]
    document = json.loads((outdir / "manifests" / manifest).read_text(encoding="utf-8"))
    assert document["status"] == "failed"
    assert document["exit_code"] == 2
    assert document["error"]["kind"] == "usage"
    assert flag in document["error"]["message"]
    # report links the failed attempt to the sample through its input.
    assert [i["path"] for i in document["inputs"]] == [sample]


@needs_bcftools
def test_issue_894_failed_attempt_keeps_the_earlier_result_until_a_rerun(
    tmp_path, _sample_hg38_ref
):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    clinvar = _vcf(tmp_path / "clinvar.vcf.gz",
                   ["100 c1 C T . . CLNSIG=Pathogenic;CLNDN=x GT 0/1"],
                   info=("CLNSIG", "CLNDN"))  # fmt: skip
    outdir = tmp_path / "out"
    ok = outdir / "manifests" / "clinvar_pathogenic.vcf.manifest.json"
    failed = outdir / "manifests" / "clinvar_pathogenic.vcf.failed.manifest.json"
    reference = _copy_reference(_sample_hg38_ref, tmp_path / "ref.fa.gz")

    def run(resource: Path | str) -> int:
        argv = ["annotate", "clinvar", "--clinvar-file", str(resource),
                "--vcf-input", sample, "--outdir", str(outdir),
                "--ref", str(reference)]  # fmt: skip
        return run_cli(argv)[0]

    assert run(clinvar) == 0
    earlier = ok.read_text(encoding="utf-8")
    assert run(tmp_path / "missing.vcf.gz") == 2
    assert ok.read_text(encoding="utf-8") == earlier
    assert json.loads(failed.read_text(encoding="utf-8"))["status"] == "failed"
    assert run(clinvar) == 0
    assert json.loads(ok.read_text(encoding="utf-8"))["status"] == "ok"
    assert not failed.exists()


@needs_bcftools
def test_issue_894_missing_configured_resource_names_its_setting(tmp_path):
    sample = _sample(tmp_path, SAMPLE_ROWS)
    missing = tmp_path / "missing.vcf.gz"
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"clinvar_vcf_path = {json.dumps(str(missing))}\n",
        encoding="utf-8",
    )
    rc, _, stderr = run_cli(
        ["--config", str(config), "annotate", "clinvar", "--vcf-input", sample,
         "--outdir", str(tmp_path / "out")]
    )  # fmt: skip
    assert rc == 2, stderr
    assert f"--clinvar-file file not found: {missing}" in stderr
    assert "clinvar_vcf_path in config.toml" in stderr


@needs_bcftools
def test_cli7_normalize_query_streams_without_intermediates_and_skips_ref_blocks(
    tmp_path,
):
    from wgsextract_cli.commands.annotate.matching import _normalize_query
    from wgsextract_cli.core import clinical_evidence as ce
    from wgsextract_cli.core.utils import run_command

    ref_seq = "A" * 20 + "CACACACAGT" + "G" * 70
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{ref_seq}\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(ref)], capture_output=True)

    rows = [
        "5 ref_dot A . . PASS END=10 GT 0/0",
        "12 ref_nonref A <NON_REF> . PASS END=15 GT 0/0",
        "16 ref_star A <*> . PASS END=18 GT 0/0",
        # Right-aligned deletion in CA repeat (pos 25 CAC->c left-aligns to pos 20 ACA->A).
        "25 indel_right CAC c 50 PASS . GT 0/1",
        "35 multi_nonref G a,<NON_REF> 50 PASS . GT 0/1",
    ]
    sample = _sample(tmp_path, rows, contig="chr1", length=len(ref_seq))
    work = tmp_path / "work"
    work.mkdir()

    normalized = _normalize_query(sample, str(ref), str(work), threads=2)

    assert Path(normalized).is_file()
    assert not (work / "query.vcf").exists()
    assert not list(work.glob("*.split.gz"))
    assert not list(work.glob("*.norm.gz"))

    with gzip.open(normalized, "rt", encoding="utf-8") as handle:
        records = [
            line.rstrip("\n").split("\t") for line in handle if not line.startswith("#")
        ]

    by_id = {(r[2], r[4]): r for r in records}
    # gVCF reference blocks are passed through without WGSE_ORIGINAL tagging.
    assert ce.ORIGIN not in by_id[("ref_dot", ".")][7]
    assert ce.ORIGIN not in by_id[("ref_nonref", "<NON_REF>")][7]
    assert ce.ORIGIN not in by_id[("ref_star", "<*>")][7]
    # Variant alleles are tagged, uppercased, split, and left-aligned.
    indel = by_id[("indel_right", "A")]
    assert indel[1] == "19" and indel[3] == "AAC"
    assert ce.ORIGIN in indel[7]
    assert ce.ORIGIN in by_id[("multi_nonref", "A")][7]


@needs_bcftools
def test_cli7_annotate_vcf_drops_second_split_and_normalizes_once_across_steps(
    tmp_path, monkeypatch
):
    from wgsextract_cli.commands.annotate import annotation_helpers, matching
    from wgsextract_cli.core.utils import run_command

    ref_seq = "A" * 20 + "CACACACAGT" + "G" * 70
    ref = tmp_path / "ref.fa"
    ref.write_text(f">chr1\n{ref_seq}\n", encoding="utf-8")
    run_command(["samtools", "faidx", str(ref)], capture_output=True)

    sample = _sample(
        tmp_path,
        [
            "25 indel1 CAC C 50 PASS . GT 0/1",
            "40 snv1 G A,C 50 PASS . GT 1/2",
        ],
        contig="chr1",
        length=len(ref_seq),
    )
    clinvar_vcf = _vcf(
        tmp_path / "clinvar.vcf.gz",
        [
            "20 cv1 ACA A . . CLNSIG=Pathogenic GT 0/1",
            "40 cv2 G A . . CLNSIG=Likely_pathogenic GT 0/1",
        ],
        contig="chr1",
        length=len(ref_seq),
        info=("CLNSIG",),
    )
    revel_tsv = _tsv(
        tmp_path / "revel.tsv.gz",
        "chr\thg19_pos\tref\talt\tREVEL",
        [
            "chr1 40 G A 0.91",
            "chr1 40 G C 0.12",
        ],
    )
    run_command(
        ["tabix", "-f", "-S", "1", "-s", "1", "-b", "2", "-e", "2", revel_tsv],
        capture_output=True,
    )

    norm_pipelines = 0
    real_matching_pipeline = matching.run_pipeline

    def spy_matching_pipeline(stages, **kwargs):
        nonlocal norm_pipelines
        if kwargs.get("description") == "Normalize annotation query alleles":
            norm_pipelines += 1
        return real_matching_pipeline(stages, **kwargs)

    pipeline_descriptions: list[str] = []
    real_run_pipeline = annotation_helpers.run_pipeline

    def spy_run_pipeline(stages, **kwargs):
        pipeline_descriptions.append(str(kwargs.get("description", "")))
        return real_run_pipeline(stages, **kwargs)

    monkeypatch.setattr(matching, "run_pipeline", spy_matching_pipeline)
    monkeypatch.setattr(annotation_helpers, "run_pipeline", spy_run_pipeline)

    step1 = str(tmp_path / "step1.vcf.gz")
    step2 = str(tmp_path / "step2.vcf.gz")
    annotation_helpers.annotate_vcf(
        sample,
        clinvar_vcf,
        "INFO/CLNSIG",
        step1,
        str(tmp_path),
        "ClinVar",
        reference=str(ref),
    )
    annotation_helpers.annotate_vcf(
        step1,
        revel_tsv,
        "CHROM,POS,REF,ALT,INFO/REVEL",
        step2,
        str(tmp_path),
        "REVEL",
        header_lines=[
            '##INFO=<ID=REVEL,Number=A,Type=Float,Description="REVEL score">'
        ],
        reference=str(ref),
    )

    # First step normalized once; second step reused the normalized query.
    assert norm_pipelines == 1
    assert "Split VCF for allele annotation" not in pipeline_descriptions
    assert _query(Path(step2), "%ID:%POS:%REF:%ALT:%CLNSIG:%REVEL\n") == [
        "indel1:19:AAC:A:Pathogenic:.",
        "snv1:40:G:A:Likely_pathogenic:0.91",
        "snv1:40:G:C:.:0.12",
    ]

    # Modifying step1 invalidates the normalized-query marker so normalization runs again.
    step1_path = Path(step1)
    st = step1_path.stat()
    os.utime(step1_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    step3 = str(tmp_path / "step3.vcf.gz")
    annotation_helpers.annotate_vcf(
        step1,
        revel_tsv,
        "CHROM,POS,REF,ALT,INFO/REVEL",
        step3,
        str(tmp_path),
        "REVEL",
        header_lines=[
            '##INFO=<ID=REVEL,Number=A,Type=Float,Description="REVEL score">'
        ],
        reference=str(ref),
    )
    assert norm_pipelines == 2


def test_cli7_normalized_query_cache_requires_nonzero_inode_and_windows_change_time(
    tmp_path, monkeypatch
):
    """Normalized-query markers reject st_ino == 0 and on Windows bind to NTFS
    FileBasicInfo.ChangeTime, bypassing cache reuse when unavailable."""
    from wgsextract_cli.commands.annotate import matching

    cache_home = tmp_path / "xdg-cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))
    monkeypatch.setattr(matching, "get_tool_version", lambda _t: "bcftools 1.24")

    vcf = tmp_path / "sample.vcf.gz"
    ref = tmp_path / "ref.fa"
    fai = tmp_path / "ref.fa.fai"
    for p, content in (
        (vcf, b"v"),
        (ref, b">chr1\nACGT\n"),
        (fai, b"chr1\t4\t6\t4\t5\n"),
    ):
        p.write_bytes(content)

    # 1. Zero inode must bypass cache reuse on every platform.
    real_lstat = Path.lstat

    def zero_inode_lstat(self: Path) -> os.stat_result:
        st = real_lstat(self)
        if self == vcf.resolve():
            return os.stat_result(
                (
                    st.st_mode,
                    0,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    monkeypatch.setattr(Path, "lstat", zero_inode_lstat)
    assert matching._normalized_query_marker(str(vcf), str(ref)) is None
    assert not matching.is_query_normalized(str(vcf), str(ref))
    monkeypatch.setattr(Path, "lstat", real_lstat)

    # 2. On Windows, unavailable NTFS ChangeTime must bypass cache reuse.
    monkeypatch.setattr(matching.sys, "platform", "win32")
    monkeypatch.setattr(matching, "fd_change_time", lambda _fd: None)
    assert matching._normalized_query_marker(str(vcf), str(ref)) is None
    assert not matching.is_query_normalized(str(vcf), str(ref))

    # 3. On Windows, changing NTFS ChangeTime invalidates the cache even when
    # mtime, ctime, size, and inode are unchanged.
    current_change_time = 10_000
    monkeypatch.setattr(matching, "fd_change_time", lambda _fd: current_change_time)
    matching.mark_query_normalized(str(vcf), str(ref))
    assert matching.is_query_normalized(str(vcf), str(ref))

    current_change_time = 20_000
    assert not matching.is_query_normalized(str(vcf), str(ref))
