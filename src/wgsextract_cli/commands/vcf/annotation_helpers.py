"""Former annotation definition lookups for pickle compatibility."""

from wgsextract_cli.commands.annotate.annotation_helpers import (
    _GVCF_REF_ALTS as _GVCF_REF_ALTS,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _clear_annotations as _clear_annotations,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _contigs_by_size as _contigs_by_size,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _index_tabix_annotation as _index_tabix_annotation,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _is_unnormalized_non_snv as _is_unnormalized_non_snv,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _move_into_place as _move_into_place,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _prepare_plain_annotation as _prepare_plain_annotation,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _run_annotate as _run_annotate,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _split_and_count_non_snvs as _split_and_count_non_snvs,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _staged_output as _staged_output,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    _with_original_ad as _with_original_ad,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    annotate_vcf as annotate_vcf,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    annotation_chromosomes as annotation_chromosomes,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    annotation_context as annotation_context,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    prepare_tabix_annotation as prepare_tabix_annotation,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    record_annotated as record_annotated,
)
from wgsextract_cli.commands.annotate.annotation_helpers import (
    require_annotation_file as require_annotation_file,
)
from wgsextract_cli.commands.annotate.annotation_helpers import resource as resource
from wgsextract_cli.commands.annotate.annotation_helpers import run_filter as run_filter
from wgsextract_cli.commands.annotate.annotation_helpers import (
    run_min_score_filter as run_min_score_filter,
)
