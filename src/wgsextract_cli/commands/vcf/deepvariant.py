"""Import-only former DeepVariant definitions for pickle compatibility."""

from wgsextract_cli.commands.call.deepvariant import (
    _ARM64_ALTERNATIVES as _ARM64_ALTERNATIVES,
)
from wgsextract_cli.commands.call.deepvariant import _ARM64_SETUP as _ARM64_SETUP
from wgsextract_cli.commands.call.deepvariant import _COMMAND_MARK as _COMMAND_MARK
from wgsextract_cli.commands.call.deepvariant import _DV_BIN as _DV_BIN
from wgsextract_cli.commands.call.deepvariant import _GPU_REFUSAL as _GPU_REFUSAL
from wgsextract_cli.commands.call.deepvariant import _JOBLOG as _JOBLOG
from wgsextract_cli.commands.call.deepvariant import _OOM_ERROR as _OOM_ERROR
from wgsextract_cli.commands.call.deepvariant import (
    _PARABRICKS_MODES as _PARABRICKS_MODES,
)
from wgsextract_cli.commands.call.deepvariant import _REGIONS as _REGIONS
from wgsextract_cli.commands.call.deepvariant import _RESOURCE_FLAGS as _RESOURCE_FLAGS
from wgsextract_cli.commands.call.deepvariant import _SETUP as _SETUP
from wgsextract_cli.commands.call.deepvariant import _STAGE_BINARY as _STAGE_BINARY
from wgsextract_cli.commands.call.deepvariant import (
    _ULTIMA_GPU_SETUP as _ULTIMA_GPU_SETUP,
)
from wgsextract_cli.commands.call.deepvariant import (
    CALL_VARIANTS_BATCH as CALL_VARIANTS_BATCH,
)
from wgsextract_cli.commands.call.deepvariant import (
    DEFAULT_ARM64_IMAGE as DEFAULT_ARM64_IMAGE,
)
from wgsextract_cli.commands.call.deepvariant import DEFAULT_IMAGE as DEFAULT_IMAGE
from wgsextract_cli.commands.call.deepvariant import (
    DEFAULT_ULTIMA_GPU_IMAGE as DEFAULT_ULTIMA_GPU_IMAGE,
)
from wgsextract_cli.commands.call.deepvariant import (
    DEFAULT_ULTIMA_IMAGE as DEFAULT_ULTIMA_IMAGE,
)
from wgsextract_cli.commands.call.deepvariant import GVCF_NAME as GVCF_NAME
from wgsextract_cli.commands.call.deepvariant import (
    NATIVE_CUDA_MIN_FREE as NATIVE_CUDA_MIN_FREE,
)
from wgsextract_cli.commands.call.deepvariant import STEPS as STEPS
from wgsextract_cli.commands.call.deepvariant import (
    ULTIMA_GPU_MIN_FREE as ULTIMA_GPU_MIN_FREE,
)
from wgsextract_cli.commands.call.deepvariant import WORK_DIRECTORY as WORK_DIRECTORY
from wgsextract_cli.commands.call.deepvariant import (
    _available_memory as _available_memory,
)
from wgsextract_cli.commands.call.deepvariant import _check_gpu_free as _check_gpu_free
from wgsextract_cli.commands.call.deepvariant import (
    _checkpoint_files as _checkpoint_files,
)
from wgsextract_cli.commands.call.deepvariant import (
    _container_regions as _container_regions,
)
from wgsextract_cli.commands.call.deepvariant import (
    _deepvariant_parabricks as _deepvariant_parabricks,
)
from wgsextract_cli.commands.call.deepvariant import _docker_args as _docker_args
from wgsextract_cli.commands.call.deepvariant import _docker_memory as _docker_memory
from wgsextract_cli.commands.call.deepvariant import _dv_env as _dv_env
from wgsextract_cli.commands.call.deepvariant import _gpu_model as _gpu_model
from wgsextract_cli.commands.call.deepvariant import (
    _host_requirement as _host_requirement,
)
from wgsextract_cli.commands.call.deepvariant import _image_platform as _image_platform
from wgsextract_cli.commands.call.deepvariant import _Launcher as _Launcher
from wgsextract_cli.commands.call.deepvariant import _migrate_image as _migrate_image
from wgsextract_cli.commands.call.deepvariant import _model_chosen as _model_chosen
from wgsextract_cli.commands.call.deepvariant import _model_type as _model_type
from wgsextract_cli.commands.call.deepvariant import _native_args as _native_args
from wgsextract_cli.commands.call.deepvariant import (
    _native_gpu_preflight as _native_gpu_preflight,
)
from wgsextract_cli.commands.call.deepvariant import _native_model as _native_model
from wgsextract_cli.commands.call.deepvariant import (
    _pbrun_deepvariant as _pbrun_deepvariant,
)
from wgsextract_cli.commands.call.deepvariant import (
    _postprocess_args as _postprocess_args,
)
from wgsextract_cli.commands.call.deepvariant import (
    _postprocess_plan as _postprocess_plan,
)
from wgsextract_cli.commands.call.deepvariant import (
    _refuse_emulated_amd64 as _refuse_emulated_amd64,
)
from wgsextract_cli.commands.call.deepvariant import (
    _require_arm64_wgs as _require_arm64_wgs,
)
from wgsextract_cli.commands.call.deepvariant import (
    _require_ont_x86 as _require_ont_x86,
)
from wgsextract_cli.commands.call.deepvariant import _run_stages as _run_stages
from wgsextract_cli.commands.call.deepvariant import _selected_share as _selected_share
from wgsextract_cli.commands.call.deepvariant import _shard_count as _shard_count
from wgsextract_cli.commands.call.deepvariant import _stage_commands as _stage_commands
from wgsextract_cli.commands.call.deepvariant import _stage_files as _stage_files
from wgsextract_cli.commands.call.deepvariant import (
    _supports_num_partitions as _supports_num_partitions,
)
from wgsextract_cli.commands.call.deepvariant import (
    _verify_arm64_image as _verify_arm64_image,
)
from wgsextract_cli.commands.call.deepvariant import _verify_docker as _verify_docker
from wgsextract_cli.commands.call.deepvariant import (
    _verify_docker_image as _verify_docker_image,
)
from wgsextract_cli.commands.call.deepvariant import (
    _verify_ultima_gpu as _verify_ultima_gpu,
)
from wgsextract_cli.commands.call.deepvariant import (
    _warn_ont_chemistry as _warn_ont_chemistry,
)
from wgsextract_cli.commands.call.deepvariant import (
    deepvariant_image as deepvariant_image,
)
from wgsextract_cli.commands.call.deepvariant import (
    require_gpu_host as require_gpu_host,
)
from wgsextract_cli.commands.call.deepvariant import run_deepvariant as run_deepvariant
from wgsextract_cli.commands.call.deepvariant import settings as settings
