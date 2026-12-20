"""Import-only compatibility for former reference parameter pickle names."""

from wgsextract_cli.api._specs.ref import ALIGNER_INDEXES as ALIGNER_INDEXES
from wgsextract_cli.api._specs.ref import RefCheckParams as RefCheckParams
from wgsextract_cli.api._specs.ref import RefGetParams as RefGetParams
from wgsextract_cli.api._specs.ref import RefIndexParams as RefIndexParams
from wgsextract_cli.api._specs.ref import RefListParams as RefListParams
from wgsextract_cli.api._specs.ref import RefRemoveParams as RefRemoveParams
from wgsextract_cli.api._specs.ref import RefStatusParams as RefStatusParams
from wgsextract_cli.api._specs.ref import _fasta_param as _fasta_param
from wgsextract_cli.api._specs.ref import _library_ref_param as _library_ref_param
from wgsextract_cli.api._specs.ref import (
    _mygenomes_library_param as _mygenomes_library_param,
)
from wgsextract_cli.api._specs.ref import _status_ref_param as _status_ref_param
from wgsextract_cli.api._specs.ref import mygenomes_library_for as mygenomes_library_for
from wgsextract_cli.api._specs.ref import (
    resolve_mygenomes_library as resolve_mygenomes_library,
)
