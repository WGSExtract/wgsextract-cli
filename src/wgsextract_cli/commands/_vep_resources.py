"""Import-only pickle lookups for former VEP resource definitions."""

from wgsextract_cli.commands.data_resources.vep import VEP_MIRRORS as VEP_MIRRORS
from wgsextract_cli.commands.data_resources.vep import (
    _chr_prefixed_standard_chrom as _chr_prefixed_standard_chrom,
)
from wgsextract_cli.commands.data_resources.vep import (
    _expected_bsd_sum as _expected_bsd_sum,
)
from wgsextract_cli.commands.data_resources.vep import _extract_cache as _extract_cache
from wgsextract_cli.commands.data_resources.vep import (
    _native_bsd_sum as _native_bsd_sum,
)
from wgsextract_cli.commands.data_resources.vep import (
    _prefix_contig_header_line as _prefix_contig_header_line,
)
from wgsextract_cli.commands.data_resources.vep import (
    _python_bsd_sum as _python_bsd_sum,
)
from wgsextract_cli.commands.data_resources.vep import (
    _read_vep_tarball_checksum as _read_vep_tarball_checksum,
)
from wgsextract_cli.commands.data_resources.vep import (
    _require_in_scope as _require_in_scope,
)
from wgsextract_cli.commands.data_resources.vep import _restore as _restore
from wgsextract_cli.commands.data_resources.vep import (
    _verify_vep_tarball as _verify_vep_tarball,
)
from wgsextract_cli.commands.data_resources.vep import (
    calculate_bsd_sum as calculate_bsd_sum,
)
from wgsextract_cli.commands.data_resources.vep import (
    preprocess_vcf_chr_prefix as preprocess_vcf_chr_prefix,
)
from wgsextract_cli.commands.data_resources.vep import run_vep_delete as run_vep_delete
from wgsextract_cli.commands.data_resources.vep import (
    run_vep_download as run_vep_download,
)
from wgsextract_cli.commands.data_resources.vep import run_vep_verify as run_vep_verify
