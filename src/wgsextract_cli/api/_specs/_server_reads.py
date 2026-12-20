"""Job-backed read conversion operations; these need a live server's job history."""

import re
from dataclasses import MISSING, dataclass

from wgsextract_cli.api._params import Params, param
from wgsextract_cli.core.utils import UsageError

VERIFY = "bam/verify-conversion"
REMOVE = "bam/remove-source"


@dataclass(frozen=True, kw_only=True)
class _ServerParams(Params):
    @classmethod
    def certification_path(cls) -> str:
        return ""


def _check_job_id(job_id: str) -> None:
    if not re.fullmatch(r"[a-z0-9-]{1,36}", job_id):
        raise UsageError("Use the job ID returned by this server.")


@dataclass(frozen=True, kw_only=True)
class VerifyConversionParams(_ServerParams):
    """Verify a completed conversion; only equivalent whole BAM/CRAM jobs qualify for removal."""

    COMMAND = VERIFY.replace("/", " ")
    conversion_job_id: str = param(MISSING, help="Successful conversion job ID.")

    def __post_init__(self) -> None:
        super().__post_init__()
        _check_job_id(self.conversion_job_id)


@dataclass(frozen=True, kw_only=True)
class RemoveSourceParams(_ServerParams):
    """Move the verified original out of its folder, keeping a recoverable copy."""

    COMMAND = REMOVE.replace("/", " ")
    DELETES = True
    verification_job_id: str = param(
        MISSING, help="Current successful verification job ID."
    )
    confirmed: bool = param(
        MISSING, help="Explicit confirmation to remove this source."
    )

    def __post_init__(self) -> None:
        super().__post_init__()
        _check_job_id(self.verification_job_id)
