"""Which folder a genome file's person is, and what to call them.

People usually keep one folder each and sort its files into category
subfolders (``cram/``, ``vcf/``, ``microarray/``, ``vep_output/``,
``ladan_comprehensive_out/work_sv_ladan/``). Those category folders are not
people, so a file belongs to its nearest ancestor that isn't one, never
looking above the allowed root it was found under."""

import re
from pathlib import Path

# Folder names that describe contents, provenance or processing, not a person.
_CATEGORY = frozenset(
    """
    align aligned alignment alignments bam bams cram crams crai bai
    fastq fastqs fq reads raw rawdata raw_data unaligned ubam
    vcf vcfs gvcf gvcfs bcf variants variant calls snp snps indel indels
    snp_indel cnv cnvs sv svs str strs mt mtdna chrm ydna chry lineage
    haplogroup haplogroups imputation imputed phased
    microarray microarrays array arrays chip chips dna dna_test dna_tests
    23andme ancestry ancestrydna myheritage ftdna livingdna living_dna nucleus
    other others misc extra extras old archive archives backup backups
    original originals data files download downloads upload uploads
    result results output outputs out analysis analyses report reports
    qc stats logs log work tmp temp cache scratch
    vep vep_output pharmcat pcat annotation annotations annotated trio family
    reference references ref refs genome genomes wgs wes exome sequencing
    people persons person samples sample individuals genetics mygenomes
    microarray_singlets
    """.split()
)
# Kept narrow: a folder wrongly taken as a category merges that person into
# the folder above, so numeric kit IDs and names like "Lane Smith" must pass.
_CATEGORY_PATTERN = re.compile(
    r"""
    ^(?:work|original|vep|wgse|wgsextract)(?:_|$)
    | ^(?:run|batch|lane)_?\d+$
    | ^l00\d$
    | _(?:out|output|outputs|results?|work|tmp|vep|annotated)$
    | ^v\d+(?:_\d+)*$
    | ^(?:19|20)\d\d_(?:0[1-9]|1[0-2])(?:_(?:0[1-9]|[12]\d|3[01]))?$
    | ^(?:19|20)\d\d(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$
    | ^[0-9a-f]{8}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{12}$
    """,
    re.VERBOSE,
)
_SEPARATORS = re.compile(r"[\s._-]+")
_CACHE_OR_DIGEST = re.compile(r"[0-9a-f]{24,}|(?:.*_)?caches?|pycache")
_TOOL_OUTPUTS = {"pharmcat", "pcat", "vep_output", "wgsev6"}
_PEOPLE_CONTAINERS = {
    "people",
    "persons",
    "samples",
    "individuals",
    "mygenomes",
    "microarray_singlets",
}
_HEADER_TEMPLATE = re.compile(
    r"(?:23andme|ancestry|ftdna|myheritage|livingdna)_[a-z0-9_]+\.(?:txt|csv)$"
)


def _folder_key(name: str) -> str:
    return _SEPARATORS.sub("_", name.casefold()).strip("_")


def is_cache_or_digest(name: str) -> bool:
    return bool(_CACHE_OR_DIGEST.fullmatch(_folder_key(name)))


def is_category(name: str) -> bool:
    key = _folder_key(name)
    return (
        not key
        or key in _CATEGORY
        or bool(_CATEGORY_PATTERN.search(key) or _CACHE_OR_DIGEST.fullmatch(key))
    )


def person_folder(folder: Path, root: Path) -> Path | None:
    """The nearest folder from ``folder`` up to ``root`` that names a person,
    or None when every candidate is a category folder."""
    candidates = [p for p in (folder, *folder.parents) if p.is_relative_to(root)]
    # Tool-specific run directories (often named for the input stem) are not
    # people either. Only a folder above the tool output can own these files.
    for index in range(len(candidates) - 1, -1, -1):
        if _folder_key(candidates[index].name) in _TOOL_OUTPUTS:
            candidates = candidates[index + 1 :]
            break
    for candidate in candidates:
        if not candidate.is_relative_to(root):
            break
        if not is_category(candidate.name):
            return candidate
        if candidate == root:
            break
    return None


def unowned_processing_folder(name: str) -> bool:
    return is_cache_or_digest(name) or _folder_key(name) in _TOOL_OUTPUTS


def is_people_container(folder: Path) -> bool:
    return _folder_key(folder.name) in _PEOPLE_CONTAINERS


def may_be_header_template(path: Path) -> bool:
    return _folder_key(path.parent.name) in {"head", "header"} and bool(
        _HEADER_TEMPLATE.fullmatch(path.name.casefold())
    )


def reference_folder(folder: Path) -> bool:
    key = _folder_key(folder.name)
    if key == "raw_file_templates":
        return True
    if key not in {
        "reflib",
        "ref_library",
        "reference_library",
        "reference",
        "references",
    }:
        return False
    return (folder / "genomes").is_dir() and any(
        (folder / marker).is_dir() for marker in ("downloads", "ref", "microarray")
    )


def display_name(folder: str) -> str:
    """A readable name for a folder: ``ken-mcdonald`` becomes Ken McDonald.
    Names that already use mixed case keep it."""
    words = _SEPARATORS.sub(" ", folder).split()
    if not words:
        return folder
    if any(c.isupper() for c in folder) and any(c.islower() for c in folder):
        return " ".join(words)
    return " ".join(_capitalize(word) for word in words)


def _capitalize(word: str) -> str:
    word = word.lower()
    if word.startswith("mc") and len(word) > 2 and word[2].isalpha():
        return "Mc" + word[2].upper() + word[3:]
    return word[:1].upper() + word[1:]
