import os
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.fakes._subprocess_shim import _CompletedProcess, _deliver_stream
from tests.fast_htslib_queries import (
    _PYSAM_LOCK,
    _pysam,
    install_fast_htslib_queries,
)
from tests.htslib_helpers import needs_htslib, sam_to_bam, write_fasta
from tests.prepared_data import cacheable_tool
from tests.vep_pgs_helpers import bgzip_index_fast as bgzip_index
from wgsextract_cli.core import process_registry
from wgsextract_cli.core import utils as core_utils
from wgsextract_cli.core.alignment.metadata import get_vcf_build
from wgsextract_cli.core.builds import build_from_path
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.assets import (
    build_hint,
    fasta_build,
    select_reference_fasta,
)
from wgsextract_cli.core.ref_library.resolver import ReferenceLibrary


@pytest.fixture(scope="module", autouse=True)
def _fast_htslib() -> Iterator[None]:
    """Route read-only bcftools/tabix/samtools header queries through libhts (pysam)."""
    real_terminate = process_registry.terminate_trees

    def _safe_terminate(processes: Sequence[Any]) -> None:
        real = [
            proc
            for proc in processes
            if isinstance(getattr(proc, "pid", None), int) and proc.pid > 0
        ]
        if real:
            real_terminate(real)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(process_registry, "terminate_trees", _safe_terminate)
        monkeypatch.setattr(core_utils, "terminate_trees", _safe_terminate)
        for mod in list(sys.modules.values()):
            if getattr(mod, "terminate_trees", None) is real_terminate:
                monkeypatch.setattr(mod, "terminate_trees", _safe_terminate)

        try:
            resolved_tools: dict[str, Path] = {}
            for tool_name in ("bcftools", "tabix", "samtools"):
                configured = get_tool_path(tool_name)
                if configured and cacheable_tool(configured):
                    with suppress(OSError):
                        resolved_tools[tool_name] = Path(configured).resolve()
            bcftools_exe = resolved_tools.get("bcftools")
            tabix_exe = resolved_tools.get("tabix")
            samtools_exe = resolved_tools.get("samtools")
            real_spawn = process_registry.ProcessRegistry.spawn
            install_fast_htslib_queries(monkeypatch)
            fast_spawn = process_registry.ProcessRegistry.spawn

            if fast_spawn is not real_spawn or (
                samtools_exe is not None and _pysam is not None
            ):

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
                    if kwargs.get("env") is not None and not os.path.isabs(exe):
                        return real_spawn(self, name, cmd, factory=factory, **kwargs)
                    resolved = _resolve_exe(exe)
                    if resolved is None:
                        return real_spawn(self, name, cmd, factory=factory, **kwargs)
                    cmd_list = [str(part) for part in cmd]
                    if resolved == bcftools_exe and fast_spawn is not real_spawn:
                        if cmd_list[1] == "view":
                            if len(cmd_list) == 5 and set(cmd_list[2:4]) == {
                                "-h",
                                "--no-version",
                            }:
                                return fast_spawn(
                                    self,
                                    name,
                                    [
                                        cmd_list[0],
                                        "view",
                                        "--no-version",
                                        "-h",
                                        cmd_list[4],
                                    ],
                                    factory=factory,
                                    **kwargs,
                                )
                            return real_spawn(
                                self, name, cmd, factory=factory, **kwargs
                            )
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
                    if resolved == tabix_exe and fast_spawn is not real_spawn:
                        return fast_spawn(self, name, cmd, factory=factory, **kwargs)
                    if (
                        resolved == samtools_exe
                        and _pysam is not None
                        and len(cmd_list) == 5
                        and cmd_list[1] == "view"
                        and set(cmd_list[2:4]) == {"-H", "--no-PG"}
                    ):
                        cwd = kwargs.get("cwd")
                        stdin = kwargs.get("stdin")
                        same_cwd = (
                            cwd is None or Path(cwd).resolve() == Path.cwd().resolve()
                        )
                        target = cmd_list[4]
                        if (
                            same_cwd
                            and stdin in (None, subprocess.DEVNULL)
                            and target != "-"
                            and Path(target).is_file()
                        ):
                            with _PYSAM_LOCK:
                                prev = _pysam.set_verbosity(0)
                                try:
                                    with _pysam.AlignmentFile(target, "rb") as af:
                                        header_text = str(af.header)
                                except (OSError, ValueError):
                                    header_text = None
                                finally:
                                    _pysam.set_verbosity(prev)
                            if header_text is not None:
                                text = bool(
                                    kwargs.get("text") or kwargs.get("encoding")
                                )
                                out_stream, out_data = _deliver_stream(
                                    kwargs.get("stdout"),
                                    header_text,
                                    text=text,
                                    fallback_stream=None,
                                )
                                err_target = (
                                    None
                                    if kwargs.get("stderr") == subprocess.STDOUT
                                    else kwargs.get("stderr")
                                )
                                err_stream, err_data = _deliver_stream(
                                    err_target,
                                    "",
                                    text=text,
                                    fallback_stream=None,
                                )
                                return _CompletedProcess(
                                    cmd_list,
                                    0,
                                    out_stream,
                                    err_stream,
                                    stdout_data=out_data,
                                    stderr_data=err_data,
                                )
                    return real_spawn(self, name, cmd, factory=factory, **kwargs)

                monkeypatch.setattr(
                    process_registry.ProcessRegistry, "spawn", _guarded_spawn
                )

            yield
        finally:
            for mod in list(sys.modules.values()):
                if getattr(mod, "terminate_trees", None) is _safe_terminate:
                    mod.terminate_trees = real_terminate


@pytest.mark.parametrize(
    "name",
    [
        "notchm13.fa",
        "samplehg19.bam",
        "hg380.fa",
        "hs37d50.fa",
        "hg19backup.fa",
        "hg38p.fa",
        "hg38p14backup.fa",
    ],
)
def test_issue_1004_build_tokens_do_not_match_inside_other_words(name: str) -> None:
    assert build_from_path(name) is None


@pytest.mark.parametrize(
    ("text", "build"),
    [
        ("sample_GRCh38.bam", "hg38"),
        ("hg38p12.fa.gz", "hg38"),
        ("hg38p14.fa.gz", "hg38"),
        ("GRCh38p14.fa.gz", "hg38"),
        ("hs37d5.fa.gz", "hg19"),
        ("hs38DH.fa.gz", "hg38"),
        ("hs38d1s.fa.gz", "hg38"),
        ("hs38a.fna.gz", "hg38"),
        ("T2Tv20 chm13v2.0.fa.gz", "t2t"),
        ("Homo sapiens chromosome 1, GRCh38.p14 Primary Assembly", "hg38"),
        ("dna:chromosome chromosome:GRCh37:1:1:249250621:1", "hg19"),
        ("file:///references/Homo_sapiens.GRCh38.dna.primary_assembly.fa", "hg38"),
    ],
)
def test_issue_1004_build_tokens_preserve_reference_names_and_metadata(
    text: str, build: str
) -> None:
    assert build_from_path(text) == build


@needs_htslib
@pytest.mark.parametrize("parent", ["chm13", "hg19", "hs37d5"])
@pytest.mark.parametrize("kind", ["bam", "vcf"])
@pytest.mark.parametrize(
    ("name", "chr1_length", "expected"),
    [
        ("sample", 248956422, "hg38"),
        ("sample_GRCh38", 100, "hg38"),
        ("sample", 100, None),
    ],
    ids=["header-build", "filename-build", "unknown-stays-unknown"],
)
def test_issue_1004_input_under_misleading_parent_keeps_its_build(
    tmp_path: Path,
    parent: str,
    kind: str,
    name: str,
    chr1_length: int,
    expected: str | None,
) -> None:
    folder = tmp_path / parent / "data"
    folder.mkdir(parents=True)
    if kind == "bam":
        sample = sam_to_bam(
            ["@HD\tVN:1.6\tSO:coordinate", f"@SQ\tSN:chr1\tLN:{chr1_length}"],
            folder / f"{name}.bam",
        )
    else:
        vcf = folder / f"{name}.vcf"
        vcf.write_text(
            f"##fileformat=VCFv4.2\n##contig=<ID=chr1,length={chr1_length}>\n"
            "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
            encoding="utf-8",
        )
        sample = bgzip_index(vcf)
    library = tmp_path / parent / "library"
    library.mkdir()

    lib = ReferenceLibrary(library, input_path=sample, skip_full_search=True)

    assert lib.build == expected


@needs_htslib
@pytest.mark.parametrize("parent", ["chm13", "hg19", "hs37d5"])
@pytest.mark.parametrize(
    ("name", "expected"), [("GRCh38.fa", "hg38"), ("custom.fa", None)]
)
def test_issue_1004_fasta_under_misleading_parent_uses_only_its_name(
    tmp_path: Path, parent: str, name: str, expected: str | None
) -> None:
    fasta = write_fasta(tmp_path / parent / "genomes" / name, {"chrTest": "ACGT"})

    assert fasta_build(fasta) == expected
    assert build_hint(fasta) == (expected or "")


@pytest.mark.parametrize(
    ("folder", "expected"), [("GRCh38", "hg38"), ("library", None)]
)
def test_issue_1004_reference_folder_hint_excludes_ancestors(
    tmp_path: Path, folder: str, expected: str | None
) -> None:
    library = tmp_path / "hg19" / "chm13" / folder
    library.mkdir(parents=True)

    assert ReferenceLibrary(library, skip_full_search=True).build == expected


def test_issue_1004_reference_selection_ignores_parent_and_partial_tokens() -> None:
    candidates = ["/refs/hg19.fa", "/refs/notchm13.fa"]

    assert select_reference_fasta(candidates, "/chm13/sample.bam") == ""
    assert select_reference_fasta(candidates, "/hg19/sample_chm13.bam") == ""


@needs_htslib
@pytest.mark.parametrize("name", ["hg38p12.fa", "hg38p14.fa", "GRCh38p14.fa"])
def test_issue_1004_patch_suffix_preserves_reference_selection_and_mismatch_check(
    tmp_path: Path, name: str
) -> None:
    library = tmp_path / "references"
    fasta = write_fasta(library / name, {"chrTest": "ACGT"})
    sample = sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:249250621"],
        tmp_path / "sample.bam",
    )

    assert fasta_build(fasta) == "hg38"
    assert select_reference_fasta(
        ["/refs/hg19.fa", str(fasta)], "sample_hg38.bam"
    ) == str(fasta)

    lib = ReferenceLibrary(library, input_path=sample, skip_full_search=True)

    assert lib.build == "hg19"
    assert lib.fasta is None


@needs_htslib
@pytest.mark.parametrize(
    "metadata",
    [
        "##reference=file:///references/Homo_sapiens.GRCh38.dna.primary_assembly.fa",
        '##contig=<ID=chrTest,length=4,assembly="GRCh38.p14">',
        "##assembly=GRCh38",
    ],
)
def test_issue_1004_vcf_assembly_metadata_survives_path_fix(
    tmp_path: Path, metadata: str
) -> None:
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        f"##fileformat=VCFv4.2\n{metadata}\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )

    assert get_vcf_build(bgzip_index(vcf)) == "hg38"


@needs_htslib
@pytest.mark.parametrize(
    ("reference", "build"),
    [
        ("file:///data/chm13-project/ref.fa", None),
        ("/data/hg19 work/GRCh38.fa.gz", "hg38"),
        ("C:\\chm13\\hs37d5.fa.gz", "hg19"),
        ("GRCh38", "hg38"),
        # Contig assembly metadata still counts, with the usual preference.
        ('/refs/hs37d5.fa">\n##contig=<ID=chr2,length=9,assembly="GRCh38.p14"', "hg38"),
    ],
)
def test_vcf_reference_path_counts_only_its_file_name(
    tmp_path: Path, reference: str, build: str | None
) -> None:
    """bcftools writes the reference's full path; a folder named chm13 made
    VEP and PharmCAT treat a GRCh38 VCF as T2T (found certifying a worktree
    named chm13-tests-deep-tmp)."""
    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        f"##fileformat=VCFv4.2\n##reference={reference}\n"
        "##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    assert get_vcf_build(bgzip_index(vcf)) == build


@needs_htslib
def test_build_detected_from_a_folder_name_before_is_detected_again(
    tmp_path: Path,
) -> None:
    """Review of #1299: a build recorded when the folder decided it (version 1)
    outlived the fix, so VEP and PharmCAT kept rejecting the VCF."""
    from wgsextract_cli.core import sample_workspace

    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##reference=file:///chm13-project/GRCh38.fa\n"
        "##contig=<ID=chr1,length=1000>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    sample = bgzip_index(vcf)
    name = Path(sample).name
    fact = f'[detected."{name}".build'
    (tmp_path / sample_workspace.WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n[detected."{name}"]\n'
        f'fingerprint = "{sample_workspace.file_fingerprint(sample)}"\n'
        f'{fact}]\nvalue = "t2t"\nmethod = "VCF header contigs"\n'
        'confidence = "high"\nversion = 1\nby = "wgsextract 0.8"\n'
        'at = "2026-01-01T00:00:00+00:00"\n',
        encoding="utf-8",
        newline="\n",
    )
    library = tmp_path / "library"
    library.mkdir()
    lib = ReferenceLibrary(library, input_path=sample, skip_full_search=True)
    assert lib.build == "hg38"


@needs_htslib
def test_issue_1243_build_an_earlier_version_recorded_is_detected_again(
    tmp_path: Path,
) -> None:
    # A .vcf.bgz build recorded before it was read as a VCF must not stick.
    from wgsextract_cli.core import sample_workspace

    vcf = tmp_path / "sample.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n"
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
    )
    sample = bgzip_index(vcf, tmp_path / "sample.vcf.bgz")
    fact = '[detected."sample.vcf.bgz".build'
    (tmp_path / sample_workspace.WORKSPACE_FILE).write_text(
        f'schema = "{sample_workspace.SCHEMA_ID}"\n'
        '[detected."sample.vcf.bgz"]\n'
        f'fingerprint = "{sample_workspace.file_fingerprint(sample)}"\n'
        f'{fact}]\nvalue = "hg19"\nmethod = "alignment header contigs"\n'
        'confidence = "high"\nversion = 1\nby = "wgsextract 0.1"\n'
        'at = "2020-01-01T00:00:00+00:00"\n',
        encoding="utf-8",
        newline="\n",
    )
    library = tmp_path / "library"
    library.mkdir()

    lib = ReferenceLibrary(library, input_path=sample, skip_full_search=True)

    assert lib.build == "hg38"
