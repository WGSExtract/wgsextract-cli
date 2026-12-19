import argparse
import os
from collections.abc import Callable
from typing import TypeVar

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._params import Params
from wgsextract_cli.api.vcf_specs.shared import _VcfFileParams
from wgsextract_cli.core.messages import LOG_MESSAGES as SHARED_LOG_MESSAGES
from wgsextract_cli.core.utils import (
    UsageError,
)
from wgsextract_cli.core.vcf_input import (
    resolve_vcf_input as resolve_vcf_input,
)
from wgsextract_cli.core.vcf_input import (
    select_vcf_input,
)
from wgsextract_cli.core.vcf_repair import ftdna_pipe_mode as ftdna_pipe_mode

P = TypeVar("P", bound=Params)

_select_vcf_input = select_vcf_input


def require_vcf_input(params: _VcfFileParams) -> str:
    """The VCF an operation reads: ``vcf_input``, else ``input``."""
    chosen = params.vcf_input or params.input
    if not chosen:
        raise UsageError(SHARED_LOG_MESSAGES["input_required"])
    return os.fspath(chosen)


def vcf_input_handler(
    cls: type[P], impl: Callable[..., None], **render: str
) -> Callable[[argparse.Namespace], None]:
    """``cli_handler`` for an operation on a VCF, after ``resolve_vcf_input``
    (which dispatch also runs before recording the inputs)."""
    handler = cli_handler(cls, impl, **render)

    def cmd(args: argparse.Namespace) -> None:
        resolve_vcf_input(args)
        handler(args)

    cmd.__module__ = impl.__module__
    cmd.__name__ = cmd.__qualname__ = handler.__name__
    cmd.__doc__ = handler.__doc__
    return cmd
