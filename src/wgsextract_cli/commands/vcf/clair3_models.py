"""Import-only former Clair3 definitions for pickle compatibility."""

from wgsextract_cli.commands.call.clair3_models import _BASECALLER as _BASECALLER
from wgsextract_cli.commands.call.clair3_models import _FETCH as _FETCH
from wgsextract_cli.commands.call.clair3_models import _MODEL as _MODEL
from wgsextract_cli.commands.call.clair3_models import MODEL_FILES as MODEL_FILES
from wgsextract_cli.commands.call.clair3_models import Chemistry as Chemistry
from wgsextract_cli.commands.call.clair3_models import ModelMissing as ModelMissing
from wgsextract_cli.commands.call.clair3_models import (
    _chemistry_text as _chemistry_text,
)
from wgsextract_cli.commands.call.clair3_models import _fetch_hint as _fetch_hint
from wgsextract_cli.commands.call.clair3_models import (
    _matched_source_url as _matched_source_url,
)
from wgsextract_cli.commands.call.clair3_models import (
    basecaller_chemistries as basecaller_chemistries,
)
from wgsextract_cli.commands.call.clair3_models import (
    bundled_models_dir as bundled_models_dir,
)
from wgsextract_cli.commands.call.clair3_models import (
    check_model_matches as check_model_matches,
)
from wgsextract_cli.commands.call.clair3_models import choose_model as choose_model
from wgsextract_cli.commands.call.clair3_models import (
    model_chemistry as model_chemistry,
)
from wgsextract_cli.commands.call.clair3_models import model_evidence as model_evidence
from wgsextract_cli.commands.call.clair3_models import (
    model_for_chemistry as model_for_chemistry,
)
from wgsextract_cli.commands.call.clair3_models import pinned_models as pinned_models
from wgsextract_cli.commands.call.clair3_models import resolve_model as resolve_model
from wgsextract_cli.commands.call.clair3_models import select_model as select_model
from wgsextract_cli.commands.call.clair3_models import verify_model as verify_model
