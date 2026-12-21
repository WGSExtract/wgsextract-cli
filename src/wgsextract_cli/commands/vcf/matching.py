"""Former annotation definition lookups for pickle compatibility."""

from wgsextract_cli.commands.annotate.matching import _CLINICAL_TAGS as _CLINICAL_TAGS
from wgsextract_cli.commands.annotate.matching import (
    _NORMALIZED_QUERY_CACHE_LIMIT as _NORMALIZED_QUERY_CACHE_LIMIT,
)
from wgsextract_cli.commands.annotate.matching import (
    _NORMALIZED_QUERY_SCHEMA as _NORMALIZED_QUERY_SCHEMA,
)
from wgsextract_cli.commands.annotate.matching import _REF_BLOCK_ALTS as _REF_BLOCK_ALTS
from wgsextract_cli.commands.annotate.matching import (
    _bcftools_at_least as _bcftools_at_least,
)
from wgsextract_cli.commands.annotate.matching import _combined as _combined
from wgsextract_cli.commands.annotate.matching import _compose as _compose
from wgsextract_cli.commands.annotate.matching import (
    _normalize_query as _normalize_query,
)
from wgsextract_cli.commands.annotate.matching import (
    _normalize_resource as _normalize_resource,
)
from wgsextract_cli.commands.annotate.matching import (
    _normalized_query_file_identity as _normalized_query_file_identity,
)
from wgsextract_cli.commands.annotate.matching import (
    _normalized_query_marker as _normalized_query_marker,
)
from wgsextract_cli.commands.annotate.matching import (
    _reuse_normalized_query as _reuse_normalized_query,
)
from wgsextract_cli.commands.annotate.matching import _sort_command as _sort_command
from wgsextract_cli.commands.annotate.matching import (
    _stream_resource as _stream_resource,
)
from wgsextract_cli.commands.annotate.matching import _write_vcf as _write_vcf
from wgsextract_cli.commands.annotate.matching import (
    is_query_normalized as is_query_normalized,
)
from wgsextract_cli.commands.annotate.matching import (
    mark_query_normalized as mark_query_normalized,
)
from wgsextract_cli.commands.annotate.matching import (
    normalized_clinvar_resource as normalized_clinvar_resource,
)
from wgsextract_cli.commands.annotate.matching import (
    normalized_inputs as normalized_inputs,
)
