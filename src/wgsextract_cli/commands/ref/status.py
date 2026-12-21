"""Former status definition lookups for pickle compatibility."""

from wgsextract_cli.commands.data_resources.status import (
    build_data_status as build_data_status,
)
from wgsextract_cli.commands.ref.library_status import (
    ANNOTATION_DATA as ANNOTATION_DATA,
)
from wgsextract_cli.commands.ref.library_status import _acmg_status as _acmg_status
from wgsextract_cli.commands.ref.library_status import (
    _ancestry_status as _ancestry_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _annotation_build_status as _annotation_build_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _annotation_label as _annotation_label,
)
from wgsextract_cli.commands.ref.library_status import (
    _annotation_status as _annotation_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _bootstrap_status as _bootstrap_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _build_ref_status as _build_ref_status,
)
from wgsextract_cli.commands.ref.library_status import _cached_files as _cached_files
from wgsextract_cli.commands.ref.library_status import (
    _chromosome_span as _chromosome_span,
)
from wgsextract_cli.commands.ref.library_status import _genome_status as _genome_status
from wgsextract_cli.commands.ref.library_status import (
    _gnomad_release_status as _gnomad_release_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _haplogrep_status as _haplogrep_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _index_build_active as _index_build_active,
)
from wgsextract_cli.commands.ref.library_status import _json_bool as _json_bool
from wgsextract_cli.commands.ref.library_status import (
    _local_index_file as _local_index_file,
)
from wgsextract_cli.commands.ref.library_status import (
    _mappability_map_status as _mappability_map_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _mitoleaf_status as _mitoleaf_status,
)
from wgsextract_cli.commands.ref.library_status import _path_status as _path_status
from wgsextract_cli.commands.ref.library_status import (
    _pharmcat_status as _pharmcat_status,
)
from wgsextract_cli.commands.ref.library_status import _ploidy_status as _ploidy_status
from wgsextract_cli.commands.ref.library_status import _status_label as _status_label
from wgsextract_cli.commands.ref.library_status import (
    _vep_cache_status as _vep_cache_status,
)
from wgsextract_cli.commands.ref.library_status import (
    _ybrowse_status as _ybrowse_status,
)
from wgsextract_cli.commands.ref.library_status import _yleaf_status as _yleaf_status
from wgsextract_cli.commands.ref.library_status import (
    build_ref_status as build_ref_status,
)
from wgsextract_cli.commands.ref.library_status import (
    print_ref_status as print_ref_status,
)
from wgsextract_cli.commands.ref.library_status import (
    ref_status_values as ref_status_values,
)
from wgsextract_cli.commands.ref.library_status import (
    resolve_status_library as resolve_status_library,
)
from wgsextract_cli.commands.ref.status_runner import _cli_status as _cli_status
from wgsextract_cli.commands.ref.status_runner import cmd_ref_status as cmd_ref_status
from wgsextract_cli.commands.ref.status_runner import run_status as run_status
