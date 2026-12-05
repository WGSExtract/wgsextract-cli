"""Recognize possible local replacements without trusting header paths."""

import re
import shlex
from collections import Counter
from pathlib import PureWindowsPath
from typing import NamedTuple

from .transport import LibraryPerson

_COMBINATION = re.compile(r"^##bcftools_(merge|concat)Command=(.+)$", re.M)
_VCF_SUFFIX = re.compile(r"\.(?:vcf(?:\.gz|\.bgz)?|bcf|gvcf(?:\.gz|\.bgz)?)$", re.I)
_FORCED_PREFIX = re.compile(r"^[2-9]:|^[1-9]\d+:")


class VariantHeader(NamedTuple):
    samples: tuple[str, ...]
    operation: str = ""
    inputs: tuple[str, ...] = ()
    force_samples: bool = False


def variant_header(header: str) -> VariantHeader | None:
    columns = next(
        (
            line.split("\t")
            for line in header.splitlines()
            if line.startswith("#CHROM\t")
        ),
        [],
    )
    samples = tuple(columns[9:])
    if len(samples) > 128 or any(len(sample) > 256 for sample in samples):
        return None
    matches = list(_COMBINATION.finditer(header))
    if not matches:
        return VariantHeader(samples)
    operation, command = matches[-1].groups()
    try:
        lexer = shlex.shlex(
            command.split("; Date=", 1)[0].split("; date=", 1)[0], posix=True
        )
        # bcftools records argv, not a shell command; Windows separators are literal.
        lexer.escape = ""
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return VariantHeader(samples)
    # File lists, regions and other selection are not evidence of equivalent
    # inputs. Only recognize an explicit list of filenames.
    args = iter(tokens[1:])
    inputs = []
    force_samples = False
    if not tokens or tokens[0] != operation:
        return VariantHeader(samples)
    for token in args:
        if token in {"-o", "--output", "-O", "--output-type", "--threads"}:
            next(args, None)
        elif token == "--force-samples" and operation == "merge":
            force_samples = True
        elif token == "--no-version" or token in {"-Oz", "-Ob", "-Ov", "-Ou"}:
            continue
        elif not token.startswith("-") and _VCF_SUFFIX.search(token):
            inputs.append(PureWindowsPath(token).name)
        else:
            return VariantHeader(samples)
    if not 2 <= len(inputs) <= 24 or len(set(inputs)) != len(inputs):
        return VariantHeader(samples)
    return VariantHeader(samples, operation, tuple(inputs), force_samples)


def relate_variant_sources(
    people: list[LibraryPerson], headers: dict[str, VariantHeader]
) -> None:
    for person in people:
        files = person["files"]
        counts = Counter(file["name"] for file in files)
        ready = {
            file["name"]: headers[file["id"]]
            for file in files
            if counts[file["name"]] == 1
            and file["id"] in headers
            and file.get("readiness", {}).get("index") == "present"
            and not file.get("readiness", {}).get("variant_problem")
        }
        for file in files:
            details = file.get("readiness")
            header = headers.get(file["id"])
            if not details or not details.get("variant_problem") or not header:
                continue
            if any(name not in ready for name in header.inputs):
                continue
            if header.inputs and _matching_samples(header, ready):
                details["possible_source_names"] = list(header.inputs)


def _matching_samples(header: VariantHeader, ready: dict[str, VariantHeader]) -> bool:
    sources = [ready[name].samples for name in header.inputs]
    if header.operation == "concat":
        return all(samples == header.samples for samples in sources)
    expected = Counter(sample for samples in sources for sample in samples)
    actual = Counter(header.samples)
    if actual == expected:
        return True
    if not header.force_samples:
        return False
    # Keep real sample IDs containing a colon when they already match.
    extras = actual - expected
    actual = (actual - extras) + Counter(
        _FORCED_PREFIX.sub("", sample) for sample in extras.elements()
    )
    return actual == expected
