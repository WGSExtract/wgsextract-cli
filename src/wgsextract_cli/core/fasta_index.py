"""Publish FASTA indexes with the same access policy as other sidecars."""

from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory

from . import online_only
from .atomic_output import publish_output_set
from .bgzf import is_bgzf
from .operation_signals import checkpoint
from .paths import PathInput, append_suffix
from .sidecar_permissions import apply_source_read_mode
from .utils import run_command


def build_fasta_indexes(
    source: PathInput,
    *,
    run: Callable[[list[str]], bool] | None = None,
    generated: bool = False,
) -> bool:
    """Index a reference FASTA or a FASTA just written by the caller."""
    source = Path(source)
    guard = nullcontext() if generated else online_only.reference_read(source)
    with guard, TemporaryDirectory(dir=source.parent, prefix=".wgse_faidx_") as folder:
        fai = Path(folder, "genome.fai")
        command = ["samtools", "faidx", "--fai-idx", str(fai)]
        outputs = {fai: append_suffix(source, ".fai")}
        if is_bgzf(str(source)):
            gzi = Path(folder, "genome.gzi")
            command.extend(("--gzi-idx", str(gzi)))
            outputs[gzi] = append_suffix(source, ".gzi")
        command.append(str(source))
        if run is None:
            run_command(command, capture_output=True)
        elif not run(command):
            return False
        for staged in outputs:
            apply_source_read_mode(staged, source)
        publish_output_set(outputs, checkpoint=checkpoint)
    return True
