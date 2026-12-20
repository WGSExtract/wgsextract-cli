"""Import-only former Clair3 definitions for pickle compatibility."""

from wgsextract_cli.commands.call.clair3 import _CRAM31_BUG as _CRAM31_BUG
from wgsextract_cli.commands.call.clair3 import _CUDA_PROBE as _CUDA_PROBE
from wgsextract_cli.commands.call.clair3 import _ERROR_LINE as _ERROR_LINE
from wgsextract_cli.commands.call.clair3 import _GPU_SETUP as _GPU_SETUP
from wgsextract_cli.commands.call.clair3 import _MAJOR_CONTIGS as _MAJOR_CONTIGS
from wgsextract_cli.commands.call.clair3 import CRAM31_NATIVE as CRAM31_NATIVE
from wgsextract_cli.commands.call.clair3 import DEFAULT_GPU_IMAGE as DEFAULT_GPU_IMAGE
from wgsextract_cli.commands.call.clair3 import (
    DEFAULT_GPU_VERSION as DEFAULT_GPU_VERSION,
)
from wgsextract_cli.commands.call.clair3 import GPU_FREE_MIB as GPU_FREE_MIB
from wgsextract_cli.commands.call.clair3 import MODEL_FILES as MODEL_FILES
from wgsextract_cli.commands.call.clair3 import (
    WINDOWS_UNSUPPORTED as WINDOWS_UNSUPPORTED,
)
from wgsextract_cli.commands.call.clair3 import Chemistry as Chemistry
from wgsextract_cli.commands.call.clair3 import GpuSetup as GpuSetup
from wgsextract_cli.commands.call.clair3 import ModelMissing as ModelMissing
from wgsextract_cli.commands.call.clair3 import TempSpace as TempSpace
from wgsextract_cli.commands.call.clair3 import (
    _calls_contigs_with_reads as _calls_contigs_with_reads,
)
from wgsextract_cli.commands.call.clair3 import _gpus_with_room as _gpus_with_room
from wgsextract_cli.commands.call.clair3 import (
    _image_clair3_version as _image_clair3_version,
)
from wgsextract_cli.commands.call.clair3 import _parse_version as _parse_version
from wgsextract_cli.commands.call.clair3 import (
    _require_cuda_torch as _require_cuda_torch,
)
from wgsextract_cli.commands.call.clair3 import _run_clair3 as _run_clair3
from wgsextract_cli.commands.call.clair3 import (
    basecaller_chemistries as basecaller_chemistries,
)
from wgsextract_cli.commands.call.clair3 import called_bases as called_bases
from wgsextract_cli.commands.call.clair3 import (
    check_model_matches as check_model_matches,
)
from wgsextract_cli.commands.call.clair3 import clair3_errors as clair3_errors
from wgsextract_cli.commands.call.clair3 import clair3_gpu_image as clair3_gpu_image
from wgsextract_cli.commands.call.clair3 import clair3_version as clair3_version
from wgsextract_cli.commands.call.clair3 import container_paths as container_paths
from wgsextract_cli.commands.call.clair3 import mean_depth as mean_depth
from wgsextract_cli.commands.call.clair3 import model_evidence as model_evidence
from wgsextract_cli.commands.call.clair3 import (
    model_for_chemistry as model_for_chemistry,
)
from wgsextract_cli.commands.call.clair3 import (
    needs_cram30_staging as needs_cram30_staging,
)
from wgsextract_cli.commands.call.clair3 import pinned_models as pinned_models
from wgsextract_cli.commands.call.clair3 import (
    require_ont_read_groups as require_ont_read_groups,
)
from wgsextract_cli.commands.call.clair3 import (
    require_supported_platform as require_supported_platform,
)
from wgsextract_cli.commands.call.clair3 import resolve_model as resolve_model
from wgsextract_cli.commands.call.clair3 import run_clair3 as run_clair3
from wgsextract_cli.commands.call.clair3 import sample_name as sample_name
from wgsextract_cli.commands.call.clair3 import select_model as select_model
from wgsextract_cli.commands.call.clair3 import (
    space_free_run_paths as space_free_run_paths,
)
from wgsextract_cli.commands.call.clair3 import temp_space as temp_space
from wgsextract_cli.commands.call.clair3 import verify_cuda as verify_cuda
from wgsextract_cli.commands.call.clair3 import verify_gpu as verify_gpu
from wgsextract_cli.commands.call.clair3 import verify_model as verify_model
