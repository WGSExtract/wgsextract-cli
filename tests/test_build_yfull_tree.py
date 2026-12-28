"""scripts/build_yfull_tree.py turns a YTree release into Yleaf data modules: the
YFull tree and its YBrowse-derived marker tables (#359, #503)."""

import contextlib
import gzip
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

from scripts.build_yfull_tree import write_pack
from tests.vep_pgs_helpers import atomic_fixture_cache, shared_basetemp_cache
from wgsextract_cli.core.liftover_chains import ChainSource

ROOT = Path(__file__).resolve().parents[1]
SIZE = 100
YTREE = {
    "id": "",
    "children": [
        {
            "id": "R",
            "snps": "M1",
            "children": [
                {
                    "id": "R1",
                    "snps": "M2/M2b, M3/M3x, M9",
                    "children": [{"id": "R1a", "snps": "M4"}, {"id": "R1*"}],
                }
            ],
        }
    ],
}
# GRCh38 sites: M3's aliases disagree, M9 is not in YBrowse.
YBROWSE = [
    ("M1", 10, "A", "G"),
    ("M2", 30, "C", "T"),
    ("M2b", 30, "C", "T"),
    ("M3", 40, "G", "A"),
    ("M3x", 41, "G", "A"),
    ("M4", 50, "G", "A"),
    ("M5", 60, "A", "AT"),
]


def _fasta(path: Path, bases: dict[int, str], length: int) -> Path:
    sequence = ["N"] * length
    for pos, base in bases.items():
        sequence[pos - 1] = base
    path.write_text(f">chrY\n{''.join(sequence)}\n", encoding="utf-8")
    subprocess.run(["samtools", "faidx", str(path)], check=True)
    return path


_TEMPLATE_NAMES = (
    "YTree",
    "snps_hg38.csv",
    "chains",
    "hg38.fa",
    "hg38.fa.fai",
    "hg19.fa",
    "hg19.fa.fai",
    "t2t.fa",
    "t2t.fa.fai",
    "major_tables",
    "previous.tar.gz",
)


def _populate_inputs(root: Path) -> None:
    ytree = root / "YTree"
    (ytree / "ytree").mkdir(parents=True)
    with zipfile.ZipFile(ytree / "ytree/tree_1.0.0.zip", "w") as archive:
        archive.writestr("tree_1.0.0.json", json.dumps(YTREE))
    (ytree / "LICENSE.md").write_text("CC BY 4.0\n", encoding="utf-8")
    git = ["git", "-C", str(ytree), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "tree"], check=True)
    ybrowse = root / "snps_hg38.csv"
    ybrowse.write_text(
        "seqid,source,type,start,end,Name,allele_anc,allele_der\n"
        + "".join(
            f"chrY,point,snp,{pos},{pos},{name},{anc},{der}\n"
            for name, pos, anc, der in YBROWSE
        ),
        encoding="utf-8",
    )
    # hg19 is GRCh38 shifted by 10; T2T is GRCh38 reverse-complemented.
    chains = root / "chains"
    chains.mkdir()
    hg19_chain = chains / "to-hg19.chain"
    hg19_chain.write_text(
        f"chain 1 chrY {SIZE} + 0 {SIZE} chrY {SIZE + 10} + 10 {SIZE + 10} 1\n{SIZE}\n\n",
        encoding="utf-8",
    )
    t2t_chain = chains / "to-t2t.chain"
    t2t_chain.write_text(
        f"chain 1 chrY {SIZE} + 0 {SIZE} chrY {SIZE} - 0 {SIZE} 2\n{SIZE}\n\n",
        encoding="utf-8",
    )
    _fasta(root / "hg38.fa", {10: "A", 30: "C", 50: "G"}, SIZE)
    # M4's hg19 reference base is neither allele, so hg19 drops it.
    _fasta(root / "hg19.fa", {20: "A", 40: "C", 60: "T"}, SIZE + 10)
    _fasta(root / "t2t.fa", {91: "T", 71: "G", 51: "C"}, SIZE)
    tables = root / "major_tables"
    tables.mkdir()
    (tables / "Intermediates.txt").write_text("R\nR~\n", encoding="utf-8")
    previous = {
        "positions": {"snp_groups": {"snp_groups": 3}},
        "builds": {
            build: {"markers": count}
            for build, count in (("hg38", 3), ("hg19", 2), ("t2t", 3))
        },
    }
    write_pack(
        {"build_info.json": json.dumps(previous).encode()}, root / "previous.tar.gz"
    )


def _args_for(root: Path) -> list[str]:
    return [
        "--ytree", str(root / "YTree"), "--version", "1.0.0",
        "--ybrowse", str(root / "snps_hg38.csv"),
        "--ybrowse-date", "2026-11-05", "--chains", str(root / "chains"),
        "--ref-hg38", str(root / "hg38.fa"),
        "--ref-hg19", str(root / "hg19.fa"), "--ref-t2t", str(root / "t2t.fa"),
        "--major-tables", str(root / "major_tables"),
        "--previous-positions", str(root / "previous.tar.gz"),
        "--previous-positions-sha256", hashlib.sha256((root / "previous.tar.gz").read_bytes()).hexdigest(),
    ]  # fmt: skip


def _inputs(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory | None = None
) -> list[str]:
    if tmp_path_factory is None:
        _populate_inputs(tmp_path)
        return _args_for(tmp_path)
    template = atomic_fixture_cache(
        shared_basetemp_cache(tmp_path_factory, "build-yfull-tree"),
        json.dumps({"size": SIZE, "ytree": YTREE, "ybrowse": YBROWSE}).encode(),
        source_files=(Path(__file__),),
        tools=("git", "samtools"),
        names=_TEMPLATE_NAMES,
        build=_populate_inputs,
    )
    for name in _TEMPLATE_NAMES:
        src = template / name
        dst = tmp_path / name
        if src.is_dir():
            shutil.copytree(src, dst, copy_function=shutil.copy2)
        else:
            shutil.copy2(src, dst)
    return _args_for(tmp_path)


MODULES = {"tree": "yfull-tree", "positions": "yfull-ybrowse-positions"}


def _run(
    args: list[object], *, toy_chains: bool = True
) -> subprocess.CompletedProcess[str]:
    import scripts.build_yfull_tree as builder

    str_args = [str(arg) for arg in args]
    orig_argv = sys.argv
    orig_chains = builder.CHAINS
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    returncode = 0
    try:
        sys.argv = ["scripts/build_yfull_tree.py", *str_args]
        if toy_chains:
            folder = Path(str_args[str_args.index("--chains") + 1])
            builder.CHAINS = {
                build: ChainSource(
                    name,
                    (),
                    hashlib.sha256((folder / name).read_bytes()).hexdigest(),
                )
                for build, name in (
                    ("hg19", "to-hg19.chain"),
                    ("t2t", "to-t2t.chain"),
                )
            }
        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            try:
                builder.main()
            except SystemExit as exc:
                if exc.code is None or exc.code == 0:
                    returncode = 0
                elif isinstance(exc.code, int):
                    returncode = exc.code
                else:
                    stderr_buf.write(f"{exc.code}\n")
                    returncode = 1
    finally:
        builder.CHAINS = orig_chains
        sys.argv = orig_argv
    return subprocess.CompletedProcess(
        [sys.executable, "scripts/build_yfull_tree.py", *str_args],
        returncode,
        stdout_buf.getvalue(),
        stderr_buf.getvalue(),
    )


def _build(args: list[str], output: Path) -> dict[str, dict[str, bytes]]:
    result = _run([*args, "--output", output])
    assert result.returncode == 0, result.stderr
    modules = {}
    for module, folder in MODULES.items():
        with tarfile.open(output / f"{folder}-1.0.0.tar.gz") as pack:
            modules[module] = {
                member.name: pack.extractfile(member).read()  # type: ignore[union-attr]
                for member in pack.getmembers()
            }
    return modules


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
def test_issue1168_reference_filter_does_not_hide_recurrence_in_build_audit(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    args = _inputs(tmp_path, tmp_path_factory)
    with (tmp_path / "snps_hg38.csv").open("a", encoding="utf-8") as stream:
        stream.write("chrY,point,snp,10,10,M9,C,T\n")
    args += ["--ref-haplogroup-hg38", "R1"]
    positions = _build(args, tmp_path / "out")["positions"]
    info = json.loads(positions["build_info.json"])["builds"]["hg38"]
    assert info["reference_mismatch"] == 1
    assert info["polarity"]["recurrent_not_audited"] == 2
    assert info["polarity"]["path_ref_ancestral"] == 1  # M2, not M1
    assert b"\tM1\t" in positions["hg38/new_positions.txt"]
    assert b"\tM9\t" not in positions["hg38/new_positions.txt"]


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
def test_modules_hold_tree_and_build_marker_tables_reproducibly(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    args = _inputs(tmp_path, tmp_path_factory)
    built = _build(args, tmp_path / "a")
    tree, files = built["tree"], built["positions"]

    # Issue #503: the CC-BY-4.0 tree module holds no YBrowse-derived data.
    assert sorted(tree) == ["LICENSE-YTree.md", "build_info.json", "tree.json"]
    assert json.loads(tree["build_info.json"])["license"] == "CC-BY-4.0"
    assert b"YBrowse" not in tree["tree.json"] + tree["build_info.json"]
    assert sorted(files) == [
        "NOTICE-YBrowse.md",
        "build_info.json",
        *(
            f"{b}/new_positions{k}.txt"
            for b in ("hg19", "hg38", "t2t")
            for k in ("", "_ancient")
        ),
    ]
    assert json.loads(tree["tree.json"]) == {
        'ROOT (Y-Chromosome "Adam")': ["R"],
        "R": ["R1"],
        "R1": ["R1a"],
        "R1a": [],
    }
    assert files["hg38/new_positions.txt"].decode() == (
        "chrY\tM1\tR\t10\tA->G\tA\tG\n"
        "chrY\tM2\tR1\t30\tC->T\tC\tT\n"
        "chrY\tM4\tR1a\t50\tG->A\tG\tA\n"
    )
    # Deamination-like C->T and G->A markers are not used for ancient DNA.
    assert files["hg38/new_positions_ancient.txt"].decode() == (
        "chrY\tM1\tR\t10\tA->G\tA\tG\n"
    )
    assert files["hg19/new_positions.txt"].decode() == (
        "chrY\tM1\tR\t20\tA->G\tA\tG\nchrY\tM2\tR1\t40\tC->T\tC\tT\n"
    )
    # Reverse-strand liftover complements the alleles.
    assert files["t2t/new_positions.txt"].decode() == (
        "chrY\tM4\tR1a\t51\tC->T\tC\tT\n"
        "chrY\tM2\tR1\t71\tG->A\tG\tA\n"
        "chrY\tM1\tR\t91\tT->C\tT\tC\n"
    )
    info = json.loads(files["build_info.json"])
    assert info["positions"]["snp_groups"] == {
        "snp_groups": 5,
        "conflicting_sites": 1,
        "no_ybrowse_site": 1,
    }
    assert info["builds"]["hg19"]["reference_mismatch"] == 1
    assert (
        info["references"]["hg38"]["md5"]
        == hashlib.md5(
            "".join(
                {10: "A", 30: "C", 50: "G"}.get(i, "N") for i in range(1, SIZE + 1)
            ).encode()
        ).hexdigest()
    )
    # The YBrowse snapshot is released verbatim so the pack can be rebuilt.
    snapshot = tmp_path / "a/ybrowse-snps_hg38-2026-11-05.csv.gz"
    assert (
        gzip.decompress(snapshot.read_bytes())
        == (tmp_path / "snps_hg38.csv").read_bytes()
    )
    assert info["positions"]["archive"]["sha256"] == (
        hashlib.sha256(snapshot.read_bytes()).hexdigest()
    )
    assert b"CC-BY-SA Thomas Krahn YSEQ" in files["NOTICE-YBrowse.md"]

    _build(args, tmp_path / "b")
    entry = json.loads((tmp_path / "a/trees_entry.json").read_text(encoding="utf-8"))
    # PR #902 review: a refresh rewrote "CC-BY-SA" without "version not stated"
    # and kept the previous release's terms.
    assert "version not stated" in entry["license"]
    assert entry["source"].split("/blob/")[1].split("/")[0] in entry["terms"]
    for module, folder in MODULES.items():
        first = (tmp_path / f"a/{folder}-1.0.0.tar.gz").read_bytes()
        assert (tmp_path / f"b/{folder}-1.0.0.tar.gz").read_bytes() == first
        pins = entry["modules"][module]
        assert pins["folder"] == folder
        assert pins["sha256"] == hashlib.sha256(first).hexdigest()
        assert (
            pins["files"]["build_info.json"]["sha256"]
            == hashlib.sha256(built[module]["build_info.json"]).hexdigest()
        )
    assert entry["modules"]["tree"]["files"]["tree.json"]["sha256"] == (
        hashlib.sha256(tree["tree.json"]).hexdigest()
    )
    sums = (tmp_path / "a/SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert [line.split()[1] for line in sums] == [
        "yfull-tree-1.0.0.tar.gz",
        "yfull-tree-1.0.0.build_info.json",
        "yfull-ybrowse-positions-1.0.0.tar.gz",
        "yfull-ybrowse-positions-1.0.0.build_info.json",
        "LICENSE-YTree.md",
        "NOTICE-YBrowse.md",
        "ybrowse-snps_hg38-2026-11-05.csv.gz",
    ]


def _untracked_tree(tmp_path: Path) -> None:
    ytree = tmp_path / "YTree"
    subprocess.run(["git", "-C", ytree, "rm", "-q", "--cached", "ytree/tree_1.0.0.zip"])
    subprocess.run(
        ["git", "-C", ytree, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "drop"],
        check=True,
    )  # fmt: skip


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
@pytest.mark.parametrize(
    ("breakage", "message"),
    [
        # A tree without one of Yleaf's QC1 backbone groups.
        (
            lambda t: (t / "major_tables/Intermediates.txt").write_text(
                "R\nQ\n", encoding="utf-8"
            ),
            "['Q']",
        ),
        # PR #451 review: an empty --major-tables used to pass the check.
        (lambda t: (t / "major_tables/Intermediates.txt").unlink(), "missing or empty"),
        # PR #451 review: an uncommitted tree has no provenance to record.
        (_untracked_tree, "is not committed"),
        # Upstream returned HTTP 200 with an empty CSV during the 14.08.0 refresh.
        (lambda t: (t / "snps_hg38.csv").write_bytes(b""), "No YTree markers resolved"),
    ],
)
def test_unverifiable_inputs_are_rejected(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    breakage: Callable[[Path], object],
    message: str,
) -> None:
    args = _inputs(tmp_path, tmp_path_factory)
    breakage(tmp_path)
    result = _run([*args, "--output", tmp_path / "out"])
    assert result.returncode != 0 and message in result.stderr
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
def test_2609_a_chain_other_than_the_bootstrap_pin_is_refused(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Only the chains reference bootstrap v1 ships (by SHA-256) lift markers."""
    from wgsextract_cli.core.liftover_chains import GRCH38_TO_GRCH37_CHAIN

    args = _inputs(tmp_path, tmp_path_factory)

    # Keep one real standalone-script invocation to verify __main__ entrypoint.
    result = subprocess.run(
        [sys.executable, ROOT / "scripts/build_yfull_tree.py", *args,
         "--output", tmp_path / "out"],
        capture_output=True, text=True, encoding="utf-8",
    )  # fmt: skip
    assert result.returncode != 0
    assert "GRCh38_to_GRCh37.chain.gz is missing" in result.stderr
    assert not (tmp_path / "out").exists()

    # PR #2676 review: a file under the canonical name is still refused unless
    # its bytes match the bootstrap pin.
    chains = tmp_path / "chains"
    impostor = chains / GRCH38_TO_GRCH37_CHAIN.name
    impostor.write_bytes((chains / "to-hg19.chain").read_bytes())
    result = _run([*args, "--output", tmp_path / "out"], toy_chains=False)
    assert result.returncode != 0
    assert f"expected {GRCH38_TO_GRCH37_CHAIN.sha256}" in result.stderr
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
@pytest.mark.parametrize(
    ("input_file", "message"),
    [("snps_hg38.csv", "resolved_positions: 3 -> 1"), ("hg19.fa", "hg19: 2 -> 1")],
)
def test_refuses_large_marker_drops(tmp_path, tmp_path_factory, input_file, message):
    args = _inputs(tmp_path, tmp_path_factory)
    if input_file == "snps_hg38.csv":
        snapshot = tmp_path / input_file
        snapshot.write_text(
            "\n".join(snapshot.read_text(encoding="utf-8").splitlines()[:2]) + "\n",
            encoding="utf-8",
        )
    else:
        _fasta(tmp_path / input_file, {20: "A", 40: "G", 60: "T"}, SIZE + 10)
    result = _run([*args, "--output", tmp_path / "out"])
    assert result.returncode != 0
    assert message in result.stderr
    assert "limit 10%" in result.stderr
    assert not (tmp_path / "out").exists()
    accepted = _run(
        [*args, "--max-marker-drop-percent", "80", "--output", tmp_path / "out"]
    )
    assert accepted.returncode == 0, accepted.stderr


@pytest.mark.skipif(not shutil.which("samtools"), reason="samtools required")
def test_tree_is_read_as_committed_not_from_the_working_copy(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # PR #451 review: an edited working-copy ZIP must not ship under the commit's URL.
    args = _inputs(tmp_path, tmp_path_factory)
    committed = _build(args, tmp_path / "a")["tree"]
    with zipfile.ZipFile(tmp_path / "YTree/ytree/tree_1.0.0.zip", "w") as archive:
        archive.writestr("tree_1.0.0.json", json.dumps({"id": "", "children": []}))
    (tmp_path / "YTree/LICENSE.md").write_text("Edited copy\n", encoding="utf-8")
    assert _build(args, tmp_path / "b")["tree"] == committed
