"""Help entries for ``tools``."""

from . import CommandHelp, _h

ENTRIES: dict[str, CommandHelp] = {
    "tools check": _h(
        "Prints each tool's status; writes no files.",
        "wgsextract tools check",
        "wgsextract tools check --tool samtools",
    ),
    "tools list": _h(
        "Prints each tool's status and what can be done about it; writes no files.",
        "wgsextract tools list",
        "wgsextract --json tools list",
    ),
    "tools ready": _h(
        "Prints each prerequisite of the command line, its status and the "
        "explicit step that provides a missing one; writes no files. With "
        "--json, the result's details list every item and its evidence.",
        "wgsextract tools ready -- call small --input sample.bam",
        "wgsextract --json tools ready -- call small --caller clair3 --input ont.bam --gpu",
    ),
    "tools needs": _h(
        "Prints the missing reference genome, annotation data or optional tool and the command "
        "that installs each; writes no files. With --json, the result's "
        "details.missing lists them.",
        "wgsextract tools needs -- inspect --input sample.cram",
        "wgsextract --json tools needs -- call small --input sample.bam",
    ),
    "tools install": _h(
        "Installs the tool's Pixi environment or pinned release.",
        "wgsextract tools install gatk",
        "wgsextract tools install dorado --accept-license",
    ),
    "tools remove": _h(
        "Removes the tool's Pixi environment (and its other tools) or release.",
        "wgsextract tools remove gatk",
    ),
    "tools model clair3-onnx": _h(
        "The verified ONNX graph at --output. Does not download weights.",
        "wgsextract tools model clair3-onnx --stage pileup "
        "--checkpoint r1041_e82_400bps_sup_v400/pileup.pt --output pileup.onnx",
    ),
    "tools model deepvariant": _h(
        "wgs.dvw and wgs_small_weights in --output. Does not download the model.",
        "wgsextract tools model deepvariant --source google-model "
        "--output deepvariant-weights",
    ),
}
