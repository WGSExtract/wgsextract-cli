"""`info gene` (#1166, the desktop app's offline gene page): one gene's span,
transcripts, variants and exon coverage, from local files only."""

from __future__ import annotations

import csv
import gzip
import json
import os
import shutil
import sys
from collections.abc import Iterator, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from tests.fakes.in_process_cli import (
    _CompletedProcess,
    _deliver_stream,
    _matches_executable,
)
from tests.htslib_helpers import needs_htslib, sam_to_bam
from tests.http_server import serving
from tests.smoke_utils import state_directory_setting
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import bgzip_index_fast, run_cli_in_process
from wgsextract_cli.core import gene_map as gm
from wgsextract_cli.core import panel, process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.gene_map import download_gene_maps

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_ANNOTATIONS_CACHE: dict[str, panel.Annotations] = {}


class _InProcessResult(_CompletedProcess):
    def __enter__(self) -> _InProcessResult:
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None and hasattr(stream, "close"):
                stream.close()


def _load_brca_annotations(build: str) -> panel.Annotations:
    """Load the real shipped gene table filtered to contigs, header, and BRCA* rows."""
    cached = _ANNOTATIONS_CACHE.get(build)
    if cached is not None:
        return cached
    resource = resources.files("wgsextract_cli").joinpath(
        f"assets/panel/genes_{build}.tsv.gz"
    )
    raw = gzip.decompress(resource.read_bytes())
    contigs: dict[str, int] = {}
    loci: dict[str, list[panel.Locus]] = {}
    aliases: dict[str, set[str]] = {}
    genes: dict[str, panel.Gene] = {}
    hgnc: dict[str, str] = {}
    source = ""
    columns: list[str] = []
    for raw_line in raw.splitlines():
        if not (raw_line.startswith((b"#", b"chrom\t")) or b"\tBRCA" in raw_line):
            continue
        line = raw_line.decode("utf-8")
        if line.startswith("#contig\t"):
            _, name, length = line.split("\t")
            contigs[name] = int(length)
        elif line.startswith("# Genes"):
            source = f"NCBI RefSeq {line.split('annotation ', 1)[1].split()[0]}"
        elif line.startswith("chrom\t"):
            columns = line.split("\t")
        elif not line.startswith("#"):
            row = dict(zip(columns, line.split("\t"), strict=True))
            symbol = row["symbol"]
            key = symbol.upper()
            loci.setdefault(key, []).append(
                panel.Locus(row["chrom"], int(row["start"]), int(row["end"]), symbol)
            )
            for alias in filter(None, row["synonyms"].split(",")):
                aliases.setdefault(alias.upper(), set()).add(symbol)
            gene = panel.Gene(
                symbol,
                row["gene_id"],
                row["hgnc_id"],
                row["biotype"],
                int(row["cds_bp"]) if row["cds_bp"] else None,
                row["cds_transcript"],
                row["cds_basis"],
            )
            known = genes.get(key)
            if known is None or panel._BASIS_RANK.get(
                gene.cds_basis, 3
            ) < panel._BASIS_RANK.get(known.cds_basis, 3):
                genes[key] = gene
            if gene.hgnc_id:
                hgnc.setdefault(gene.hgnc_id, key)
    result = panel.Annotations(
        build,
        source,
        contigs,
        {k: tuple(v) for k, v in loci.items()},
        {k: tuple(sorted(v)) for k, v in aliases.items() if k not in loci},
        genes,
        hgnc,
    )
    _ANNOTATIONS_CACHE[build] = result
    return result


@pytest.fixture(scope="module", autouse=True)
def _fast_brca_annotations() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(panel, "load_annotations", _load_brca_annotations)
        yield


def _read_text_lines(path: Path) -> list[str] | None:
    if not path.is_file():
        return None
    raw = path.read_bytes()
    text = (
        gzip.decompress(raw).decode("utf-8")
        if raw[:2] == b"\x1f\x8b"
        else raw.decode("utf-8")
    )
    return text.splitlines(keepends=True)


def _parse_region(spec: str) -> tuple[str, int, int] | None:
    if ":" not in spec or "-" not in spec:
        return None
    chrom, span = spec.rsplit(":", 1)
    start_s, end_s = span.split("-", 1)
    try:
        return chrom, int(start_s), int(end_s)
    except ValueError:
        return None


def _run_read_only_query(
    parts: list[str],
    bcftools_exe: str | None,
    tabix_exe: str | None,
    env: Any,
) -> tuple[int, str, str] | None:
    if len(parts) < 3:
        return None
    exe = parts[0]
    if _matches_executable(exe, tabix_exe, env):
        # tabix <bed.gz> <chrom>:<start>-<end>
        if len(parts) == 3 and not parts[1].startswith("-"):
            bed = Path(parts[1])
            region = _parse_region(parts[2])
            if region is None or not Path(f"{bed}.tbi").is_file():
                return None
            lines = _read_text_lines(bed)
            if lines is None:
                return None
            chrom, start, end = region
            matched: list[str] = []
            for line in lines:
                if line.startswith("#") or not line.strip():
                    continue
                cols = line.split("\t")
                if len(cols) >= 3 and cols[0] == chrom:
                    s0, e0 = int(cols[1]), int(cols[2])
                    if s0 < end and e0 >= start:
                        matched.append(line)
            return 0, "".join(matched), ""
        return None
    if _matches_executable(exe, bcftools_exe, env):
        # bcftools query -l <vcf>
        if len(parts) == 4 and parts[1:3] == ["query", "-l"]:
            lines = _read_text_lines(Path(parts[3]))
            if lines is None:
                return None
            for line in lines:
                if line.startswith("#CHROM\t"):
                    samples = line.rstrip("\n").split("\t")[9:]
                    return 0, "".join(f"{s}\n" for s in samples), ""
            return None
        # bcftools view -h <vcf>
        if len(parts) == 4 and parts[1:3] == ["view", "-h"]:
            lines = _read_text_lines(Path(parts[3]))
            if lines is None:
                return None
            return 0, "".join(line for line in lines if line.startswith("#")), ""
        # bcftools view --no-version [-r REGION] [--samples-file FILE] [--no-update] <vcf>
        if parts[1] == "view":
            region_spec: str | None = None
            samples_file: Path | None = None
            i = 2
            while i < len(parts) - 1:
                arg = parts[i]
                if arg in ("--no-version", "--no-update"):
                    i += 1
                elif arg == "-r" and i + 1 < len(parts) - 1:
                    region_spec = parts[i + 1]
                    i += 2
                elif arg == "--samples-file" and i + 1 < len(parts) - 1:
                    samples_file = Path(parts[i + 1])
                    i += 2
                else:
                    return None
            vcf = Path(parts[-1])
            if region_spec is not None and not any(
                Path(f"{vcf}{s}").is_file() for s in (".tbi", ".csi")
            ):
                return None
            region = _parse_region(region_spec) if region_spec is not None else None
            if region_spec is not None and region is None:
                return None
            lines = _read_text_lines(vcf)
            if lines is None:
                return None
            selected_indices: list[int] | None = None
            if samples_file is not None:
                if not samples_file.is_file():
                    return None
                wanted = [
                    s
                    for s in samples_file.read_text(encoding="utf-8").splitlines()
                    if s
                ]
                header_samples: list[str] | None = None
                for line in lines:
                    if line.startswith("#CHROM\t"):
                        header_samples = line.rstrip("\n").split("\t")[9:]
                        break
                if header_samples is None or any(
                    s not in header_samples for s in wanted
                ):
                    return None
                selected_indices = [9 + header_samples.index(s) for s in wanted]
            out: list[str] = []
            for line in lines:
                if line.startswith("##"):
                    out.append(line)
                elif line.startswith("#CHROM\t"):
                    if selected_indices is not None:
                        cols = line.rstrip("\n").split("\t")
                        out.append(
                            "\t".join(
                                cols[:9] + [cols[idx] for idx in selected_indices]
                            )
                            + "\n"
                        )
                    else:
                        out.append(line)
                elif line.strip():
                    cols = line.rstrip("\n").split("\t")
                    if region is not None:
                        chrom, start, end = region
                        pos = int(cols[1])
                        rec_end = pos + len(cols[3]) - 1
                        if cols[0] != chrom or pos > end or rec_end < start:
                            continue
                    if selected_indices is not None:
                        out.append(
                            "\t".join(
                                cols[:9] + [cols[idx] for idx in selected_indices]
                            )
                            + "\n"
                        )
                    else:
                        out.append(line)
            return 0, "".join(out), ""
    return None


@pytest.fixture(autouse=True)
def _in_process_read_only_queries(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    bcftools_exe = get_tool_path("bcftools")
    tabix_exe = get_tool_path("tabix")
    real_spawn = process_registry.ProcessRegistry.spawn
    real_terminate_trees = process_registry.terminate_trees

    def safe_terminate_trees(processes: Sequence[Any]) -> None:
        real = [p for p in processes if getattr(p, "pid", 0) > 0]
        if real:
            real_terminate_trees(real)

    def spawn(
        self: process_registry.ProcessRegistry,
        key: str,
        command: Sequence[object],
        **kwargs: Any,
    ) -> Any:
        parts = [str(part) for part in command]
        if not parts:
            return real_spawn(self, key, command, **kwargs)
        exe = parts[0]
        env = kwargs.get("env")
        if (
            env is not None
            and not os.path.isabs(exe)
            and env.get("PATH") != os.environ.get("PATH")
        ) or "--version" in parts:
            return real_spawn(self, key, command, **kwargs)
        if kwargs.get("stdin") is not None or kwargs.get("cwd") is not None:
            return real_spawn(self, key, command, **kwargs)
        handled = _run_read_only_query(parts, bcftools_exe, tabix_exe, env)
        if handled is None:
            return real_spawn(self, key, command, **kwargs)
        rc, out_text, err_text = handled
        text_mode = bool(kwargs.get("text") or kwargs.get("encoding"))
        stdout_stream, stdout_data = _deliver_stream(
            kwargs.get("stdout"),
            out_text,
            text=text_mode,
            fallback_stream=sys.stdout,
        )
        stderr_stream, stderr_data = _deliver_stream(
            kwargs.get("stderr"),
            err_text,
            text=text_mode,
            fallback_stream=sys.stderr,
        )
        return _InProcessResult(
            parts,
            rc,
            stdout=stdout_stream,
            stderr=stderr_stream,
            stdout_data=stdout_data,
            stderr_data=stderr_data,
        )

    monkeypatch.setattr(process_registry, "terminate_trees", safe_terminate_trees)
    monkeypatch.setattr(core_utils, "terminate_trees", safe_terminate_trees)
    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", spawn)
    yield


# BRCA1 in hg38 (minus strand); the bundled annotation spans 43044295-43170327.
EXONS = ((43044294, 43045802), (43047642, 43047703), (43124016, 43125483))
CHR17, CHR1 = 83257441, 248956422


def _refgene() -> bytes:
    starts = ",".join(str(a) for a, _ in EXONS) + ","
    ends = ",".join(str(b) for _, b in EXONS) + ","
    row = ["0", "NM_007294", "chr17", "-", "43044294", "43125483", "43045677",
           "43124115", "3", starts, ends, "0", "BRCA1", "cmpl", "cmpl", "0,0,0,"]  # fmt: skip
    return gzip.compress(("\t".join(row) + "\n").encode())


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A reference library built from a local refGene-shaped download."""
    reflib = tmp_path_factory.mktemp("gene-library") / "reference"
    with serving(None, {"refGene.txt.gz": _refgene()}) as server:
        with pytest.MonkeyPatch.context() as mp:
            for build in gm.GENE_MAP_URLS:
                mp.setitem(gm.GENE_MAP_URLS, build, server.url_for("refGene.txt.gz"))
            assert download_gene_maps(str(reflib))
    return reflib


@pytest.fixture(scope="module")
def _shared_inputs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("gene-inputs")
    return {
        "bam_chr": Path(_bam(root / "chr", prefix="chr")),
        "bam_nochr": Path(_bam(root / "nochr", prefix="")),
        "vcf_ann": Path(_vcf(root / "ann", annotated=True)),
        "vcf_plain": Path(_vcf(root / "plain", annotated=False)),
        "vcf_multi": Path(_vcf(root / "multi", annotated=True, second="^S2,other")),
    }


def _config(tmp_path: Path, reflib: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        state_directory_setting(tmp_path)
        + f"reference_library = {json.dumps(str(reflib))}\n",
        encoding="utf-8",
    )
    return config


def _bam(tmp_path: Path, prefix: str = "chr") -> str:
    """Reads at 30x over exon 1 and 5x over exon 2; none over exon 3."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    lines = [
        "@HD\tVN:1.6\tSO:unsorted",
        f"@SQ\tSN:{prefix}1\tLN:{CHR1}",
        f"@SQ\tSN:{prefix}17\tLN:{CHR17}",
    ]
    reads = 0
    for (start, end), depth in zip(EXONS[:2], (30, 5), strict=True):
        # 50 bp reads starting every 50/depth bases cover the exon evenly.
        for first in range(start - 49, end):
            for _ in range(depth if (first - start) % 50 == 0 else 0):
                reads += 1
                lines.append(
                    f"r{reads}\t0\t{prefix}17\t{first + 1}\t60\t50M\t*\t0\t0\t"
                    f"{'A' * 50}\t{'I' * 50}"
                )
    return sam_to_bam(lines, tmp_path / "sample.bam")


CSQ = "Allele|Consequence|IMPACT|SYMBOL|Feature|HGVSc|HGVSp"


def _vcf(tmp_path: Path, *, annotated: bool = True, second: str | None = None) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    info = [
        '##INFO=<ID=DP,Number=1,Type=Integer,Description="Depth">',
    ]
    if annotated:
        info += [
            f'##INFO=<ID=CSQ,Number=.,Type=String,Description="Consequence annotations from Ensembl VEP. Format: {CSQ}">',
            '##INFO=<ID=CLNSIG,Number=.,Type=String,Description="ClinVar significance">',
            '##INFO=<ID=GNOMAD_AF,Number=A,Type=Float,Description="gnomAD Allele Frequency">',
            '##INFO=<ID=ACMG_CLASS,Number=A,Type=String,Description="fastVEP ACMG class">',
            "##bcftools_annotateCommand=annotate -a /data/lib/clinvar_20251101.vcf.gz -c INFO/CLNSIG in.vcf.gz",
        ]  # fmt: skip
    records = [
        ("43045712", "G", "A", "CSQ=A|missense_variant|MODERATE|BRCA1|NM_007294|c.1A>G|p.M1V;GNOMAD_AF=0.00001;ACMG_CLASS=VUS", "0/1"),
        ("43047650", "C", "T", "CSQ=T|stop_gained|HIGH|BRCA1|NM_007294|c.2C>T|p.Q2*;CLNSIG=Pathogenic;ACMG_CLASS=P", "0/1"),
        ("43124096", "A", "G", "CSQ=G|synonymous_variant|LOW|BRCA1|NM_007294|c.3A>G|p.=;CLNSIG=Benign;GNOMAD_AF=0.35;ACMG_CLASS=B", "1/1"),
        ("50000000", "T", "C", "CSQ=C|intergenic_variant|MODIFIER|||;GNOMAD_AF=0.5", "0/1"),
    ]  # fmt: skip
    body = "".join(
        f"chr17\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t"
        f"DP=30{';' + extra if annotated else ''}\tGT:DP\t{gt}:30"
        + (("\t0/1:30" if pos == "43047650" else "\t0/0:30") if second else "")
        + "\n"
        for pos, ref, alt, extra, gt in records
    )
    plain = tmp_path / "sample.vcf"
    plain.write_text(
        "##fileformat=VCFv4.2\n"
        f"##contig=<ID=chr1,length={CHR1}>\n##contig=<ID=chr17,length={CHR17}>\n"
        + "\n".join(info)
        + '\n##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n'
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">\n'
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1"
        + (f"\t{second}" if second else "")
        + "\n"
        + body,
        encoding="utf-8",
    )
    return bgzip_index_fast(plain)


def _gene(config: Path, *args: str) -> dict:
    code, stdout, stderr = run_cli_in_process(
        ["info", "gene", "--config", str(config), "--json", *args]
    )
    assert code == 0, stderr
    return json.loads(stdout)


@needs_htslib
@pytest.mark.parametrize(
    ("command", "selection"),
    [
        ("gene", "none"),
        ("gene", "explicit"),
        ("gene", "workspace"),
        ("table", "config"),
        ("table", "none"),
    ],
)
def test_1900_multi_sample_commands_select_the_person_not_the_first_column(
    tmp_path: Path,
    library: Path,
    _shared_inputs: dict[str, Path],
    command: str,
    selection: str,
) -> None:
    config = _config(tmp_path, library)
    sample = "^S2,other"
    vcf_path = _shared_inputs["vcf_multi"]
    if selection == "workspace":
        (tmp_path / "genome-config.toml").write_text(
            f'vcf_sample = "{sample}"\n', encoding="utf-8"
        )
        local_vcf = tmp_path / "sample.vcf.gz"
        shutil.copy2(vcf_path, local_vcf)
        shutil.copy2(f"{vcf_path}.tbi", f"{local_vcf}.tbi")
        vcf_path = local_vcf
    if selection in {"config", "explicit"}:
        default = sample if selection == "config" else "S1"
        with config.open("a", encoding="utf-8") as file:
            file.write(f'vcf_sample = "{default}"\n')
    args = ["--config", str(config), "--vcf-input", str(vcf_path)]
    if selection == "explicit":
        args += ["--sample", sample]
    if command == "gene":
        argv = ["info", "gene", "--gene", "BRCA1", "--json"]
    else:
        argv = ["vcf", "export", "--no-sqlite", "--outdir", str(tmp_path / "tables")]
    code, stdout, stderr = run_cli_in_process([*argv, *args])
    if selection == "none":
        assert code != 0
        assert all(text in stderr for text in ("--sample", "S1", sample))
    elif command == "gene":
        assert code == 0, stderr
        rows = json.loads(stdout)["details"]["variants"]["rows"]
        assert [row["pos"] for row in rows] == [43047650]
    else:
        assert code == 0, stderr
        (table,) = (tmp_path / "tables").glob("*.tsv")
        with table.open(encoding="utf-8") as file:
            assert [row["pos"] for row in csv.DictReader(file, delimiter="\t")] == [
                "43047650"
            ]


@needs_htslib
def test_1166_gene_page_reads_transcripts_variants_and_exon_coverage(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    result = _gene(
        _config(tmp_path, library),
        "--gene", "brca1", "--input", str(_shared_inputs["bam_chr"]),
        "--vcf-input", str(_shared_inputs["vcf_ann"]), "--min-depth", "20",
    )  # fmt: skip
    page = result["details"]
    assert page["gene"]["symbol"] == "BRCA1"
    assert page["gene"]["locus"] == "chr17:43044295-43170327"
    assert page["notices"] == []
    (transcript,) = page["transcripts"]["items"]
    assert transcript["accession"] == "NM_007294"
    assert transcript["exons"][0] == [43044295, 43045802]
    assert "refGene" in page["transcripts"]["source"]

    variants = page["variants"]
    assert {"vep", "clinvar", "gnomad", "acmg"} <= set(variants["annotations"])
    # Only the gene's variants, each tagged with the page filters it passes.
    assert {row["pos"]: row["filters"] for row in variants["rows"]} == {
        43045712: ["rare_damaging"],
        43047650: ["rare_damaging", "clinvar_plp", "acmg_plp"],
        43124096: [],
    }
    clinvar = next(p for p in variants["provenance"] if p["annotation"] == "clinvar")
    assert any("clinvar_20251101.vcf.gz" in line for line in clinvar["header"])
    assert not any("/data/lib" in line for line in clinvar["header"])
    assert variants["acmg_disclaimer"]

    coverage = page["coverage"]
    assert coverage["threshold"] == 20
    exons = {(e["start"], e["end"]): e for e in coverage["exons"]}
    assert exons[(43044295, 43045802)]["callable_fraction"] == 1
    assert not exons[(43044295, 43045802)]["below"]
    assert exons[(43047643, 43047703)]["mean"] == 5
    assert exons[(43047643, 43047703)]["below"]
    assert exons[(43124017, 43125483)]["min"] == 0
    assert coverage["exons_below"] == 2
    assert result["metrics"]["exons_below"] == 2


@needs_htslib
def test_1166_missing_data_is_named_with_the_command_that_makes_it(
    tmp_path: Path, _shared_inputs: dict[str, Path]
) -> None:
    empty = tmp_path / "empty-library"
    empty.mkdir()
    vcf = str(_shared_inputs["vcf_plain"])
    result = _gene(_config(tmp_path, empty), "--gene", "BRCA1", "--vcf-input", vcf)
    notices = result["details"]["notices"]
    commands = {n.get("annotation") or n["code"]: n["command"] for n in notices}
    assert commands["transcripts_missing"].startswith("wgsextract ref gene-map")
    assert commands["consequence"].startswith("wgsextract annotate vep --vcf-input")
    assert commands["clinvar"].startswith("wgsextract annotate clinvar")
    assert commands["gnomad"].startswith("wgsextract annotate gnomad")
    assert commands["acmg"].startswith("wgsextract health acmg")
    assert "alignment_missing" in commands
    assert result["details"]["coverage"] == {"status": "missing"}
    assert {w["code"] for w in result["warnings"]} >= {
        "gene_transcripts_missing",
        "gene_alignment_missing",
    }


@needs_htslib
def test_1166_export_writes_one_filter_as_tsv(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    out = tmp_path / "out"
    result = _gene(
        _config(tmp_path, library),
        "--gene", "BRCA1", "--vcf-input", str(_shared_inputs["vcf_ann"]),
        "--export", "clinvar-plp", "-o", str(out),
    )  # fmt: skip
    table = out / "sample_BRCA1_clinvar-plp_variants.tsv"
    assert [o["path"] for o in result["outputs"]] == [str(table)]
    with open(table, encoding="utf-8", newline="") as f:
        rows = list(
            csv.DictReader((x for x in f if not x.startswith("#")), delimiter="\t")
        )
    assert [(r["pos"], r["clinvar_significance"]) for r in rows] == [
        ("43047650", "Pathogenic")
    ]


def test_1166_unknown_gene_is_a_usage_error(tmp_path: Path) -> None:
    code, _, stderr = run_cli_in_process(
        [
            "info",
            "gene",
            "--config",
            str(_config(tmp_path, tmp_path)),
            "--gene",
            "BRCAX1",
        ]
    )
    assert code == 2
    assert "BRCAX1" in stderr


@needs_htslib
def test_1166_reads_and_variants_named_differently_both_count(
    tmp_path: Path, library: Path, _shared_inputs: dict[str, Path]
) -> None:
    # A GRCh37-style BAM (17) with a UCSC-style VCF (chr17): each is read in
    # its own names, so the variant table isn't silently empty.
    page = _gene(
        _config(tmp_path, library),
        "--gene", "BRCA1", "--input", str(_shared_inputs["bam_nochr"]),
        "--vcf-input", str(_shared_inputs["vcf_ann"]), "--min-depth", "20",
    )["details"]  # fmt: skip
    assert page["gene"]["locus"] == "17:43044295-43170327"
    assert page["variants"]["region"] == "chr17:43044295-43170327"
    assert len(page["variants"]["rows"]) == 3
    assert page["coverage"]["exons_below"] == 2
    assert page["notices"] == []
