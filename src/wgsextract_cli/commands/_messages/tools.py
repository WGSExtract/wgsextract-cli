"""Messages for the tools commands."""

CLI_HELP = {
    "cmd_tools": "Check, list, install and remove external tools and models, and check command readiness.",
    "cmd_tools-check": "Verify that all required bioinformatics tools (samtools, bcftools, etc.) are installed and accessible in your system path.",
    "cmd_tools-list": "List every mandatory and optional tool with its status, and whether 'tools install' or 'tools remove' can act on it.",
    "cmd_tools-ready": "Report whether a command line can run on this computer without the network: its tools, images, GPUs, model weights, input, reference genome and indexes, checked offline without installing or downloading anything.",
    "cmd_tools-needs": "Report the reference genome, annotation data or optional tools a command line needs that aren't installed, and how to install them.",
    "cmd_tools-install": "Download and install the Pixi environment that provides an optional tool (e.g. gatk).",
    "cmd_tools-remove": "Remove the Pixi environment that provides an optional tool, and the other tools in it.",
    "cmd_tools-model": "Export or prepare external model weights.",
    "cmd_tools-model-clair3-onnx": "Export a pinned local Clair3 checkpoint to ONNX on Linux x64.",
    "cmd_tools-model-deepvariant": "Convert Google's downloaded DeepVariant 1.10.0 WGS model to the weights wgse-deepvariant uses, on this computer.",
}
