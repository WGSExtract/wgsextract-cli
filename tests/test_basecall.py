"""#342: `basecall` turns Nanopore POD5 signal into an unaligned BAM with ONT's
Dorado, an optional tool that is checked, never installed. Dorado is faked at
its boundary: it reads text "POD5" files and writes its BAM with real samtools.
"""

import json
import os
import platform
import random
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from tests._vcf_cli_helpers import fast_run_wgsextract
from tests.fake_tool_launchers import python_tool, require_bare_name_fakes
from tests.fakes.pixi import fake_pixi as fake_pixi
from tests.htslib_helpers import needs_tools, sam_to_bam, write_fasta
from tests.tool_version_cache import reuse_tool_versions as reuse_tool_versions
from wgsextract_cli import api
from wgsextract_cli.core.dependencies import clear_tool_caches
from wgsextract_cli.core.utils import run_command

pytestmark = [
    needs_tools("samtools"),
    pytest.mark.usefixtures("reuse_tool_versions"),
]

APPLE_SILICON = sys.platform == "darwin" and platform.machine() == "arm64"

# Like Dorado: models named for the run's chemistry are fetched into
# --models-directory; reads go to stdout as BAM, with the models in @RG DS and
# MM/ML for --modified-bases. A "POD5" here is lines of "<read id>\t<bases>";
# a read named split* is split in two, each half naming it in a pi tag.
_FAKE_DORADO = r"""
import json, os, subprocess, sys

argv = sys.argv[1:]
if argv == ["--version"]:
    print({version!r})
    sys.exit(0)
with open({log!r}, "a") as log:
    log.write(json.dumps(argv) + "\n")
assert argv[0] == "basecaller"
model, data = argv[1], argv[2]
opts, mods, i = {{}}, [], 3
while i < len(argv):
    if argv[i] == "--modified-bases":
        mods = argv[i + 1:]
        break
    if argv[i] == "--recursive":
        opts["recursive"], i = True, i + 1
    else:
        opts[argv[i]], i = argv[i + 1], i + 2
if not os.path.isdir(model):
    model = "dna_r10.4.1_e8.2_400bps_" + model.split("@")[0] + "@v5.0.0"
    os.makedirs(os.path.join(opts["--models-directory"], model), exist_ok=True)
files = [data]
if os.path.isdir(data):
    files = [os.path.join(d, f) for d, _, fs in os.walk(data) for f in fs
             if f.endswith(".pod5")]
wanted = None
if "--read-ids" in opts:
    wanted = set(open(opts["--read-ids"]).read().split())
modbase = ",".join(model + "_" + m + "@v2" for m in mods)
ds = "basecall_model=" + model + (" modbase_models=" + modbase if mods else "")
sam = ["@HD\tVN:1.6\tSO:unknown", "@RG\tID:run1_" + model + "\tPL:ONT\tDS:" + ds]
for path in files:
    for line in open(path):
        name, seq = line.split()
        if wanted is not None and name not in wanted:
            continue
        tags = "\tRG:Z:run1_" + model
        if mods and {modified}:
            tags += "\tMM:Z:C+m?,0;\tML:B:C,230"
        parts = [(name, seq, "")]
        if name.startswith("split"):
            half = len(seq) // 2
            parts = [(name + "-a", seq[:half], "\tpi:Z:" + name),
                     (name + "-b", seq[half:], "\tpi:Z:" + name)]
        for read, bases, pi in parts:
            sam.append(f"{{read}}\t4\t*\t0\t0\t*\t*\t0\t0\t{{bases}}\t"
                       f"{{'5' * len(bases)}}{{tags}}{{pi}}")
if {fail}:
    sys.stdout.buffer.write(b"partial")
    sys.exit("dorado: out of memory")
subprocess.run([{samtools!r}, "view", "-b", "-"], input="\n".join(sam) + "\n",
               text=True, check=True)
"""


_FAKE_DORADO_SH = r"""#!/bin/sh
set -eu
if [ "$#" -eq 1 ] && [ "$1" = "--version" ]; then
    printf '%s\n' {version}
    exit 0
fi
if [ "$#" -lt 3 ] || [ "$1" != "basecaller" ]; then
    echo "dorado: unexpected args: $*" >&2
    exit 2
fi
awk 'BEGIN {{
    printf "["
    for (i = 1; i < ARGC; i++) {{
        s = ARGV[i]
        gsub(/\\/, "\\\\", s)
        gsub(/"/, "\\\"", s)
        printf "%s\"%s\"", (i > 1 ? ", " : ""), s
    }}
    print "]"
}}' "$@" >> {log}
model="$2"
data="$3"
case "$model" in
    ""|-*)
        echo "dorado: invalid model operand: $model" >&2
        exit 2
        ;;
esac
case "$data" in
    ""|-*)
        echo "dorado: invalid data operand: $data" >&2
        exit 2
        ;;
esac
shift 3
models_dir=""
read_ids=""
recursive=0
mods=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --modified-bases)
            shift
            if [ "$#" -eq 0 ]; then
                echo "dorado: --modified-bases requires at least one value" >&2
                exit 2
            fi
            while [ "$#" -gt 0 ]; do
                case "$1" in
                    ""|-*)
                        echo "dorado: unknown flag after --modified-bases: $1" >&2
                        exit 2
                        ;;
                esac
                if [ -z "$mods" ]; then
                    mods="$1"
                else
                    mods="$mods $1"
                fi
                shift
            done
            break
            ;;
        --recursive)
            recursive=1
            shift
            ;;
        --models-directory)
            if [ "$#" -lt 2 ]; then
                echo "dorado: missing value for $1" >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    echo "dorado: invalid value for $1: $2" >&2
                    exit 2
                    ;;
            esac
            models_dir="$2"
            shift 2
            ;;
        --read-ids)
            if [ "$#" -lt 2 ]; then
                echo "dorado: missing value for $1" >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    echo "dorado: invalid value for $1: $2" >&2
                    exit 2
                    ;;
            esac
            read_ids="$2"
            shift 2
            ;;
        -x)
            if [ "$#" -lt 2 ]; then
                echo "dorado: missing value for $1" >&2
                exit 2
            fi
            case "$2" in
                ""|-*)
                    echo "dorado: invalid value for $1: $2" >&2
                    exit 2
                    ;;
            esac
            shift 2
            ;;
        *)
            echo "dorado: unknown flag: $1" >&2
            exit 2
            ;;
    esac
done
if [ ! -d "$model" ]; then
    model="dna_r10.4.1_e8.2_400bps_${{model%%@*}}@v5.0.0"
    if [ -n "$models_dir" ]; then
        mkdir -p "$models_dir/$model"
    fi
fi
if [ "{fail}" = "1" ]; then
    printf 'partial'
    echo "dorado: out of memory" >&2
    exit 1
fi
if [ -n "$read_ids" ] && [ ! -r "$read_ids" ]; then
    echo "dorado: cannot read --read-ids file: $read_ids" >&2
    exit 1
fi
if [ ! -e "$data" ]; then
    echo "dorado: input path does not exist: $data" >&2
    exit 1
fi
modbase=""
if [ -n "$mods" ]; then
    for m in $mods; do
        item="${{model}}_${{m}}@v2"
        if [ -z "$modbase" ]; then
            modbase="$item"
        else
            modbase="$modbase,$item"
        fi
    done
fi
ds="basecall_model=$model"
if [ -n "$modbase" ]; then
    ds="$ds modbase_models=$modbase"
fi
sam_tmp=$(mktemp)
list_tmp=$(mktemp)
trap 'rm -f "$sam_tmp" "$list_tmp"' EXIT
printf '@HD\tVN:1.6\tSO:unknown\n' > "$sam_tmp"
printf '@RG\tID:run1_%s\tPL:ONT\tDS:%s\n' "$model" "$ds" >> "$sam_tmp"
if [ -d "$data" ]; then
    find "$data" -type f -name '*.pod5' > "$list_tmp"
    sort -o "$list_tmp" "$list_tmp"
else
    printf '%s\n' "$data" > "$list_tmp"
fi
has_mods=0
if [ -n "$mods" ]; then
    has_mods=1
fi
while IFS= read -r path; do
    if [ ! -r "$path" ]; then
        echo "dorado: cannot read pod5 file: $path" >&2
        exit 1
    fi
    awk -v model="$model" -v has_mods="$has_mods" \
        -v modified="{modified}" -v read_ids="$read_ids" '
    BEGIN {{
        has_filter = (read_ids != "")
        if (has_filter) {{
            while ((rc = (getline line < read_ids)) > 0) {{
                n = split(line, toks)
                for (i = 1; i <= n; i++) wanted[toks[i]] = 1
            }}
            if (rc < 0) {{
                print "dorado: failed reading --read-ids: " read_ids > "/dev/stderr"
                exit 1
            }}
            close(read_ids)
        }}
    }}
    function emit(rname, bases, pi,    q, tags) {{
        q = bases
        gsub(/./, "5", q)
        tags = "\tRG:Z:run1_" model
        if (has_mods == 1 && modified == 1) {{
            tags = tags "\tMM:Z:C+m?,0;\tML:B:C,230"
        }}
        printf "%s\t4\t*\t0\t0\t*\t*\t0\t0\t%s\t%s%s%s\n", rname, bases, q, tags, pi
    }}
    NF >= 2 {{
        name = $1
        seq = $2
        if (has_filter && !(name in wanted)) next
        if (substr(name, 1, 5) == "split") {{
            half = int(length(seq) / 2)
            emit(name "-a", substr(seq, 1, half), "\tpi:Z:" name)
            emit(name "-b", substr(seq, half + 1), "\tpi:Z:" name)
        }} else {{
            emit(name, seq, "")
        }}
    }}' "$path" >> "$sam_tmp"
done < "$list_tmp"
{samtools} view -b "$sam_tmp"
"""


class FakeDorado:
    def __init__(
        self, bindir: Path, version="2.1.2+8b8fc5d", modified=True, fail=False
    ):
        self.log = bindir / "dorado-runs.jsonl"
        samtools = shutil.which("samtools") or "samtools"
        if sys.platform == "win32":
            self.path = python_tool(bindir, "dorado", _FAKE_DORADO.format(
                version=version, log=str(self.log), modified=modified, fail=fail,
                samtools=samtools,
            ))  # fmt: skip
        else:
            bindir.mkdir(parents=True, exist_ok=True)
            self.path = bindir / "dorado"
            self.path.write_text(
                _FAKE_DORADO_SH.format(
                    version=shlex.quote(version),
                    log=shlex.quote(str(self.log)),
                    modified=1 if modified else 0,
                    fail=1 if fail else 0,
                    samtools=shlex.quote(samtools),
                ),
                encoding="utf-8",
                newline="\n",
            )
            self.path.chmod(0o755)

    def runs(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [
            json.loads(line)
            for line in self.log.read_text(encoding="utf-8").splitlines()
        ]


@pytest.fixture
def dorado(tmp_path, monkeypatch):
    require_bare_name_fakes()
    bindir = tmp_path / "dorado" / "bin"
    fake = FakeDorado(bindir)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    clear_tool_caches()
    yield fake
    clear_tool_caches()


@pytest.fixture(scope="module")
def genome(tmp_path_factory: pytest.TempPathFactory):
    root = tmp_path_factory.mktemp("basecall-genome")
    rng = random.Random(342)
    seq = "".join(rng.choice("ACGT") for _ in range(20_000))
    return seq, write_fasta(root / "ref.fa", {"chr1": seq})


@pytest.fixture(scope="module")
def shared_pod5(tmp_path_factory: pytest.TempPathFactory, genome) -> Path:
    root = tmp_path_factory.mktemp("basecall-pod5")
    return _pod5(root / "run.pod5", _reads(genome[0]))


def _pod5(path: Path, reads: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(f"{name}\t{seq}\n" for name, seq in reads.items()), encoding="utf-8"
    )
    return path


def _reads(seq: str) -> dict[str, str]:
    return {f"read{i}": seq[i * 4000 : i * 4000 + 3000] for i in range(4)}


def _view(path, *opts):
    out = run_command(["samtools", "view", *opts, str(path)], capture_output=True)
    return [line.split("\t") for line in out.stdout.splitlines()]


def _basecall(tmp_path, source, **params):
    params.setdefault("download", True)
    params.setdefault("models_dir", tmp_path / "models")
    params.setdefault("device", "cpu")
    params.setdefault("outdir", tmp_path / "out")
    return api.reads.basecall(api.ReadsBasecallParams(input=source, **params))


def test_1052_basecall_model_selection_requires_explicit_download(tmp_path):
    source = _pod5(tmp_path / "fake.pod5", {"fake": "ACGT"})
    with pytest.raises(api.CommandFailed) as refused:
        _basecall(tmp_path, source, download=False)
    assert refused.value.exit_code == 3
    assert "--download" in str(refused.value)
    assert "Oxford Nanopore" in str(refused.value)


def _codes(result):
    return {w.code: w.details for w in result.warnings}


@needs_tools("minimap2")
def test_modified_bases_survive_into_the_aligned_bam(tmp_path, genome, dorado):
    """#342: the unaligned BAM keeps Dorado's MM/ML tags, and `align` takes it
    as ONT reads (from its @RG PL:ONT) without being told the platform, keeping
    the basecaller models its read group names."""
    seq, ref = genome
    reads = _reads(seq)
    pod5 = _pod5(tmp_path / "pod5" / "flowcell.pod5", reads)

    result = _basecall(tmp_path, pod5, modified_bases="5mCG_5hmCG")

    bam = tmp_path / "out" / "flowcell.hac.5mCG_5hmCG.bam"
    [output] = result.outputs
    assert (Path(output.path), output.role) == (bam, "unaligned_reads")
    assert result.metrics["reads"] == result.metrics["reads_with_modifications"] == 4
    assert result.metrics["model"] == "dna_r10.4.1_e8.2_400bps_hac@v5.0.0"
    assert result.metrics["modbase_models"].endswith("_5mCG_5hmCG@v2")
    assert result.metrics["device"] == "cpu"
    assert "basecall_on_cpu" in _codes(result)
    # The model was fetched into the models folder, not the working folder.
    assert (tmp_path / "models" / "dna_r10.4.1_e8.2_400bps_hac@v5.0.0").is_dir()
    [argv] = dorado.runs()
    # contract: --modified-bases takes every value after it, so it must come
    # after the model and data positionals.
    assert argv[:3] == ["basecaller", "hac", str(pod5)]
    assert argv[-2:] == ["--modified-bases", "5mCG_5hmCG"]

    fast_run_wgsextract(
        "reads", "align", "--r1", str(bam), "--ref", str(ref), "--outdir",
        str(tmp_path / "aligned"), "--threads", "1", "--memory", "256M",
    )  # fmt: skip

    [aligned] = (tmp_path / "aligned").glob("*.bam")
    primary = _view(aligned, "-F", "0x904")
    assert sorted(r[0] for r in primary) == sorted(reads)
    assert {r[2] for r in primary} == {"chr1"}
    assert all("MM:Z:C+m?,0;" in r[11:] for r in primary)
    assert all(any(t.startswith("ML:B:C") for t in r[11:]) for r in primary)
    # The basecaller models stay named, for Clair3's model choice.
    header = run_command(
        ["samtools", "view", "-H", str(aligned)], capture_output=True
    ).stdout
    [read_group] = [line for line in header.splitlines() if line.startswith("@RG")]
    assert "PL:ONT" in read_group
    assert "basecall_model=dna_r10.4.1_e8.2_400bps_hac@v5.0.0" in read_group


def _align(bam, ref, outdir):
    fast_run_wgsextract(
        "reads", "align", "--r1", str(bam), "--ref", str(ref), "--outdir", str(outdir),
        "--threads", "1", "--memory", "256M",
    )  # fmt: skip
    [aligned] = Path(outdir).glob("*.bam")
    return aligned


def _read_group(bam):
    header = run_command(["samtools", "view", "-H", str(bam)], capture_output=True)
    [line] = [x for x in header.stdout.splitlines() if x.startswith("@RG")]
    return line


@needs_tools("minimap2")
def test_a_split_read_is_re_basecalled_after_alignment(tmp_path, genome, dorado):
    """#469 review: Dorado's split reads keep their parent (pi) through
    `align`, so a panel re-basecall of the aligned BAM asks Dorado for the
    POD5 read rather than the halves' names, which the POD5 does not have."""
    seq, ref = genome
    pod5 = _pod5(tmp_path / "run.pod5", {"split0": seq[1_000:7_000]})
    _basecall(tmp_path, pod5)
    aligned = _align(tmp_path / "out" / "run.hac.bam", ref, tmp_path / "aligned")
    assert {r[0] for r in _view(aligned)} == {"split0-a", "split0-b"}
    panel = tmp_path / "panel.bed"
    panel.write_text("chr1\t5000\t6000\n", encoding="utf-8")

    result = _basecall(
        tmp_path, pod5, regions_bed=panel, alignment=aligned, ref=ref,
        outdir=tmp_path / "panel",
    )  # fmt: skip

    assert "no_reads" not in _codes(result)
    assert {r[0] for r in _view(tmp_path / "panel" / "run.hac.subset.bam")} == {
        "split0-a",
        "split0-b",
    }


@needs_tools("minimap2", "bgzip")
def test_realign_keep_fastq_keeps_the_basecaller_models(
    tmp_path, genome, shared_pod5, dorado
):
    """#469 review: realigning through a kept FASTQ still names the Dorado
    models in the new read group, so Clair3 can choose its model."""
    _, ref = genome
    _basecall(tmp_path, shared_pod5)
    aligned = _align(tmp_path / "out" / "run.hac.bam", ref, tmp_path / "aligned")

    fast_run_wgsextract(
        "reads", "realign", "--input", str(aligned), "--ref", str(ref), "--keep-fastq",
        "--outdir", str(tmp_path / "re"), "--threads", "1", "--memory", "256M",
    )  # fmt: skip

    [realigned] = (tmp_path / "re").glob("*_aligned.bam")
    assert list((tmp_path / "re").glob("*.fastq.gz"))
    assert "basecall_model=dna_r10.4.1_e8.2_400bps_hac@v5.0.0" in _read_group(realigned)


def test_a_model_folder_takes_modified_bases(tmp_path, shared_pod5, dorado):
    """#469 review: a downloaded simplex model folder works with
    --modified-bases; Dorado finds the matching modification model."""
    model = tmp_path / "dna_r10.4.1_e8.2_400bps_hac@v5.0.0"
    model.mkdir()

    result = _basecall(tmp_path, shared_pod5, model=str(model), modified_bases="5mCG")

    assert result.metrics["reads_with_modifications"] == 4
    [argv] = dorado.runs()
    assert argv[1] == str(model)


def test_a_failed_dorado_leaves_no_bam(tmp_path, shared_pod5):
    """#469 review: a Dorado crash part-way leaves no truncated BAM behind
    for align to pick up."""
    fake = FakeDorado(tmp_path / "bin", fail=True)

    with pytest.raises(api.CommandFailed, match="Dorado failed"):
        _basecall(tmp_path, shared_pod5, dorado_path=str(fake.path))

    assert not list((tmp_path / "out").glob("*.bam*"))


def test_a_folder_is_basecalled_recursively(tmp_path, genome, dorado):
    seq, _ = genome
    reads = _reads(seq)
    _pod5(tmp_path / "pod5" / "a" / "1.pod5", dict(list(reads.items())[:2]))
    _pod5(tmp_path / "pod5" / "b" / "2.pod5", dict(list(reads.items())[2:]))

    result = _basecall(tmp_path, tmp_path / "pod5", model="fast")

    bam = tmp_path / "out" / "pod5.fast.bam"
    assert sorted(r[0] for r in _view(bam)) == sorted(reads)
    assert "--recursive" in dorado.runs()[0]
    assert "reads_with_modifications" not in result.metrics


def test_reads_named_in_a_list_are_basecalled_alone(tmp_path, shared_pod5, dorado):
    ids = tmp_path / "ids.txt"
    ids.write_text("read1\nread3\n", encoding="utf-8")

    result = _basecall(tmp_path, shared_pod5, read_ids=ids)

    bam = tmp_path / "out" / "run.hac.subset.bam"
    assert sorted(r[0] for r in _view(bam)) == ["read1", "read3"]
    assert result.metrics["reads"] == 2


def test_a_read_list_matching_nothing_warns(tmp_path, shared_pod5, dorado):
    ids = tmp_path / "ids.txt"
    ids.write_text("not-in-this-run\n", encoding="utf-8")

    result = _basecall(tmp_path, shared_pod5, read_ids=ids)

    assert result.metrics["reads"] == 0
    assert "no_reads" in _codes(result)


def test_panel_reads_are_re_basecalled_by_their_pod5_id(
    tmp_path, genome, shared_pod5, dorado
):
    """--regions-bed with --alignment re-basecalls the reads mapped in the
    panel, naming a read Dorado split by its parent (pi tag), the ID its signal
    has in the POD5; unmapped and off-panel reads are left out."""
    _, ref = genome

    def record(name, flag, pos, extra=""):
        chrom, at = ("*", 0) if flag & 4 else ("chr1", pos)
        return (
            f"{name}\t{flag}\t{chrom}\t{at}\t{60 if chrom != '*' else 0}\t"
            f"{'100M' if chrom != '*' else '*'}\t*\t0\t0\t{'A' * 100}\t{'5' * 100}"
            f"{extra}"
        )

    aligned = sam_to_bam(
        [
            "@HD\tVN:1.6\tSO:coordinate",
            "@SQ\tSN:chr1\tLN:20000",
            "@RG\tID:r\tPL:ONT\tSM:s",
            record("read0", 0, 1_000),
            record("child-of-read2", 0, 1_200, "\tpi:Z:read2"),
            record("read1", 0, 15_000),
            record("read3", 4, 0),
        ],
        tmp_path / "aligned.bam",
    )
    panel = tmp_path / "panel.bed"
    panel.write_text("chr1\t900\t2000\n", encoding="utf-8")

    result = _basecall(
        tmp_path,
        shared_pod5,
        model="sup",
        regions_bed=panel,
        alignment=aligned,
        ref=ref,
    )

    bam = tmp_path / "out" / "run.sup.subset.bam"
    assert sorted(r[0] for r in _view(bam)) == ["read0", "read2"]
    assert {i.role for i in result.inputs} >= {"alignment", "regions_bed"}


def test_a_panel_without_mapped_reads_is_refused(tmp_path, shared_pod5, dorado):
    aligned = sam_to_bam(
        ["@HD\tVN:1.6\tSO:coordinate", "@SQ\tSN:chr1\tLN:20000"],
        tmp_path / "aligned.bam",
    )
    panel = tmp_path / "panel.bed"
    panel.write_text("chr1\t900\t2000\n", encoding="utf-8")

    with pytest.raises(api.CommandFailed, match="no mapped reads"):
        _basecall(tmp_path, shared_pod5, regions_bed=panel, alignment=aligned)
    assert dorado.runs() == []


def test_missing_modification_tags_warn(tmp_path, shared_pod5, monkeypatch):
    """A model without the requested modification calls writes no MM/ML;
    the run says so rather than leaving methylation pileup to find nothing."""
    fake = FakeDorado(tmp_path / "bin", modified=False)

    result = _basecall(
        tmp_path, shared_pod5, modified_bases="6mA", dorado_path=str(fake.path)
    )

    assert result.metrics["reads_with_modifications"] == 0
    assert _codes(result)["no_modification_tags"] == {"modifications": "6mA"}


def test_a_missing_dorado_says_how_to_install_it(tmp_path, shared_pod5, request):
    from tests.fake_tool_launchers import only_tools

    only_tools(request, "samtools")
    clear_tool_caches()

    with pytest.raises(api.CommandFailed, match="nanoporetech/dorado"):
        _basecall(tmp_path, shared_pod5)


def test_dorado_before_1_0_is_refused(tmp_path, shared_pod5):
    old = FakeDorado(tmp_path / "bin", version="0.9.6+abc")

    with pytest.raises(api.CommandFailed, match="0.9.6 is too old"):
        _basecall(tmp_path, shared_pod5, dorado_path=str(old.path))
    assert old.runs() == []


def test_fast5_is_refused_with_how_to_convert_it(tmp_path, dorado):
    fast5 = tmp_path / "reads" / "batch0.fast5"
    fast5.parent.mkdir()
    fast5.write_bytes(b"\x89HDF")

    for source in (fast5, fast5.parent):
        with pytest.raises(api.CommandFailed, match="pod5 convert fast5"):
            _basecall(tmp_path, source)
    assert dorado.runs() == []


@pytest.mark.skipif(APPLE_SILICON, reason="auto picks Metal on Apple silicon")
@pytest.mark.parametrize(("gpus", "device"), [("", "cpu"), ("GPU 0: A100", "cuda:all")])
def test_auto_device_uses_an_nvidia_gpu_only_when_one_is_listed(
    tmp_path, shared_pod5, dorado, gpus, device
):
    bindir = tmp_path / "dorado" / "bin"
    if sys.platform == "win32":
        python_tool(bindir, "nvidia-smi", f"print({gpus!r})")
    else:
        smi = bindir / "nvidia-smi"
        smi.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'if [ "$#" -ne 1 ] || [ "$1" != "-L" ]; then\n'
            '    echo "nvidia-smi: unknown args: $*" >&2\n'
            "    exit 2\n"
            "fi\n"
            f"printf '%s\\n' {shlex.quote(gpus)}\n",
            encoding="utf-8",
            newline="\n",
        )
        smi.chmod(0o755)
    clear_tool_caches()

    result = _basecall(tmp_path, shared_pod5, device="auto")

    [argv] = dorado.runs()
    # contract: -x is Dorado's device; the CPU is a fallback, never a GPU guess.
    assert argv[argv.index("-x") + 1] == device
    assert ("basecall_on_cpu" in _codes(result)) == (device == "cpu")
