"""Internal, ungrouped estimates shared by operation-specific planners."""

import math
from dataclasses import dataclass, field

DiskDemand = tuple[str, str, int | None]


@dataclass
class OperationEstimate:
    memory: dict[str, int]
    output: int | None
    temporary: int | None = 0
    demands: list[DiskDemand] = field(default_factory=list)
    staged_phases: list[list[DiskDemand]] | None = None
    memory_unknown: bool = False

    @property
    def indexes(self) -> int | None:
        return (
            None
            if self.output is None
            else max(64 * 1024, math.ceil(self.output / 100))
        )
