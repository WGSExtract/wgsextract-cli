"""Import-only lookup compatibility for former VCF helper definitions."""

from wgsextract_cli.commands.annotate.custom import (
    _annotation_columns as _annotation_columns,
)
from wgsextract_cli.commands.annotate.custom import cmd_annotate as cmd_annotate
from wgsextract_cli.commands.annotate.custom import run_annotate as run_annotate
from wgsextract_cli.commands.call.bcftools import _calling_scope as _calling_scope
from wgsextract_cli.commands.call.bcftools import (
    run_small_variants as run_small_variants,
)
from wgsextract_cli.commands.call.setup import CallerParams as CallerParams
from wgsextract_cli.commands.call.setup import CallerSetup as CallerSetup
from wgsextract_cli.commands.call.setup import _reference_missing as _reference_missing
from wgsextract_cli.commands.call.setup import caller_setup as caller_setup
from wgsextract_cli.commands.call.setup import plain_reference as plain_reference
from wgsextract_cli.commands.call.setup import record_variants as record_variants
from wgsextract_cli.commands.call.setup import setup_caller as setup_caller
from wgsextract_cli.commands.vcf.inputs import P as P
from wgsextract_cli.commands.vcf.inputs import _select_vcf_input as _select_vcf_input
from wgsextract_cli.commands.vcf.inputs import ftdna_pipe_mode as ftdna_pipe_mode
from wgsextract_cli.commands.vcf.inputs import require_vcf_input as require_vcf_input
from wgsextract_cli.commands.vcf.inputs import resolve_vcf_input as resolve_vcf_input
from wgsextract_cli.commands.vcf.inputs import vcf_input_handler as vcf_input_handler
