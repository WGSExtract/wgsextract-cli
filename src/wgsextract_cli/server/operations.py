"""Compatibility imports for the server operation and request interfaces."""

from wgsextract_cli.api._specs._server_bam import REMOVE as REMOVE
from wgsextract_cli.core.folder_scope import is_network_path as is_network_path

from .operation_catalogue import find_tool as find_tool
from .operation_catalogue import operations as operations
from .operation_lookup import QUERIES as QUERIES
from .operation_lookup import Operation as Operation
from .operation_lookup import expand_paths as expand_paths
from .operation_lookup import find as find
from .operation_lookup import get_operation as get_operation
from .operation_lookup import job_deletes_data as job_deletes_data
from .operation_lookup import params_from_json as params_from_json
from .request_paths import PathGuard as PathGuard
from .request_validation import REFERENCE_REMOVAL as REFERENCE_REMOVAL
from .request_validation import RequestError as RequestError
from .request_validation import reject_parent_components as reject_parent_components
