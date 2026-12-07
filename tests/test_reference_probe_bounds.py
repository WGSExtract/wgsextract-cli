"""#2291: the reference probe's bounds in the shared selection helpers.

Preflight runs ``ReferenceLibrary`` in probe mode
(``resolve_metadata_reference``); execution runs the same helpers unbounded.
"""

from __future__ import annotations

import builtins
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from wgsextract_cli.core import config
from wgsextract_cli.core.constants import REF_GENOME_FILENAMES
from wgsextract_cli.core.ref_library.assets import (
    fasta_index_build,
    reference_dict_path,
)
from wgsextract_cli.core.ref_library.resolver import resolve_metadata_reference


def test_2291_an_unstattable_dict_counts_as_missing_in_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fasta = tmp_path / "custom.fa"
    fasta.write_text(">chr1\nACGT\n", encoding="utf-8")
    dict_path = Path(reference_dict_path(fasta))
    dict_path.write_text("@SQ\tSN:chr1\tLN:248956422\n", encoding="utf-8")
    real_is_file = Path.is_file

    def denied(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self == dict_path:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", denied)

    assert fasta_index_build(fasta) is None


@pytest.mark.skipif(sys.platform == "win32", reason="needs a FIFO")
def test_2291_probe_never_opens_a_fifo_named_like_a_known_genome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "reference"
    library.mkdir()
    fifo = library / REF_GENOME_FILENAMES["hg38"]
    os.mkfifo(fifo)
    monkeypatch.setitem(config.settings, "reference_library", str(library))
    real_open = builtins.open

    def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, os.PathLike)) and Path(file) == fifo:
            raise AssertionError(f"preflight opened {file}, which would block")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    # The worker selects it by name too; reading it is the worker's problem.
    assert resolve_metadata_reference(None, md5_sig=None).fasta == fifo
