"""Protein residues and domain overlaps already present in an annotated VCF."""

import hashlib
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_htslib, write_fasta
from tests.prepared_data import cacheable_tool
from tests.test_vcf_table import ANN, CSQ, HEADER, _record, _tsv
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from tests.vep_pgs_helpers import shared_basetemp_cache
from wgsextract_cli import api
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

pytestmark = pytest.mark.usefixtures("reuse_tool_versions")

_COLUMNS = ("protein_position", "protein_position_end", "domains")
_HEADER = HEADER.replace(
    f"Format: {CSQ}", "Format: Allele|Consequence|Feature|PICK|Protein_position|DOMAINS"
).replace(
    f"'{ANN}'",
    f"'{ANN} | cDNA.pos / cDNA.length | CDS.pos / CDS.length | AA.pos / AA.length'",
)


def _install_safe_terminate_trees(monkeypatch: pytest.MonkeyPatch) -> None:
    real_registry_terminate = process_registry.terminate_trees
    real_utils_terminate = core_utils.terminate_trees

    def _real_processes(processes: Sequence[Any]) -> list[Any]:
        return [
            proc
            for proc in processes
            if isinstance(pid := getattr(proc, "pid", None), int) and pid > 0
        ]

    def _safe_registry_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_registry_terminate(real)

    def _safe_utils_terminate(processes: Sequence[Any]) -> None:
        if real := _real_processes(processes):
            real_utils_terminate(real)

    monkeypatch.setattr(process_registry, "terminate_trees", _safe_registry_terminate)
    monkeypatch.setattr(core_utils, "terminate_trees", _safe_utils_terminate)


def _matches_resolved_tool(
    exe: object,
    expected: Path | None,
    *,
    env: object = None,
) -> bool:
    if not isinstance(exe, str) or expected is None:
        return False
    try:
        if os.sep not in exe and "/" not in exe:
            if not isinstance(env, Mapping):
                return False
            path_env = env.get("PATH")
            if not isinstance(path_env, str):
                return False
            candidate = shutil.which(exe, path=path_env)
        else:
            candidate = exe
        return bool(candidate and Path(candidate).resolve() == expected)
    except OSError:
        return False


class _ContextCompletedProcess(_CompletedProcess):
    def __enter__(self) -> "_ContextCompletedProcess":
        return self

    def __exit__(self, *_exc: object) -> None:
        for stream in (self.stdout, self.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture(autouse=True)
def _fast_vcf_protein_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_safe_terminate_trees(monkeypatch)
    install_fast_htslib_queries(monkeypatch)
    if _pysam is None:
        return
    configured = get_tool_path("bcftools")
    if not configured or not cacheable_tool(configured):
        return
    try:
        bcftools_expected = Path(configured).resolve()
    except OSError:
        return
    prev_spawn = process_registry.ProcessRegistry.spawn

    def _spawn(
        self: process_registry.ProcessRegistry,
        name: str,
        cmd: Sequence[str],
        *,
        factory: Any = None,
        **kwargs: Any,
    ) -> Any:
        cmd_list = list(cmd)
        cwd = kwargs.get("cwd")
        stdin = kwargs.get("stdin")
        env = kwargs.get("env")
        same_cwd = cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
        compatible_stdin = stdin in (None, subprocess.DEVNULL)
        if (
            len(cmd_list) == 4
            and cmd_list[1] == "view"
            and cmd_list[2] == "--no-version"
            and same_cwd
            and compatible_stdin
        ):
            if _matches_resolved_tool(cmd_list[0], bcftools_expected, env=env):
                target = str(cmd_list[3])
                if target != "-" and Path(target).is_file():
                    with _PYSAM_LOCK:
                        prev = _pysam.set_verbosity(0)
                        try:
                            with _pysam.VariantFile(target) as vf:
                                if len(vf.header.samples) == 1:
                                    body = str(vf.header) + "".join(
                                        str(rec) for rec in vf
                                    )
                                else:
                                    body = None
                        except (OSError, ValueError):
                            body = None
                        finally:
                            _pysam.set_verbosity(prev)
                    if body is not None:
                        text = bool(kwargs.get("text") or kwargs.get("encoding"))
                        out_stream, out_data = _deliver_stream(
                            kwargs.get("stdout"),
                            body,
                            text=text,
                            fallback_stream=None,
                        )
                        err_stream, err_data = _deliver_stream(
                            None
                            if kwargs.get("stderr") == subprocess.STDOUT
                            else kwargs.get("stderr"),
                            "",
                            text=text,
                            fallback_stream=None,
                        )
                        return _ContextCompletedProcess(
                            [str(part) for part in cmd_list],
                            0,
                            out_stream,
                            err_stream,
                            stdout_data=out_data,
                            stderr_data=err_data,
                        )
        return prev_spawn(self, name, cmd, factory=factory, **kwargs)

    monkeypatch.setattr(process_registry.ProcessRegistry, "spawn", _spawn)


def _fast_write_fasta(path: Path, contigs: dict[str, str]) -> Path:
    if _pysam is None:
        return write_fasta(path, contigs)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for name, seq in contigs.items():
        lines.append(f">{name}\n")
        for start in range(0, len(seq), 80):
            lines.append(seq[start : start + 80] + "\n")
    path.write_bytes("".join(lines).encode("utf-8"))
    with _PYSAM_LOCK:
        _pysam.faidx(str(path))
    return path


def _cached_split_vcf(
    tmp_path_factory: pytest.TempPathFactory,
    ref: str,
    alts: str,
    keep_origin: bool,
) -> Path:
    cache_dir = shared_basetemp_cache(tmp_path_factory, "vcf_protein_norm_splits")
    key = hashlib.sha256(f"{ref}|{alts}|{keep_origin}".encode()).hexdigest()[:16]
    cached = cache_dir / f"{key}.vcf"
    if cached.is_file():
        return cached
    cache_dir.mkdir(parents=True, exist_ok=True)
    with build_lock(str(cache_dir / f"{key}.lock")):
        if cached.is_file():
            return cached
        source = cache_dir / f"{key}.{os.getpid()}.src.vcf"
        staged = cache_dir / f"{key}.{os.getpid()}.split.vcf"
        try:
            source.write_text(
                _HEADER.replace("DOMAINS", "DOMAINS|ALLELE_NUM")
                + _record(
                    "chr1", "200", ".", ref, alts, "40", "PASS", ".", "GT", "1/2"
                ),
                encoding="utf-8",
            )
            provenance = ["--old-rec-tag", "OLD_MULTIALLELIC"] if keep_origin else []
            run_command([
                get_tool_path("bcftools"), "norm", "-m", "-any", *provenance,
                "-o", str(staged), str(source),
            ])  # fmt: skip
            os.replace(staged, cached)
        finally:
            source.unlink(missing_ok=True)
            staged.unlink(missing_ok=True)
    return cached


@needs_htslib
def test_1622_protein_fields_follow_the_picked_alt_and_transcript(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.vcf"
    source.write_text(
        _HEADER.replace("DOMAINS", "DOMAINS|ALLELE_NUM")
        + _record(
            "chr1", "100", ".", "AC", "AT,T", "40", "PASS",
            "CSQ=AT|missense_variant|ENST2|1|7/70|Pfam:PF1&Gene3D:3.1&"
            "Pfam:PF1&missing|1,AT|missense_variant|ENST1||91|Pfam:OTHER|1,"
            "T|frameshift_variant|ENST3|1|51||2",
            "GT", "1/2",
        )
        + _record(
            "chr1", "200", ".", "AC", "AT,T", "40", "PASS",
            "CSQ=T|missense_variant|ENST3|1|51|Pfam:OTHER"
            ";ANN=T|stop_gained|HIGH|GENE|G|transcript|NM_2|protein_coding|"
            "1/2|c.9G>T|p.Trp3Ter|9/250|9/210|3/70",
            "GT", "1/2",
        )
        + _record(
            "chr1", "250", ".", "AG", "AT,C", "40", "PASS",
            "ANN=T|missense_variant|MODERATE|GENE|G|transcript|NM_2|"
            "protein_coding|1/2|c.12G>T|p.Trp4Leu|12/250|12/210|4/70",
            "GT", "1/2",
        )
        + _record(
            "chr1", "270", ".", "AA", "AT", "40", "PASS",
            "CSQ=AT|missense_variant|ENST2|1|9|Pfam:PF1",
            "GT", "0/1",
        )
        + _record(
            "chr1", "300", ".", "C", "T", "40", "PASS",
            "ANN=T|stop_gained|HIGH|GENE|G|transcript|NM_2|protein_coding|"
            "1/2|c.9G>T|p.Trp3Ter|9/250|9/210|3/70",
            "GT", "0/1",
        ),
        encoding="utf-8",
    )  # fmt: skip
    split = tmp_path / "split.vcf"
    reference = _fast_write_fasta(
        tmp_path / "ref.fa",
        {"chr1": "A" * 100 + "C" + "A" * 99 + "C" + "A" * 49 + "G" + "A" * 48 + "C"},
    )
    # Left-normalizing AC>AT gives C>T, the literal ALT of its sibling.
    run_command([
        get_tool_path("bcftools"), "norm", "-f", str(reference), "-m", "-any", "--old-rec-tag",
        "OLD_MULTIALLELIC", "-o", str(split), str(source),
    ])  # fmt: skip
    out = tmp_path / "result"
    result = api.vcf.export(api.VcfExportParams(input=split, outdir=out))
    expected = [
        ("51", "51", ""),
        ("7", "7", "Pfam:PF1&Gene3D:3.1"),
        ("3", "3", ""),
        ("", "", ""),
        ("", "", ""),
        ("4", "4", ""),
        ("9", "9", "Pfam:PF1"),
        ("3", "3", ""),
    ]
    assert [
        tuple(row[name] for name in _COLUMNS)
        for row in _tsv(out / "split_variants.tsv").values()
    ] == expected
    with closing(sqlite3.connect(out / "split_variants.sqlite")) as db:
        rows = db.execute(
            "SELECT protein_position, protein_position_end, domains "
            "FROM variants ORDER BY rowid"
        ).fetchall()
    assert rows == [
        (51, 51, None),
        (7, 7, "Pfam:PF1&Gene3D:3.1"),
        (3, 3, None),
        (None, None, None),
        (None, None, None),
        (4, 4, None),
        (9, 9, "Pfam:PF1"),
        (3, 3, None),
    ]
    assert str(result.metrics["protein_annotation_fields"]).split(",") == [
        "CSQ/Protein_position",
        "ANN/AA.pos / AA.length",
        "CSQ/DOMAINS",
    ]
    pq = pytest.importorskip("pyarrow.parquet")
    api.vcf.export(
        api.VcfExportParams(
            input=split, outdir=out, table_format="parquet", no_sqlite=True
        )
    )
    parquet = pq.read_table(out / "split_variants.parquet", columns=list(_COLUMNS))
    assert [tuple(row.values()) for row in parquet.to_pylist()] == rows


@needs_htslib
def test_1622_coordinates_are_not_guessed_from_uncertain_or_other_annotations(
    tmp_path: Path,
) -> None:
    cases = [
        ("inframe_deletion", "8-10/70", ("8", "10")),
        ("inframe_insertion", "8-7", ("", "")),
        ("stop_lost", "71/70", ("71", "71")),
        ("missense_variant", "?-12/70", ("", "")),
        ("missense_variant", "4-8/nonsense", ("", "")),
        ("missense_variant", "9223372036854775808", ("", "")),
        ("synonymous_variant", "7", ("", "")),
        ("missense_variant", "", ("", "")),
    ]
    source = tmp_path / "source.vcf"
    source.write_text(
        _HEADER
        + "".join(
            _record(
                "chr1", str(i), ".", "A", "G", "40", "PASS",
                f"CSQ=G|{effect}|ENST1|1|{position}|"
                ",G|missense_variant|ENST2||200|Pfam:OTHER"
                ";ANN=G|missense_variant|MODERATE|GENE|G|transcript|NM_2|"
                "protein_coding|1/2|c.9A>G|p.Gln3Arg|9/250|9/210|3/70",
                "GT", "0/1",
            )
            for i, (effect, position, _) in enumerate(cases, start=1)
        )
        + _record(
            "chr1", "100", ".", "C", "G", "40", "PASS",
            "CSQ=T|missense_variant|ENST1|1|200|Pfam:OTHER",
            "GT", "0/1",
        )
        + _record(
            "chr1", "200", ".", "A", "AA,AAA", "40", "PASS",
            "CSQ=AA|frameshift_variant|ENST1|1|42|Pfam:OTHER",
            "GT", "1/2",
        )
        + _record(
            "chr1", "250", ".", "ANGT", "ANCT", "40", "PASS",
            "CSQ=C|missense_variant|ENST1|1|6|Pfam:PF1",
            "GT", "0/1",
        ),
        encoding="utf-8",
    )  # fmt: skip
    result = api.vcf.export(api.VcfExportParams(input=source, outdir=tmp_path))
    tsv = next(o.path for o in result.outputs if o.role == "variant_table")
    assert [
        tuple(row[name] for name in _COLUMNS) for row in _tsv(Path(tsv)).values()
    ] == [
        *[(*expected, "") for _, _, expected in cases],
        ("", "", ""),
        ("", "", ""),
        ("42", "42", "Pfam:OTHER"),
        ("6", "6", "Pfam:PF1"),
    ]


@needs_htslib
@pytest.mark.parametrize(
    ("ref", "alts", "tag", "spelling", "number", "owner"),
    [
        ("AAGT", "AACT,C", "CSQ", "C", "1", "AACT"),
        ("AAGT", "C,AACT", "CSQ", "C", "2", "AACT"),
        ("AAGT", "AACT,C", "CSQ", "C", "", None),
        ("AAGT", "AACT,AATT", "CSQ", "C", "", "AACT"),
        ("AAGT", "AACT,AATT", "CSQ", "AACT", "", "AACT"),
        ("AT", "A,ATTT", "CSQ", "-", "", "A"),
        ("A", "T", "ANN", "T-chr1:123456_A>G", "", "T"),
        ("A", "T,G", "ANN", "T", "", "T"),
    ],
    ids=[
        "csq-retained-first",
        "csq-retained-second",
        "csq-ambiguous",
        "csq-minimized",
        "csq-untrimmed",
        "csq-indel",
        "ann-compound",
        "ann-simple",
    ],
)
def test_1622_annotation_allele_identity_survives_splitting(
    tmp_path: Path,
    ref: str,
    alts: str,
    tag: str,
    spelling: str,
    number: str,
    owner: str | None,
) -> None:
    source = tmp_path / "source.vcf"
    header = _HEADER.replace("DOMAINS", "DOMAINS|ALLELE_NUM") if number else _HEADER
    consequence = "frameshift_variant" if spelling == "-" else "missense_variant"
    if tag == "CSQ":
        domain = "Pfam:PF1"
        annotation = f"CSQ={spelling}|{consequence}|ENST1|1|6|{domain}"
        if number:
            annotation += f"|{number}"
    else:
        domain = ""
        entry = (
            f"{spelling}|{consequence}|MODERATE|GENE|G|transcript|ENST1|"
            "protein_coding|1/2|c.16A>T|p.Thr6Ser|16/250|16/210|6/70"
        )
        if "," not in alts:
            entry = (
                "G-chr1:123456_A>T|stop_gained|HIGH|OTHER|G|transcript|ENST9," + entry
            )
        annotation = "ANN=" + entry
    source.write_text(
        header
        + _record(
            "chr1", "200", ".", ref, alts, "40", "PASS",
            annotation, "GT", "1/2" if "," in alts else "0/1",
        ),
        encoding="utf-8",
    )  # fmt: skip
    split = tmp_path / "split.vcf"
    run_command([
        get_tool_path("bcftools"), "norm", "-m", "-any", "--old-rec-tag",
        "OLD_MULTIALLELIC", "-o", str(split), str(source),
    ])  # fmt: skip
    for vcf in (source, split):
        api.vcf.export(api.VcfExportParams(input=vcf, outdir=tmp_path))
        rows = _tsv(tmp_path / f"{vcf.stem}_variants.tsv")
        columns = ("transcript_id", "consequence", *_COLUMNS)
        assert {
            alt: tuple(row[name] for name in columns) for (_, alt), row in rows.items()
        } == {
            alt: ("ENST1", consequence, "6", "6", domain) if alt == owner else ("",) * 5
            for alt in alts.split(",")
        }


@needs_htslib
@pytest.mark.parametrize(
    ("ref", "alts", "target", "entries", "keep_origin", "annotated"),
    [
        pytest.param("A", "C,G", "G", (("G", "1"),), True, True, id="fresh-alt-2"),
        pytest.param("A", "C,G", "G", (("C", "1"),), True, False, id="retained-alt-1"),
        pytest.param("AAGT", "AACT,C", "C", (("C", "1"),), True, False, id="ambiguous"),
        pytest.param(
            "AT", "ATTT,A", "A", (("-", "1"),), True, True, id="fresh-deletion"
        ),
        pytest.param(
            "A",
            "C,G,T",
            "G",
            (("G", "1"), ("T", "3")),
            True,
            False,
            id="original-numbers",
        ),
        pytest.param(
            "A", "C,G", "G", (("G", "1"), ("C", "1")), True, False, id="mixed-ownership"
        ),
        pytest.param(
            "A", "C,G", "G", (("G", "1"),), False, True, id="tagless-matching"
        ),
        pytest.param(
            "A", "C,G", "G", (("C", "1"),), False, False, id="tagless-nonmatching"
        ),
    ],
)
def test_1622_vep_numbering_after_split(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    ref: str,
    alts: str,
    target: str,
    entries: tuple[tuple[str, str], ...],
    keep_origin: bool,
    annotated: bool,
) -> None:
    split = _cached_split_vcf(tmp_path_factory, ref, alts, keep_origin)

    consequence = "frameshift_variant" if target == "A" else "missense_variant"
    csq = "CSQ=" + ",".join(
        f"{allele}|{consequence}|ENST1|1|6|Pfam:PF1|{number}"
        for allele, number in entries
    )
    vep = tmp_path / "vep.vcf"
    with (
        split.open(encoding="utf-8") as records,
        vep.open("w", encoding="utf-8") as out,
    ):
        for line in records:
            if line.startswith("#"):
                out.write(line)
                continue
            fields = line.rstrip("\n").split("\t")
            if fields[4] == target:
                fields[7] = csq if fields[7] == "." else f"{fields[7]};{csq}"
            out.write(_record(*fields))

    api.vcf.export(api.VcfExportParams(input=vep, outdir=tmp_path))
    rows = _tsv(tmp_path / "vep_variants.tsv")
    columns = ("transcript_id", "consequence", *_COLUMNS)
    assert {
        alt: tuple(row[name] for name in columns) for (_, alt), row in rows.items()
    } == {
        alt: ("ENST1", consequence, "6", "6", "Pfam:PF1")
        if annotated and alt == target
        else ("",) * 5
        for alt in alts.split(",")[:2]
    }
