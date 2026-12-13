"""Reject unavailable features before resolving inputs or creating outputs."""

from wgsextract_cli.api._platform_support import (
    _phylop_needs_bigwig as _phylop_needs_bigwig,
)
from wgsextract_cli.api._platform_support import (
    _require_for_option as _require_for_option,
)
from wgsextract_cli.api._platform_support import (
    verify_platform_support as verify_platform_support,
)
