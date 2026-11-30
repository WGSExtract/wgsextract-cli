"""Internal, ungrouped estimates shared by operation-specific planners."""

from dataclasses import dataclass, field

from ._resource_inputs import alignment_index_bytes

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
        return alignment_index_bytes(self.output)
