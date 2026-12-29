"""One input that mixes naming styles turns accession names off for the run."""

import gzip
import struct
from argparse import Namespace
from pathlib import Path

import pytest

from wgsextract_cli.commands.vcf import caller_ploidy
from wgsextract_cli.core import chromosomes as c
from wgsextract_cli.core import execution_context, read_scope
from wgsextract_cli.core.accession_scope import (
    accession_scope,
    contig_names,
    reads_differently,
)
from wgsextract_cli.core.variant_files import check_header_build

GRCH38 = ["NC_000001.11", "NC_000023.11", "NC_012920.1"]


@pytest.mark.parametrize(
    ("names", "usable"),
    [
        (GRCH38, True),
        (["CM000663.2", "J01415.2", "KI270706.1", "chr1_KI270706v1_random"], True),
        (["NC_000015.10"], True),
        (["NC_000001.10", "NC_001807.4"], True),
        (["NC_060925.1", "CP068254.1"], True),
        (["chr1", "chrM"], True),  # no accession to misread
        (["chr1", "NC_012920.1"], False),
        (["1", "NC_000002.12"], False),
        (["CHRX", "NC_000002.12"], False),
        (["NC_000001.10", "NC_000002.12"], False),
        (["NC_000001.11", "NC_000002.99"], False),
        (["NC_000001.9", "NC_012920.1"], False),
        (["NC_060925.1", "NC_012920.1"], False),
        (["NC_000001.11", "NC_001807.4"], False),
        (["NC_000001.11", "CP068254.1"], False),
        (["NC_012920.1"], False),
        (["chr1", "CP086568.1"], False),  # HG002's chrX
    ],
)
def test_a_file_uses_accessions_throughout_or_not_at_all(names, usable):
    assert c.accession_names_usable(names) is usable


def _vcf(path: Path, names: list[str]) -> Path:
    contigs = "".join(f"##contig=<ID={name}>\n" for name in names)
    path.write_text(
        f"##fileformat=VCFv4.2\n{contigs}#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _fasta(path: Path, names: list[str]) -> Path:
    path.write_text("", encoding="utf-8")
    Path(f"{path}.fai").write_text(
        "".join(f"{name}\t4\t9\t4\t5\n" for name in names), encoding="utf-8"
    )
    return path


def test_an_unusable_input_turns_accession_names_off(tmp_path):
    vcf = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _fasta(tmp_path / "ref.fa", ["chr1", "NC_012920.1"])
    assert list(contig_names(vcf)) == GRCH38
    with accession_scope({"input": vcf, "ref": None}):
        assert c.accession_chromosome("NC_000001.11") == "1"
        # A step of the run can turn them off, not on again.
        with accession_scope({"input": str(vcf), "ref": mixed}):
            with accession_scope({"input": vcf}):
                assert not c.accession_names_enabled()
        assert c.accession_names_enabled()
    with accession_scope({"inputs": [vcf, mixed]}):
        assert not c.accession_names_enabled()
    with accession_scope({"callset": [f"a={vcf}", f"b={mixed}"]}):
        assert not c.accession_names_enabled()
    with accession_scope({"output": mixed, "input": vcf}):
        assert c.accession_names_enabled()


def test_accessions_are_plain_names_when_off():
    with execution_context.bound(accession_names=False):
        assert c.accession_chromosome("NC_000001.11") is None
        assert c.accession_length("NC_000001.11") is None
        assert c.accession_builds(GRCH38) == set()
        assert c.chromosome_accessions("1") == ()
        assert c.strip_chr_prefix("NC_000001.11") == "NC_000001.11"
        assert c.match_chromosome_name("chr1", GRCH38) is None
        assert c.match_chromosome_name("NC_000001.11", ["chr1"]) is None
        assert c.match_chromosome_name(GRCH38[0], GRCH38) == GRCH38[0]
        assert c.chromosome_rename_mapping(GRCH38, ["chr1", "chrX", "chrM"]) == []
        assert not c.different_assemblies("NC_000001.10", "NC_000001.11")
        header = "##contig=<ID=NC_012920.1>\n"
        check_header_build(header, {"chr1": 248387328, "chrM": 16569}, "--ref")
    assert c.accession_chromosome("NC_000001.11") == "1"


def test_both_entry_points_apply_the_rule(tmp_path):
    from wgsextract_cli.api._runtime import _run
    from wgsextract_cli.api._specs.consensus import ConsensusHfastaParams
    from wgsextract_cli.cli.dispatch import _run_handler

    uniform = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _vcf(tmp_path / "b.vcf", ["chr1", "NC_012920.1"])
    for path, expected in ((uniform, True), (mixed, False)):
        seen: list[bool] = []

        def body(_params, seen=seen):
            thread = execution_context.context_thread(
                target=lambda: seen.append(c.accession_names_enabled())
            )
            thread.start()
            thread.join()

        _run_handler(Namespace(func=body, input=str(path), command="info"))
        error = _run(
            ConsensusHfastaParams(
                target="y", input=str(path), outdir=str(tmp_path / "o")
            ),
            body,
            None,
            None,
            True,
        )[1]
        assert (error, seen) == (None, [expected, expected])


def test_names_are_read_from_alignments_and_consensus_files(tmp_path):
    names = ["chr1", "NC_012920.1"]
    header = "".join(f"@SQ\tSN:{name}\tLN:100\n" for name in names).encode()
    references = b"".join(
        struct.pack("<i", len(name) + 1)
        + name.encode()
        + b"\0"
        + struct.pack("<i", 100)
        for name in names
    )
    bam = tmp_path / "a.bam"
    bam.write_bytes(
        gzip.compress(
            b"BAM\1"
            + struct.pack("<i", len(header))
            + header
            + struct.pack("<i", len(names))
            + references
        )
    )
    consensus = tmp_path / "a.cfa"
    consensus.write_text(
        "".join(f">{name}\nACGT\n" for name in names), encoding="utf-8", newline="\n"
    )
    Path(f"{consensus}.fai").write_text(
        "chr1\t4\t6\t4\t5\nNC_012920.1\t4\t24\t4\t5\n", encoding="utf-8"
    )
    assert list(contig_names(bam)) == names
    assert list(contig_names(consensus)) == names
    assert not list(contig_names(tmp_path / "missing.bam"))


def test_callers_give_a_genbank_y_no_sex_when_off():
    assert caller_ploidy._sex_contig("CM000686.2") == "Y"
    with execution_context.bound(accession_names=False):
        assert caller_ploidy._sex_contig("CM000686.2") is None
        assert caller_ploidy._sex_contig("NC_000024.10") == "Y"


def test_the_scan_reads_indexes_only_with_permission(tmp_path, monkeypatch):
    mixed = ["chr1", "NC_012920.1"]
    fasta = _fasta(tmp_path / "ref.fa", mixed)
    consensus = _fasta(tmp_path / "a.cfa", mixed)
    vcf = _vcf(tmp_path / "a.vcf.gz", ["chr1"])
    Path(f"{vcf}.tbi").write_bytes(_tbi(["chr1", "NC_000015.10"]))
    paths = (fasta, consensus, vcf)
    assert [len(list(contig_names(path))) for path in paths] == [2, 2, 3]
    real_open, opened = Path.open, []
    monkeypatch.setattr(
        execution_context,
        "is_unapproved_online_only",
        lambda path: str(path).endswith((".fai", ".tbi")),
    )
    monkeypatch.setattr(
        Path,
        "open",
        lambda self, *a, **k: opened.append(self) or real_open(self, *a, **k),
    )
    real_gzip_open = gzip.open

    def permitted_gzip_open(path, *args, **kwargs):
        assert not str(path).endswith((".fai", ".tbi")), f"read {path}"
        return real_gzip_open(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", permitted_gzip_open)
    assert [list(contig_names(path)) for path in paths] == [[], [], ["chr1"]]
    assert not [path for path in opened if path.suffix in {".fai", ".tbi"}]


def _tbi(names: list[str]) -> bytes:
    listed = b"".join(name.encode() + b"\0" for name in names)
    return gzip.compress(
        b"TBI\1"
        + struct.pack("<8i", len(names), 2, 1, 2, 0, 35, 0, len(listed))
        + listed
    )


@pytest.mark.parametrize("suffix", [".tbi", ".csi"])
def test_an_index_can_show_contigs_the_header_leaves_out(tmp_path, suffix):
    vcf = _vcf(tmp_path / "a.vcf.gz", ["chr1"])
    raw = _tbi(["chr1", "NC_000015.10"])
    if suffix == ".csi":
        aux = gzip.decompress(raw)[8:]
        raw = gzip.compress(b"CSI\1" + struct.pack("<3i", 14, 5, len(aux)) + aux)
    Path(f"{vcf}{suffix}").write_bytes(raw)
    with accession_scope({"input": vcf}):
        assert not c.accession_names_enabled()


def test_a_mixed_input_does_not_leave_its_reading_of_another_file_behind(tmp_path):
    from wgsextract_cli.commands.inspect.runner import _load_cache, _save_cache
    from wgsextract_cli.core import sample_workspace
    from wgsextract_cli.core.sample_workspace import WORKSPACE_FILE

    folder = tmp_path / "genome"
    folder.mkdir()
    (folder / WORKSPACE_FILE).write_text("", encoding="utf-8")
    uniform = _vcf(folder / "a.vcf", GRCH38)
    mixed = _fasta(tmp_path / "ref.fa", ["chr1", "NC_012920.1"])

    def stored(arguments) -> tuple[bool, bool]:
        with accession_scope(arguments):
            fact = sample_workspace.record(
                "sex", uniform, "Unknown", method="test", confidence="low"
            )
            return fact, _save_cache(str(tmp_path / "cache.json"), {})

    assert stored({"input": uniform, "ref": mixed}) == (False, False)
    with accession_scope({"input": mixed}):  # a step of a run that is off
        assert stored({"input": uniform}) == (False, False)
    assert stored({"input": uniform}) == (True, True)
    # Nor does it reuse what a run that read the accessions stored.
    signature = {"size": 1}
    cache = tmp_path / "cache.json"
    cache.write_text('{"input_signature": {"size": 1}}', encoding="utf-8")
    workspace = sample_workspace.workspace_for(uniform)
    assert workspace is not None
    for arguments, reused in (
        ({"input": uniform}, True),
        ({"input": uniform, "ref": mixed}, False),
    ):
        with accession_scope(arguments):
            detected = sample_workspace.resolve("sex", uniform, lambda: ("Male", None))
            assert detected == ("Unknown" if reused else "Male")
            assert bool(_load_cache(str(cache), signature)) is reused
    workspace.set_overrides({"sex": "Female"}, uniform)
    with accession_scope({"input": uniform, "ref": mixed}):
        assert sample_workspace.resolve("sex", uniform, lambda: ("Male", None)) == (
            "Female"
        )
    # A mixed file is read the same way in every run, so its results may be kept.
    assert stored({"input": mixed})[1]


def test_a_step_is_not_resumed_when_its_input_is_read_differently(tmp_path):
    from wgsextract_cli.core.steps import ResumePolicy, Step, StepJournal

    uniform = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _fasta(tmp_path / "ref.fa", ["chr1", "NC_012920.1"])
    output = tmp_path / "out.txt"
    step = Step("count", inputs={"input": uniform}, outputs=[output], params={})

    def reran(arguments) -> bool:
        with (
            accession_scope(arguments),
            StepJournal(tmp_path / "steps.json", "test", ResumePolicy()) as journal,
        ):
            decision = journal.decide(step)
            if decision.run:
                with journal.running(decision):
                    output.write_text("done", encoding="utf-8")
            return decision.run

    both = {"input": uniform, "extra": mixed}
    alone = {"input": uniform}
    # The last run knows of its input only from the step, as with a file list.
    runs = [reran(a) for a in (both, both, alone, alone, {"extra": mixed})]
    assert runs == [True, False, True, False, True]


def test_a_step_reads_names_only_with_permission(tmp_path, monkeypatch):
    vcf = _vcf(tmp_path / "a.vcf", GRCH38)
    with execution_context.bound(accession_names=False):
        assert reads_differently([vcf])
        with monkeypatch.context() as patch:
            patch.setattr(read_scope, "may_follow", lambda _: False)
            assert not reads_differently([vcf])
        monkeypatch.setattr(
            execution_context, "is_unapproved_online_only", lambda _: True
        )
        assert not reads_differently([vcf])


def test_a_damaged_index_does_not_hide_the_declared_names(tmp_path):
    vcf = _vcf(tmp_path / "a.vcf.gz", ["chr1", "NC_012920.1"])
    good = _tbi(["chr1"])
    for damaged in (b"", b"garbage", good[:20], gzip.compress(b"TBI\1")):
        Path(f"{vcf}.tbi").write_bytes(damaged)
        assert list(contig_names(vcf)) == ["chr1", "NC_012920.1"]


def test_child_commands_inherit_the_decision(tmp_path):
    from wgsextract_cli.cli.dispatch import _run_handler
    from wgsextract_cli.cli.parser import build_parser
    from wgsextract_cli.core.config import config_args

    uniform = _vcf(tmp_path / "a.vcf", GRCH38)
    mixed = _fasta(tmp_path / "ref.fa", ["chr1", "NC_012920.1"])
    seen = []
    for extra in ({}, {"ref": mixed}):
        with accession_scope({"input": uniform, **extra}):
            inherited = config_args()
        args = build_parser()[0].parse_args(
            [*inherited, "vcf", "index", "--vcf-input", str(uniform)]
        )
        args.func = lambda _args: seen.append(
            (
                c.accession_names_enabled(),
                execution_context.current().share_measurements,
            )
        )
        _run_handler(args)
    assert seen == [(True, True), (False, False)]
