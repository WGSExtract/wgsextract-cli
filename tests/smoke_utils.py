import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tests.cli_helpers import run_cli
from tests.home_isolation import isolated_home_env, state_directory_setting
from wgsextract_cli.core.file_lock import build_lock
from wgsextract_cli.core.utils import run_command

REPO_ROOT = Path(__file__).resolve().parent.parent

_TOOL_CACHE: dict[str, bool] = {}
# Set once a shared probe fails; later checks then probe one tool each.
_BATCH_UNUSABLE = False
# The tools the smoke modules check; the first check probes them together.
_SMOKE_TOOLS = (
    "bcftools",
    "bgzip",
    "bwa",
    "bwa-mem2",
    "deepvariant",
    "freebayes",
    "gatk",
    "haplogrep3",
    "samtools",
    "tabix",
    "vep",
)
_AVAILABILITY_PROBE = """
import json, sys
from wgsextract_cli.core.dependencies import get_tool_path

def found(tool):
    try:
        return bool(get_tool_path(tool))
    except Exception:
        return False

print(json.dumps([found(tool) for tool in sys.argv[1:]]))
"""


def check_tool(tool_name: str) -> bool:
    """Whether the CLI, run the way these tests run it (an isolated home and no
    PIXI_EXE, see conftest), can find a tool: on PATH or in a Pixi environment."""
    global _BATCH_UNUSABLE
    if tool_name not in _TOOL_CACHE:
        tools = [tool_name]
        if not _BATCH_UNUSABLE:
            tools += [t for t in _SMOKE_TOOLS if t not in {*_TOOL_CACHE, tool_name}]
        try:
            found = _probe_availability(tools)
        except (subprocess.SubprocessError, OSError):
            if len(tools) == 1:
                raise
            found = None
        if found is None and len(tools) > 1:
            # A failed shared report says nothing about the other tools, so
            # each one is checked on its own from now on.
            _BATCH_UNUSABLE = True
            tools = [tool_name]
            found = _probe_availability(tools)
        # As before batching, a lone check that fails counts as missing.
        _TOOL_CACHE.update(zip(tools, found or [False], strict=True))
    return _TOOL_CACHE[tool_name]


def _probe_availability(tools: list[str]) -> list[bool] | None:
    """One isolated child's answer for each tool, or None if it gave none."""
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, **isolated_home_env(Path(home))}
        # conftest's _fresh_tool_caches hides it from every test, too.
        env.pop("PIXI_EXE", None)
        result = subprocess.run(
            [sys.executable, "-c", _AVAILABILITY_PROBE, *tools],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )
    lines = result.stdout.strip().splitlines()
    if result.returncode != 0 or not lines:
        return None
    try:
        found = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(found, list) or len(found) != len(tools):
        return None
    if not all(isinstance(answer, bool) for answer in found):
        return None
    return found


def vep_cache_dir(ref: str | Path | None) -> Path:
    """Where the CLI looks for the VEP cache when --vep-cache isn't given."""
    from wgsextract_cli.api._specs.data import DataCheckParams

    return DataCheckParams(dataset="vep", ref=ref and Path(ref)).cache_root()


def yleaf_tables_cached(build: str, tree: str = "yfull") -> bool:
    """Keep optional real-data smoke tests from downloading large tables."""
    from wgsextract_cli.core.ref_library.assets import resolve_reference_library
    from wgsextract_cli.ydna.yleaf_native.data import manifest
    from wgsextract_cli.ydna.yleaf_native.trees import module_root, tree_metadata

    metadata = manifest()
    library = Path(resolve_reference_library()) / "yleaf"
    root = library / metadata["upstream"]["tag"]
    tree_meta = tree_metadata(tree)
    # Data modules carry their own tree and marker tables; others use Yleaf's.
    needed = [
        root / name for name in metadata["archives"]["hg_prediction_tables"]["files"]
    ] + (
        [
            module_root(tree, module, library.parent) / name
            for module, spec in tree_meta["modules"].items()
            for name in spec["files"]
        ]
        if tree_meta["data"] == "modules"
        else [root / name for name in metadata["archives"][build]["files"]]
    )
    return all(path.is_file() for path in needed)


def verify_bam(file_path: str, allow_empty: bool = False) -> bool:
    """Verifies that a BAM file exists and is valid using samtools quickcheck."""
    if not os.path.exists(file_path):
        print(f"File missing: {file_path}")
        return False
    if allow_empty and os.path.getsize(file_path) == 0:
        return True
    if not check_tool("samtools"):
        return allow_empty or os.path.getsize(file_path) > 0

    from wgsextract_cli.core.dependencies import get_tool_path

    result = run_command(
        [get_tool_path("samtools"), "quickcheck", file_path], check=False
    )
    return result.returncode == 0


def verify_vcf(file_path: str, allow_empty: bool = False) -> bool:
    """Verifies that a VCF file exists and is valid using bcftools view -h."""
    if not os.path.exists(file_path):
        print(f"File missing: {file_path}")
        return False

    if not check_tool("bcftools"):
        return os.path.getsize(file_path) > 0

    from wgsextract_cli.core.dependencies import get_tool_path

    result = run_command(
        [get_tool_path("bcftools"), "view", "-h", file_path],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        print(f"VCF header check failed: {file_path}")
        return False

    if not allow_empty:
        # Check if it has any variant lines (not starting with #)
        try:
            if file_path.endswith(".gz"):
                import gzip

                with gzip.open(file_path, "rt", encoding="utf-8") as f:
                    for line in f:
                        if not line.startswith("#"):
                            return True
            else:
                with open(file_path, encoding="utf-8") as f:
                    for line in f:
                        if not line.startswith("#"):
                            return True
            print(f"VCF has no variant lines: {file_path}")
            return False
        except Exception:
            return False
    return True


def verify_fastq(file_path: str) -> bool:
    """Basic check if a file is a valid FASTQ."""
    if not os.path.exists(file_path):
        return False
    try:
        if file_path.endswith(".gz"):
            import gzip

            with gzip.open(file_path, "rt", encoding="utf-8") as f:
                lines = [next(f) for _ in range(4)]
        else:
            with open(file_path, encoding="utf-8") as f:
                lines = [next(f) for _ in range(4)]
        identifier, sequence, separator, quality = (
            line.rstrip("\r\n") for line in lines
        )
        return (
            identifier.startswith("@")
            and len(identifier) > 1
            and separator.startswith("+")
            and bool(sequence)
            and len(sequence) == len(quality)
        )
    except (StopIteration, OSError, UnicodeError):
        print(f"FASTQ is empty or malformed: {file_path}")
        return False


def assert_file_contains(file_path: str, pattern: str) -> bool:
    """Checks if a file contains a specific string pattern."""
    if not os.path.exists(file_path):
        return False
    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
            return pattern in content
    except Exception:
        return False


def assert_log_contains(stderr: str, pattern: str) -> None:
    """Asserts that the CLI log (stderr) contains a specific message."""
    assert pattern in stderr


def ensure_fake_data(fake_dir: str, coverage: float = 10.0) -> None:
    """Generate the shared synthetic inputs, or complete an existing dataset."""
    directory = Path(fake_dir).resolve()
    bam = directory / "fake.bam"
    ref = directory / "fake_ref.fa"
    vcf = directory / "fake.vcf.gz"
    cram = directory / "fake.cram"
    indexes = {
        bam: (".bai", ["samtools", "index", "-o"]),
        ref: (".fai", ["samtools", "faidx", "--fai-idx"]),
        vcf: (".tbi", ["bcftools", "index", "--tbi", "--output"]),
    }
    required = [
        *indexes,
        *(Path(f"{path}{suffix}") for path, (suffix, _) in indexes.items()),
        cram,
        Path(f"{cram}.crai"),
    ]
    lock = Path(f"{directory}.lock")
    # Do not accept files still being written by another test worker or session.
    if all(path.is_file() for path in required) and not lock.exists():
        return

    directory.mkdir(parents=True, exist_ok=True)
    with build_lock(str(lock)):
        if all(path.is_file() for path in required):
            return
        # Stage repairs so an interrupted builder cannot leave partial files
        # that the next worker would accept as complete.
        with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
            staging = Path(scratch)
            _normalize_fake_data_names(ref, vcf, staging)
            if not all(path.is_file() for path in indexes):
                # Rebuild the base files together so the VCF describes the BAM's reads.
                _generate_fake_data(directory, coverage)
                _normalize_fake_data_names(ref, vcf, staging)
            for path, (suffix, command) in indexes.items():
                index = Path(f"{path}{suffix}")
                if path.is_file() and not index.is_file():
                    staged_index = staging / index.name
                    run_command([*command, staged_index, path])
                    staged_index.replace(index)
            _repair_fake_cram(cram, bam, ref, staging)
        if missing := [path.name for path in required if not path.is_file()]:
            raise RuntimeError(
                f"Incomplete fake data in {directory}: {', '.join(missing)}"
            )


def _normalize_fake_data_names(ref: Path, vcf: Path, staging: Path) -> None:
    for path, pattern, suffix in (
        (ref, "fake_ref_hg38_*.fa", ".fai"),
        (vcf, "fake_*.vcf.gz", ".tbi"),
    ):
        if path.is_file():
            continue
        candidate = next(path.parent.glob(pattern), None)
        if candidate is not None:
            staged = staging / path.name
            shutil.copy(candidate, staged)
            Path(f"{path}{suffix}").unlink(missing_ok=True)
            staged.replace(path)


def _generate_fake_data(directory: Path, coverage: float) -> None:
    # Callers may isolate the home without a config (the e2e suites), which
    # would record this run in the checkout's state/ (#979).
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        config = Path(scratch) / "config.toml"
        config.write_text(state_directory_setting(Path(scratch)), encoding="utf-8")
        fake_dir = str(directory)
        rc, stdout, stderr = run_cli(
            ["--config", str(config), "dev", "fake-data", "--outdir", fake_dir]
            + ["--build", "hg38", "--seed", "42", "--coverage", str(coverage)]
            + ["--type", "all", "--ref", fake_dir]
        )
    if rc != 0:
        raise RuntimeError(f"dev fake-data failed ({rc}):\n{stdout}\n{stderr}")


def _repair_fake_cram(cram: Path, bam: Path, ref: Path, staging: Path) -> None:
    index = Path(f"{cram}.crai")
    needs_cram = not cram.is_file()
    if not needs_cram and index.is_file():
        return
    source = cram
    if needs_cram:
        source = staging / cram.name
        run_command(["samtools", "view", "-C", "-T", ref, "-o", source, bam])
    staged_index = staging / index.name
    run_command(["samtools", "index", "-o", staged_index, source])
    if needs_cram:
        index.unlink(missing_ok=True)
        source.replace(cram)
    staged_index.replace(index)


def setup_test_reference(tmp_path: str, ref_src: str) -> tuple[str, str]:
    """Sets up a reference genome in a temporary directory for testing."""
    ref_dir = os.path.join(tmp_path, "reference")
    os.makedirs(os.path.join(ref_dir, "genomes"), exist_ok=True)

    ref_name = os.path.basename(ref_src)
    ref_dst = os.path.join(ref_dir, "genomes", ref_name)
    shutil.copy(ref_src, ref_dst)

    # Copy indices if they exist
    for ext in [".fai", ".gzi"]:
        if os.path.exists(ref_src + ext):
            shutil.copy(ref_src + ext, ref_dst + ext)

    return ref_dst, ref_dir


def copy_resource_files(src_dir: str, dst_dir: str, build: str) -> None:
    """Copies resource files (ClinVar, REVEL, etc.) for a specific build."""
    if not os.path.exists(src_dir):
        return

    os.makedirs(os.path.join(dst_dir, "downloads"), exist_ok=True)

    # Common resource patterns
    patterns = [
        f"clinvar_{build}.vcf.gz",
        f"revel_{build}.tsv.gz",
        f"gnomad_{build}.vcf.gz",
        f"phylop_{build}.tsv.gz",
    ]

    import glob

    for pattern in patterns:
        for file in glob.glob(os.path.join(src_dir, pattern + "*")):
            shutil.copy(
                file, os.path.join(dst_dir, "downloads", os.path.basename(file))
            )


def prepare_vcf_for_test(vcf_src: str, outdir: str, ref: str) -> None:
    """Prepares a VCF for testing by copying and indexing it."""
    vcf_name = os.path.basename(vcf_src)
    vcf_dst = os.path.join(outdir, vcf_name)
    shutil.copy(vcf_src, vcf_dst)

    # Index if it's a gzipped VCF and doesn't have an index
    if vcf_dst.endswith(".gz") and not os.path.exists(vcf_dst + ".tbi"):
        tbi_src = vcf_src + ".tbi"
        if os.path.exists(tbi_src):
            if os.path.abspath(tbi_src) != os.path.abspath(vcf_dst + ".tbi"):
                shutil.copy(tbi_src, vcf_dst + ".tbi")
        else:
            # Try to index it
            run_cli(["ref", "index", "--ref", vcf_dst])

    # Copy .tbi if it exists next to source
    if os.path.exists(vcf_src + ".tbi"):
        tbi_src = vcf_src + ".tbi"
        tbi_dst = vcf_dst + ".tbi"
        if os.path.exists(tbi_src):
            if os.path.abspath(tbi_src) != os.path.abspath(tbi_dst):
                shutil.copy(tbi_src, tbi_dst)

    # Index ref if needed
    if os.path.exists(ref) and not os.path.exists(ref + ".fai"):
        run_cli(["ref", "index", "--ref", ref])
