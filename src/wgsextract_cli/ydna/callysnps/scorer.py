# SPDX-License-Identifier: GPL-3.0-or-later
# Derived from tedkandell/callYsnps (GPL-3.0), reportYhaplogroupSummary.sh and
# reportYtopScoringHaplogroups.sh.
# Copyright Ted Kandell, Open Genomes Foundation.
# Ported to Python 2026-12-27 by WGS Extract contributors.
# Upstream commit recorded in provenance.json.
"""Pure-Python 1-to-1 port of the callYsnps AWK haplogroup scorer."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ScoringConfig:
    """Scoring parameters mirroring reportYhaplogroupSummary.sh defaults."""

    gap_penalty_for_damage: int = 4
    gap_penalty_for_one_derived_non_damage_read: int = 6
    maximum_tmrca_for_gap_penalty: int = 10800
    years_per_point_penalty: int = 180
    minimum_years_for_gap_penalty_for_non_damage: int = 1200
    minimum_years_for_gap_penalty_for_damage: int = 900
    maximum_ignored_ancestrals_for_terminal_damage: int = 3
    do_not_break_ties: bool = False
    sample_age: int = 0


@dataclass(frozen=True)
class SnpCall:
    """Single SNP observation mapped to a haplogroup and its full root-to-node path."""

    haplogroup: str
    path: str
    state: str  # "+", "-", or "?"
    genotype: str
    ancestral_allele: str
    derived_allele: str
    ancestral_reads: int
    derived_reads: int


@dataclass(frozen=True)
class HaplogroupScore:
    """Scored haplogroup row mirroring reportYhaplogroupSummary.sh output."""

    state: str  # "+" or "-"
    haplogroup: str
    derived_snps: int
    total_snps: int
    potential_adna_damage: bool
    score: int
    short_path: str
    full_path: str


def _haplogroup_from_path(path: str) -> str:
    return path.rsplit(">", 1)[-1] if path else ""


def _is_adna_damage(
    derived: int,
    total_ancestral_reads: int,
    total_derived_reads: int,
    derived_read_ancestral_allele: str,
    derived_read_genotype: str,
    ancestral_read_derived_allele: str,
    ancestral_read_genotype: str,
    haplogroup: str,
) -> bool:
    if not haplogroup:
        return False
    if (
        derived == 1
        and total_derived_reads <= 2
        and (
            (derived_read_ancestral_allele == "C" and derived_read_genotype == "T")
            or (derived_read_ancestral_allele == "G" and derived_read_genotype == "A")
        )
    ):
        return True
    if (
        derived == 0
        and total_ancestral_reads == 1
        and (
            (ancestral_read_derived_allele == "C" and ancestral_read_genotype == "T")
            or (ancestral_read_derived_allele == "G" and ancestral_read_genotype == "A")
        )
    ):
        return True
    return False


class _ScorerState:
    """Mutable scoring state mirroring the AWK global arrays in reportYhaplogroupSummary.sh."""

    def __init__(self, tmrca: Mapping[str, int], config: ScoringConfig) -> None:
        self.tmrca = tmrca
        self.cfg = config

        self.states: dict[str, str] = {"": "-"}
        self.deriveds: dict[str, int] = {"": 0}
        self.total_snps: dict[str, int] = {"": 0}
        self.total_derived_reads_for_hg: dict[str, int] = {"": 0}
        self.adna_damages: dict[str, str] = {"": ""}
        self.scores: dict[str, int] = {"": 0}
        self.recalculated_scores: dict[str, int] = {"": 0}
        self.upstream_intervening_ancestrals: dict[str, str] = {"": ""}
        self.gap_from_upstream: dict[str, int] = {"": 0}
        self.gap_years_from_upstream: dict[str, int] = {"": 0}
        self.formed_dates: dict[str, int] = {"": 0}
        self.short_paths: dict[str, str] = {"": ""}
        self.terminal_deriveds: dict[str, int] = {"": 0}
        self.total_hgs_below_not_damage: dict[str, int] = {"": 0}

        self.derived_haplogroups: dict[str, str] = {}
        self.upstream_derived_haplogroups: dict[str, str] = {}
        self.haplogroup_blacklist: set[str] = set()
        self.haplogroups_by_path: dict[str, str] = {}
        self.downstream_derived_counts: dict[str, int] = {}
        self.downstream_derived_not_damage_counts: dict[str, int] = {}
        self.downstream_non_damage_derived_terminals: dict[str, int] = {}

        # Buffered previous derived haplogroup awaiting next path to know if terminal
        self.stored_derived = 0
        self.stored_snps = 0
        self.stored_derived_reads = 0
        self.stored_adna_damage = ""
        self.stored_short_path = ""
        self.stored_full_path = ""
        self.stored_haplogroup = " "

    def _tmrca(self, hg: str) -> int:
        return self.tmrca.get(hg, 0)

    def _add_blacklist(self, hg: str) -> None:
        if hg:
            self.haplogroup_blacklist.add(hg)

    def _find_upstream_blacklisted(self, full_path: str) -> str:
        parts = full_path.split(">")
        for hg in parts[:-1]:
            if hg in self.haplogroup_blacklist:
                return hg
        return ""

    def _find_upstream_intervening_ancestral(self, short_path: str) -> str:
        if short_path == "JK>HIJK>IJK>IJ>I":
            return ""
        parts = short_path.split(">")
        if len(parts) <= 2:
            return ""
        for hg in parts[1:-1]:
            if (
                hg in self.deriveds
                and self.deriveds[hg] == 0
                and self.adna_damages.get(hg) == "False"
            ):
                return hg
        return ""

    def _find_upstream_derived(self, path: str) -> str:
        parts = path.split(">")
        for hg in reversed(parts[:-1]):
            if hg in self.derived_haplogroups:
                return hg
        return ""

    def _calculate_short_path(self, full_path: str) -> str:
        upstream = self._find_upstream_derived(full_path)
        if not upstream:
            return full_path
        parts = full_path.split(">")
        for idx in range(len(parts) - 2, -1, -1):
            if parts[idx] == upstream:
                return ">".join(parts[idx:])
        return full_path

    def _calculate_gap_years(self, upstream_hg: str, hg: str) -> int:
        if upstream_hg and hg and upstream_hg in self.tmrca and hg in self.tmrca:
            return self.tmrca[upstream_hg] - self.tmrca[hg]
        return 0

    def _find_formed_date(self, full_path: str) -> int:
        parts = full_path.split(">")
        if len(parts) < 2:
            return 0
        return self._tmrca(parts[-2])

    def _sample_older_than_formed(self, hg: str) -> bool:
        formed = self.formed_dates.get(hg, 0)
        return self.cfg.sample_age > 0 and formed > 0 and self.cfg.sample_age > formed

    def _store_derived(
        self,
        derived: int,
        snps: int,
        derived_reads: int,
        adna_damage: str,
        full_path: str,
        hg: str,
    ) -> None:
        self.stored_derived = derived
        self.stored_snps = snps
        self.stored_derived_reads = derived_reads
        self.stored_adna_damage = adna_damage
        self.stored_full_path = full_path
        self.stored_haplogroup = hg
        self.stored_short_path = self._calculate_short_path(full_path)
        self.derived_haplogroups[hg] = adna_damage

    def _is_qualified_for_gap_penalty(self, hg: str) -> bool:
        t = self._tmrca(hg)
        if (
            t > 0 or self.terminal_deriveds.get(hg, 0) == 1
        ) and t <= self.cfg.maximum_tmrca_for_gap_penalty:
            dmg = self.adna_damages.get(hg, "")
            if dmg == "False" and self.total_derived_reads_for_hg.get(hg, 0) == 1:
                if (
                    self.gap_from_upstream.get(hg, 0)
                    >= self.cfg.gap_penalty_for_one_derived_non_damage_read
                    and self.gap_years_from_upstream.get(hg, 0)
                    >= self.cfg.minimum_years_for_gap_penalty_for_non_damage
                ):
                    return True
            elif dmg == "True":
                if self.terminal_deriveds.get(hg, 0) == 1:
                    if (
                        self.gap_from_upstream.get(hg, 0)
                        >= self.cfg.gap_penalty_for_damage
                        and self.gap_years_from_upstream.get(hg, 0)
                        >= self.cfg.minimum_years_for_gap_penalty_for_damage
                    ):
                        return True
        return False

    def _calculate_score(self, hg: str) -> int:
        if self.states.get(hg, "-") == "-":
            self.scores[hg] = 0
            return 0

        if self._sample_older_than_formed(hg):
            self.scores[hg] = 0
            self.states[hg] = "-"
            self.terminal_deriveds[hg] = 0
            return 0

        upstream = self.upstream_derived_haplogroups.get(hg, "")
        upstream_score = self.scores.get(upstream, 0)

        if self._is_qualified_for_gap_penalty(hg):
            penalty = int(
                (self.gap_years_from_upstream.get(hg, 0) + 0.5)
                / self.cfg.years_per_point_penalty
            )
            self.scores[hg] = upstream_score - penalty
            return self.scores[hg]

        term = self.terminal_deriveds.get(hg, 0)
        dmg = self.adna_damages.get(hg, "")
        der = self.deriveds.get(hg, 0)
        tot = self.total_snps.get(hg, 0)
        intervening = self.upstream_intervening_ancestrals.get(hg, "")

        if term == 1 and dmg == "False":
            if hg in self.upstream_derived_haplogroups:
                self.downstream_non_damage_derived_terminals[upstream] = (
                    self.downstream_non_damage_derived_terminals.get(upstream, 0) + 1
                )
            self.scores[hg] = upstream_score + der
            return self.scores[hg]

        if term == 0:
            if upstream:
                score = upstream_score + (der - (tot - der))
                if self.adna_damages.get(intervening) == "False":
                    score -= self.total_snps.get(intervening, 0)
                self.scores[hg] = score
            else:
                self.scores[hg] = der - (tot - der)
            return self.scores[hg]

        if (
            term == 1
            and dmg == "True"
            and intervening
            and self.adna_damages.get(intervening) == "False"
        ):
            score = upstream_score + (der - (tot - der))
            score -= self.total_snps.get(intervening, 0)
            self.scores[hg] = score
            return score

        if term == 1 and dmg == "True" and not intervening:
            if (tot - der) <= self.cfg.maximum_ignored_ancestrals_for_terminal_damage:
                self.scores[hg] = upstream_score + der
            else:
                self.scores[hg] = upstream_score + (der - (tot - der))
            return self.scores[hg]

        return self.scores.get(hg, 0)

    def _write_haplogroup(
        self,
        derived: int,
        snps: int,
        derived_reads: int,
        adna_damage: str,
        full_path: str,
        terminal_derived: int,
        hg: str,
    ) -> None:
        if not full_path:
            return
        self.haplogroups_by_path[full_path] = hg
        short_path = self._calculate_short_path(full_path)
        upstream = self._find_upstream_derived(full_path)
        self.upstream_derived_haplogroups[hg] = upstream
        self.upstream_intervening_ancestrals[hg] = (
            self._find_upstream_intervening_ancestral(short_path)
        )

        self.states[hg] = "+" if derived > 0 else "-"
        if derived == 0:
            gap = 0
            exclude = "x"
        else:
            gap = max(0, short_path.count(">") - 1)
            exclude = ""

        self.deriveds[hg] = derived
        self.total_snps[hg] = snps
        if derived > 0:
            self.total_derived_reads_for_hg[hg] = derived_reads
            self.formed_dates[hg] = self._find_formed_date(full_path)
        else:
            self.total_derived_reads_for_hg[hg] = 0
            self.formed_dates[hg] = 0

        self.adna_damages[hg] = adna_damage
        self.gap_from_upstream[hg] = gap
        self.gap_years_from_upstream[hg] = self._calculate_gap_years(upstream, hg)
        self.short_paths[hg] = exclude + short_path
        self.terminal_deriveds[hg] = terminal_derived

        if derived > 0 and upstream and not self._sample_older_than_formed(hg):
            self.downstream_derived_counts[upstream] = (
                self.downstream_derived_counts.get(upstream, 0) + 1
            )
            if adna_damage == "False":
                self.downstream_derived_not_damage_counts[upstream] = (
                    self.downstream_derived_not_damage_counts.get(upstream, 0) + 1
                )

        if terminal_derived == 1 and adna_damage == "False":
            self._add_blacklist(hg)

    def _flush_derived(self, new_path: str) -> None:
        if not self.stored_haplogroup or not self.stored_short_path:
            return
        incoming_formed = self._find_formed_date(new_path) if new_path else 0
        incoming_age_excluded = (
            self.cfg.sample_age > 0
            and incoming_formed > 0
            and self.cfg.sample_age > incoming_formed
        )
        if self.stored_haplogroup not in new_path.split(">") or incoming_age_excluded:
            terminal = 1
        else:
            terminal = 0
        hg = self.stored_haplogroup
        self._write_haplogroup(
            self.stored_derived,
            self.stored_snps,
            self.stored_derived_reads,
            self.stored_adna_damage,
            self.stored_full_path,
            terminal,
            hg,
        )
        self._calculate_score(hg)
        if self.adna_damages.get(hg) == "False":
            upstream = self.upstream_derived_haplogroups.get(hg, "")
            while upstream:
                self.total_hgs_below_not_damage[upstream] = (
                    self.total_hgs_below_not_damage.get(upstream, 0) + 1
                )
                upstream = self.upstream_derived_haplogroups.get(upstream, "")
        self.stored_haplogroup = ""

    def _recalculate_scores(self) -> None:
        for terminal_hg in list(self.terminal_deriveds):
            if (
                self.terminal_deriveds.get(terminal_hg) == 1
                and terminal_hg in self.upstream_derived_haplogroups
            ):
                upstream = self.upstream_derived_haplogroups[terminal_hg]
                if self.downstream_derived_not_damage_counts.get(upstream, 0) == 0:
                    if self.recalculated_scores.get(upstream, 0) == 0:
                        self.terminal_deriveds[upstream] = 1
                        self._calculate_score(upstream)
                        self.terminal_deriveds[upstream] = 0
                        self.recalculated_scores[upstream] = 1
                    self._calculate_score(terminal_hg)
                    self.recalculated_scores[terminal_hg] = 1

    def _find_tied_top_score_haplogroups(self) -> list[str]:
        top_score = 0
        by_score: dict[int, list[str]] = {}
        for hg, sc in self.scores.items():
            if hg and self.states.get(hg) == "+" and sc >= top_score:
                if sc > top_score:
                    top_score = sc
                by_score.setdefault(top_score, []).append(hg)
        tied = by_score.get(top_score, [])
        return tied if len(tied) > 1 else []

    def _find_common_upstream_derived(self, tied: list[str]) -> str:
        common = self.upstream_derived_haplogroups.get(tied[0], "")
        if not common:
            return ""
        for hg in tied[1:]:
            ancestors: set[str] = set()
            cur = hg
            while cur:
                ancestors.add(cur)
                cur = self.upstream_derived_haplogroups.get(cur, "")
            while common and common not in ancestors:
                common = self.upstream_derived_haplogroups.get(common, "")
            if not common:
                return ""
        return common

    def _break_ties(self) -> None:
        tied = self._find_tied_top_score_haplogroups()
        if not tied:
            return
        non_dmg = [hg for hg in tied if self.adna_damages.get(hg) == "False"]
        if len(non_dmg) == 1:
            self.scores[non_dmg[0]] += 1
            return
        if 1 < len(non_dmg) < len(tied):
            for hg in non_dmg:
                self.scores[hg] += 1
            common = self._find_common_upstream_derived(non_dmg)
            if common:
                self.scores[common] = self.scores[non_dmg[0]] + 1
            return
        common = self._find_common_upstream_derived(tied)
        if common:
            self.scores[common] = self.scores[tied[0]] + 1

    def _path_is_age_excluded(self, path: str) -> bool:
        if self.cfg.sample_age <= 0:
            return False
        for anc in path.split(">")[:-1]:
            t = self._tmrca(anc)
            if t > 0 and self.cfg.sample_age > t:
                return True
        return False

    def run(self, calls: Iterable[SnpCall]) -> list[HaplogroupScore]:
        sorted_calls = sorted(
            (
                c
                for c in calls
                if c.state != "?" and not self._path_is_age_excluded(c.path)
            ),
            key=lambda c: tuple(c.path.split(">")),
        )
        if not sorted_calls:
            return []

        old_hg = ""
        old_path = ""
        path = ""
        hg = ""
        derived = 0
        snps = 0
        total_ancestral_reads = 0
        total_derived_reads = 0
        derived_read_anc = ""
        derived_read_geno = ""
        ancestral_read_der = ""
        ancestral_read_geno = ""

        for call in sorted_calls:
            old_path = path
            path = call.path
            hg = _haplogroup_from_path(path)

            if hg != old_hg:
                adna_dmg = (
                    "True"
                    if _is_adna_damage(
                        derived,
                        total_ancestral_reads,
                        total_derived_reads,
                        derived_read_anc,
                        derived_read_geno,
                        ancestral_read_der,
                        ancestral_read_geno,
                        old_hg,
                    )
                    else "False"
                )
                if old_hg and not self._find_upstream_blacklisted(old_path):
                    if derived != 0:
                        self._flush_derived(old_path)
                        self._store_derived(
                            derived,
                            snps,
                            total_derived_reads,
                            adna_dmg,
                            old_path,
                            old_hg,
                        )
                    else:
                        if (
                            adna_dmg == "False"
                            and not self._find_upstream_blacklisted(old_path)
                            and self._find_upstream_intervening_ancestral(
                                self._calculate_short_path(old_path)
                            )
                        ):
                            self._add_blacklist(old_hg)
                        self._write_haplogroup(
                            0, snps, 0, adna_dmg, old_path, 0, old_hg
                        )
                        self._calculate_score(old_hg)

                derived = 0
                snps = 0
                old_hg = hg
                total_ancestral_reads = 0
                total_derived_reads = 0
                derived_read_anc = ""
                ancestral_read_der = ""

            if call.state == "+":
                derived += 1
                total_derived_reads += call.derived_reads
                derived_read_anc = call.ancestral_allele
                derived_read_geno = call.genotype
            elif call.state == "-":
                total_ancestral_reads += call.ancestral_reads
                ancestral_read_der = call.derived_allele
                ancestral_read_geno = call.genotype

            if call.state != "?":
                snps += 1

        # END block
        self._flush_derived(path if derived != 0 else "")
        if hg != "Ξ":
            adna_dmg = (
                "True"
                if _is_adna_damage(
                    derived,
                    total_ancestral_reads,
                    total_derived_reads,
                    derived_read_anc,
                    derived_read_geno,
                    ancestral_read_der,
                    ancestral_read_geno,
                    hg,
                )
                else "False"
            )
            if hg and not self._find_upstream_blacklisted(path):
                if derived != 0:
                    self._write_haplogroup(
                        derived, snps, total_derived_reads, adna_dmg, path, 1, hg
                    )
                else:
                    self._write_haplogroup(0, snps, 0, adna_dmg, path, 0, hg)
                self._calculate_score(hg)

        self._recalculate_scores()
        if not self.cfg.do_not_break_ties:
            self._break_ties()

        rows = [
            HaplogroupScore(
                state=self.states[h],
                haplogroup=h,
                derived_snps=self.deriveds[h],
                total_snps=self.total_snps[h],
                potential_adna_damage=self.adna_damages[h] == "True",
                score=self.scores[h],
                short_path=self.short_paths[h],
                full_path=p,
            )
            for p, h in sorted(self.haplogroups_by_path.items(), key=lambda kv: kv[0])
        ]
        return rows


def score_haplogroups(
    calls: Iterable[SnpCall],
    tmrca: Mapping[str, int] | None = None,
    config: ScoringConfig | None = None,
) -> list[HaplogroupScore]:
    """Score haplogroup paths from SNP observations (reportYhaplogroupSummary.sh)."""
    return _ScorerState(tmrca or {}, config or ScoringConfig()).run(calls)


def top_scoring_haplogroups(
    scored: Iterable[HaplogroupScore], top: int = 5
) -> list[HaplogroupScore]:
    """Return derived haplogroups in the top ``top`` distinct score tiers."""
    positive = [row for row in scored if row.state == "+"]
    positive.sort(key=lambda row: (-row.score, row.full_path))
    if not positive or top <= 0:
        return []
    result: list[HaplogroupScore] = []
    tiers = 0
    last_score: int | None = None
    for row in positive:
        if last_score is None or row.score < last_score:
            if tiers == top:
                break
            tiers += 1
            last_score = row.score
        result.append(row)
    return result
