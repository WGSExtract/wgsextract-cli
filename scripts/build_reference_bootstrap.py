"""Build the reference bootstrap tarball with CombinedKit v5 templates.

Derives ``wgsextract-reference-bootstrap-<version>.tar.gz`` from the pinned
``v0.2.0`` bootstrap (already stripped of CC-BY-SA YBrowse ``snps_*.vcf.gz``
files and macOS Finder metadata). Every existing CombinedKit v3 file stays
unchanged; the CLI-packaged microarray templates (``body/``, ``head/``,
``corrections.tsv``, ``README.md``) are added under
``reference/microarray/raw_file_templates/`` so CombinedKit v5 expands v3 in
the bootstrap archive itself. The builder updates ``reference/00README.txt``
to describe the addition and show the current YBrowse command. The output is
byte-reproducible, and a ``SHA256SUMS`` file is written beside it; pin the
printed checksum as ``BOOTSTRAP_SHA256``. Use the original source revision to
rebuild a published bundle.

    python scripts/build_reference_bootstrap.py \
        --source wgsextract-reference-bootstrap-0.2.0.tar.gz --output out/bootstrap \
        --version NEW_VERSION

Bootstrap v1 (#2609) is a major, incompatible release derived from v0.4.0
with ``--v1 CACHE_DIR``: it drops the UCSC chain, ships Ensembl and T2T chains
(``scripts/bootstrap_chains.py``; upstream files are fetched into CACHE_DIR
and checked against their pins), adds every template on its native build (the
packaged templates, which replace older copies), all-sites target lists for GRCh37, GRCh38
and CHM13 v2.0 in both chromosome spellings (``scripts/build_all_sites.py``)
and ``reference/bootstrap_manifest.json``:

    python scripts/build_reference_bootstrap.py --v1 out/chain-cache \
        --source wgsextract-reference-bootstrap-0.4.0.tar.gz --output out/bootstrap
"""

import argparse
import gzip
import io
import json
import re
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from scripts import bootstrap_chains, build_all_sites
    from scripts.maintainer_files import fetch_pinned
    from scripts.maintainer_files import sha256_file as sha256
else:
    import bootstrap_chains
    import build_all_sites
    from maintainer_files import fetch_pinned
    from maintainer_files import sha256_file as sha256

SOURCE_SHA256 = "03d7f58ba813c12e1efed048466f62959dc51f996d95aace76105c49fefca8e9"
VERSION = "0.4.0"
# Bootstrap v1 derives from the published v0.4.0 archive.
V1_VERSION = "1.0.3"
V1_SOURCE_SHA256 = "32d7fc08ec4b727a27d2f4bf5f2129451873afeae44c116535c696639018130c"
V1_DROPPED = frozenset(
    {
        "reference/hg38ToHg19.over.chain.gz",
        "reference/hg38ToHg19.over.chain.gz.gzi",
        "reference/hg19-chm13v2.chain",
        "reference/chm13v2-hg19.chain",
        "reference/grch38-chm13v2.chain",
        "reference/chm13v2-grch38.chain",
    }
)
ALL_SITES_ARCHIVE_ROOT = PurePosixPath("reference/microarray/all_sites")
MANIFEST = "reference/bootstrap_manifest.json"
CHAIN_SECTION = re.compile(
    r"Liftover Chain file \(ucsc\.edu, T2T\):\n.*?\n\n", re.DOTALL
)
ALL_VARIANTS_LINES = re.compile(
    r"-- All Variants file to create CombinedKit from BAM; one for each build \n"
    r"\s+and naming style\n"
)
ALL_SITES_NOTE = """\
-- all_sites/: since reference bootstrap v{version}, one tabix-indexed
     target list (CHROM, POS, ID) of every template's markers for each
     source build the microarray generator calls on (GRCh37, GRCh38,
     CHM13 v2.0) and naming style (chrN: All_SNPs_<build>_chr.tab.gz,
     N: All_SNPs_<build>_num.tab.gz). Templates are on their native
     builds: FTDNA v1 (Affymetrix) and 23andMe v2 on Build 36, FTDNA Y files
     and SelfDecode on GRCh38, all others on GRCh37.
"""
README = "reference/00README.txt"
TEMPLATES_ARCHIVE_ROOT = PurePosixPath("reference/microarray/raw_file_templates")
# Packaged template files that intentionally replace older v0.2.0 copies.
# The classic v0.2.0 bodies (23andMe_V4_{1,2}.txt, FTDNA_V2.csv) are kept so
# older CLI releases remain compatible with v0.4.0 bootstraps; new CLIs pick
# the single-part merged .gz files (and *_v3.delta.gz for frozen CombinedKit v3).
REPLACED_TEMPLATES = frozenset(
    {
        str(TEMPLATES_ARCHIVE_ROOT / "head/23andMe_V4.txt"),
        str(TEMPLATES_ARCHIVE_ROOT / "head/FTDNA_V2.csv"),
    }
)
DEFAULT_TEMPLATES = (
    Path(__file__).resolve().parents[1]
    / "src/wgsextract_cli/assets/microarray/raw_file_templates"
)
YBROWSE = re.compile(r"snps_[^/]*\.vcf\.gz(\.[a-z]+)*")
YBROWSE_SECTION = re.compile(
    r"Y Chromosome SNPs file \(yBrowse\.org\):\n.*?\n\n(?=Exome BED)", re.DOTALL
)
YBROWSE_NOTE = """\
Y Chromosome SNPs file (yBrowse.org):
-- Not included since reference bootstrap v{version}: YBrowse data is
   CC-BY-SA and is not redistributed with WGS Extract. Install it from
   ybrowse.org with 'wgsextract ref ybrowse --install'; it is then used by
   'wgsextract call y --ybrowse'. The snps_*.vcf.gz files left by
   an older bootstrap are no longer used and can be deleted.

"""
COMBINEDKIT_V5_MARKER = "CombinedKit v5"
COMBINEDKIT_V5_NOTE = """\
-- Since reference bootstrap v{version}, raw_file_templates/ expands
   CombinedKit v3 into CombinedKit v5 with additional and merged consumer
   vendor templates (23andMe v2 and merged v4a-c, Ancestry v2ab/v2cd/v2e,
   merged FTDNA v2a-d, FTDNA v4 and GRCh38 Y files v2y/v3y/v4y, MyHeritage v3,
   Nucleus, tellmeGen, Genera, MTHFR Genetics, meuDNA v1/v2, SelfDecode) and
   corrections.tsv; CombinedKit v3 remains frozen via classic v0.2.0 templates
   and the frozen 23andMe_V4_v3/FTDNA_V2_v3 deltas.
"""


def dropped(name: str) -> bool:
    """Whether the bootstrap member ``name`` is left out."""
    path = PurePosixPath(name)
    return (
        bool(YBROWSE.fullmatch(path.name))
        or path.name.startswith("._")
        or path.name == ".DS_Store"
        or "__MACOSX" in path.parts
    )


def _collect_template_files(templates_dir: Path | None) -> list[tuple[str, Path]]:
    """Collect sorted ``(archive_name, local_path)`` pairs to add from ``templates_dir``."""
    if templates_dir is None:
        return []
    if not templates_dir.is_dir():
        raise SystemExit(f"Templates directory does not exist: {templates_dir}")
    entries: list[tuple[str, Path]] = []
    for path in sorted(templates_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = PurePosixPath(*path.relative_to(templates_dir).parts)
        if dropped(str(rel)) or any(part.startswith(".") for part in rel.parts):
            continue
        if len(rel.parts) == 1 and rel.name in {"corrections.tsv", "README.md"}:
            entries.append((str(TEMPLATES_ARCHIVE_ROOT / rel), path))
        elif len(rel.parts) == 2 and rel.parts[0] in {"body", "head"}:
            entries.append((str(TEMPLATES_ARCHIVE_ROOT / rel), path))
    if not entries:
        raise SystemExit(f"No template files found in {templates_dir}")
    return sorted(entries, key=lambda item: item[0])


def _update_readme(
    raw_bytes: bytes, version: str, has_templates: bool, v1: bool = False
) -> bytes:
    """Update ``reference/00README.txt`` preserving CRLF line endings."""
    text = raw_bytes.decode("utf-8").replace("\r\n", "\n")
    if v1:
        text, count = CHAIN_SECTION.subn(
            lambda _m: bootstrap_chains.readme_section() + "\n", text
        )
        if count != 1:
            raise SystemExit(f"{README}: no liftover chain section to replace")
        text, count = ALL_VARIANTS_LINES.subn(
            lambda _m: ALL_SITES_NOTE.format(version=version), text
        )
        if count != 1:
            raise SystemExit(f"{README}: no all-variants lines to replace")
    # Refresh the command without changing when YBrowse was first dropped.
    first_excluded = re.search(
        r"^-- Not included since reference bootstrap v([^:\n]+):", text, re.MULTILINE
    )
    note = YBROWSE_NOTE.format(version=first_excluded[1] if first_excluded else version)
    text, count = YBROWSE_SECTION.subn(note, text)
    if count != 1:
        raise SystemExit(f"{README}: no yBrowse section to replace")
    if has_templates and COMBINEDKIT_V5_MARKER not in text:
        if "Microarray/:\n" not in text:
            raise SystemExit(f"{README}: no Microarray section to update")
        if not text.endswith("\n"):
            text += "\n"
        text += COMBINEDKIT_V5_NOTE.format(version=version)
    return text.replace("\n", "\r\n").encode("utf-8")


class V1Inputs:
    """What bootstrap v1 adds: shipped chains, templates and all-sites targets,
    staged as ``(archive_name, local_path)`` pairs."""

    def __init__(
        self,
        chain_cache: Path,
        staging: Path,
        base_templates: Path,
        templates: Path,
    ):
        chain_cache.mkdir(parents=True, exist_ok=True)
        chains_dir = staging / "chains"
        chains_dir.mkdir()
        self.files: list[tuple[str, Path]] = []
        for chain in bootstrap_chains.CHAINS:
            upstream = fetch_pinned(chain.url, chain.sha256, chain_cache)
            shipped = chains_dir / chain.shipped_as
            shipped.write_bytes(bootstrap_chains.shipped_chain(chain, upstream))
            self.files.append((f"reference/{chain.shipped_as}", shipped))
        # The archive's own templates, so targets and bodies agree.
        roots = [templates, base_templates]
        sites_dir = staging / "all_sites"
        for path in build_all_sites.build(roots, chains_dir, sites_dir):
            self.files.append((str(ALL_SITES_ARCHIVE_ROOT / path.name), path))
        self.native_builds = {
            name: build_all_sites.native_build(name) for name in build_all_sites.FORMATS
        }


def build(
    source: Path,
    output: Path,
    version: str,
    source_sha256: str,
    templates_dir: Path | None = None,
    chain_cache: Path | None = None,
) -> Path:
    actual = sha256(source)
    if actual != source_sha256:
        raise SystemExit(f"{source}: SHA-256 {actual}, expected {source_sha256}")
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"wgsextract-reference-bootstrap-{version}.tar.gz"
    partial = target.with_name(target.name + ".partial")
    with tempfile.TemporaryDirectory(dir=output) as staging_dir:
        staging = Path(staging_dir)
        v1 = None
        additions = _collect_template_files(templates_dir)
        if chain_cache is not None:
            base = staging / "base"
            with tarfile.open(source, "r:gz") as old:
                members = [
                    m
                    for m in old.getmembers()
                    if m.isfile() and m.name.startswith(f"{TEMPLATES_ARCHIVE_ROOT}/")
                ]
                old.extractall(base, members=members, filter="data")
            if templates_dir is None:
                raise SystemExit(
                    "--v1 needs templates: it ships every template on its native "
                    "build and builds its targets from them (drop --no-templates)."
                )
            v1 = V1Inputs(
                chain_cache, staging, base / TEMPLATES_ARCHIVE_ROOT, templates_dir
            )
            additions = [*additions, *v1.files]
        try:
            removed, added = _copy(source, partial, version, additions, v1)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
    partial.replace(target)
    digest = sha256(target)
    (output / "SHA256SUMS").write_text(f"{digest}  {target.name}\n", encoding="utf-8")
    for name in removed:
        print(f"removed {name}")
    for name in added:
        print(f"added {name}")
    print(f"Wrote {target} ({target.stat().st_size} bytes, sha256 {digest})")
    return target


def _manifest(version: str, files: dict[str, bytes], v1: V1Inputs) -> bytes:
    """``reference/bootstrap_manifest.json``: the version, each template's
    native build and every other file's SHA-256."""
    import hashlib

    document = {
        "bootstrap_version": version,
        "template_builds": dict(sorted(v1.native_builds.items())),
        "files": {
            name: hashlib.sha256(data).hexdigest()
            for name, data in sorted(files.items())
        },
    }
    return (json.dumps(document, indent=2) + "\n").encode("utf-8")


def _copy(
    source: Path,
    target: Path,
    version: str,
    additions: Sequence[tuple[str, Path]] = (),
    v1: V1Inputs | None = None,
) -> tuple[list[str], list[str]]:
    """Write the updated bootstrap to ``target``; return ``(dropped, added)`` names.

    A v1 build replaces existing members with its additions and drops
    ``V1_DROPPED``; otherwise an addition may replace only ``REPLACED_TEMPLATES``.
    """
    removed: list[str] = []
    added_map = dict(additions)
    files: dict[str, bytes] = {}
    dirs: dict[str, tarfile.TarInfo] = {}
    kept: dict[str, tarfile.TarInfo] = {}
    with tarfile.open(source, "r:gz") as old:
        for member in old.getmembers():
            if dropped(member.name) or (v1 and member.name in V1_DROPPED):
                removed.append(member.name)
                continue
            if not (member.isfile() or member.isdir()):
                raise SystemExit(f"Unexpected bootstrap member: {member.name}")
            if member.name in added_map:
                if v1 or member.name in REPLACED_TEMPLATES:
                    continue
                raise SystemExit(
                    f"Bootstrap template collides with existing member: {member.name}"
                )
            if member.isdir():
                dirs[member.name] = member
                continue
            data = old.extractfile(member)
            payload = data.read() if data else b""
            if member.name == README:
                payload = _update_readme(
                    payload, version, has_templates=bool(added_map), v1=bool(v1)
                )
            files[member.name] = payload
            kept[member.name] = member
    added = sorted(added_map)
    for name in added:
        files[name] = added_map[name].read_bytes()
    if v1:
        files[MANIFEST] = _manifest(version, files, v1)
        added = sorted([*added, MANIFEST])

    with (
        target.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as packed,
        tarfile.open(fileobj=packed, mode="w", format=tarfile.PAX_FORMAT) as new,
    ):
        for name in sorted([*dirs, *files]):
            if name in dirs:
                member = dirs[name]
                info = tarfile.TarInfo(name)
                info.type, info.mode, info.mtime = (
                    member.type,
                    member.mode,
                    member.mtime,
                )
                new.addfile(info)
                continue
            info = tarfile.TarInfo(name)
            info.type = tarfile.REGTYPE
            info.mode, info.mtime = (
                (kept[name].mode, kept[name].mtime) if name in kept else (0o644, 0)
            )
            info.size = len(files[name])
            new.addfile(info, io.BytesIO(files[name]))
    return removed, added


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-sha256", default=SOURCE_SHA256)
    parser.add_argument("--version", default=VERSION)
    parser.add_argument(
        "--templates",
        type=Path,
        default=DEFAULT_TEMPLATES,
        help="Directory of microarray raw_file_templates to include (default: packaged CLI assets).",
    )
    parser.add_argument(
        "--no-templates",
        action="store_true",
        help="Do not add extra microarray templates.",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--v1",
        type=Path,
        metavar="CHAIN_CACHE",
        help="Build bootstrap v1 (default version 1.0.0, from v0.4.0), caching "
        "upstream chain files in CHAIN_CACHE.",
    )
    args = parser.parse_args(argv)
    templates_dir = None if args.no_templates else args.templates
    version, source_sha256 = args.version, args.source_sha256
    if args.v1 is not None:
        version = V1_VERSION if version == VERSION else version
        if source_sha256 == SOURCE_SHA256:
            source_sha256 = V1_SOURCE_SHA256
    build(args.source, args.output, version, source_sha256, templates_dir, args.v1)


if __name__ == "__main__":
    main(sys.argv[1:])
