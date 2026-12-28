# SPDX-License-Identifier: GPL-3.0-or-later
"""Native Python port of Ted Kandell's callYsnps Y-DNA haplogroup scorer."""

from .adapter import CREDIT, load_tmrca_table, prediction
from .scorer import (
    HaplogroupScore,
    ScoringConfig,
    SnpCall,
    score_haplogroups,
    top_scoring_haplogroups,
)

__all__ = [
    "CREDIT",
    "HaplogroupScore",
    "ScoringConfig",
    "SnpCall",
    "load_tmrca_table",
    "prediction",
    "score_haplogroups",
    "top_scoring_haplogroups",
]
