"""Internal, ungrouped estimates shared by operation-specific planners."""

from dataclasses import dataclass, field

from ._resource_inputs import (
    ResourceEstimate,
    alignment_index_bytes,
    long_read_index_bytes,
)

DiskDemand = tuple[str, str, int | None]


@dataclass
class OperationEstimate:
    memory: dict[str, int]
    output: int | None
    temporary: int | None = 0
    demands: list[DiskDemand] = field(default_factory=list)
    staged_phases: list[list[DiskDemand]] | None = None
    memory_unknown: bool = False
    # Contig lengths for long_read_index_bytes when long_read_index_applies;
    # None keeps the shared allowance.
    long_read_index_lengths: tuple[int, ...] | None = None
    commit: tuple[ResourceEstimate, ...] = ()

    @property
    def indexes(self) -> int | None:
        if self.long_read_index_lengths is not None:
            return long_read_index_bytes(self.output, self.long_read_index_lengths)
        return alignment_index_bytes(self.output)
